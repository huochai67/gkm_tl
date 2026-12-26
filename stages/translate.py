"""Stage 3: plan translations by file, request batches in parallel and commit on one thread."""

from __future__ import annotations

import json
import re
import sys
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from requests import RequestException

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.characters import CHARACTER_NAMES_DEFAULTS, resolve_character_cn
from lib.config import get_cache_dir, load_config, resolve_paths
from lib.llm_backend import (
    FatalLLMError,
    LLMError,
    OutputTruncatedError,
    create_backend,
    is_oversize_error,
)
from lib.quality import validate_translation
from lib.state import State
from lib.translation_report import TranslationReport, error_label, validation_code
from lib.text_utils import LINE_BREAKS, repeated_source_end, strip_line_breaks, uid_label
from lib.translation import (
    MEMORY_LIMIT,
    STRATEGIES,
    Context,
    Policy,
    add_ref,
    format_ref,
    memory_translation,
    scene_ranges,
    story_order,
    strategy,
)

STORY_TYPE_CN = {
    "dear": "亲密度故事",
    "cidol": "偶像剧情",
    "event": "活动剧情",
    "gasha": "卡池",
    "live": "演唱会",
    "pevent": "P活动",
    "pgrowth": "P增长",
    "presult": "P结果",
    "produce": "培育",
    "pstep": "P步骤",
    "pstory": "P剧情",
    "pweek": "P周常",
    "startup": "启动",
    "tutorial": "教程",
    "tower": "塔",
    "unit": "团体",
    "warmup": "热身",
    "csprt": "支援",
}

_CATEGORY_CN = {
    "resource": "剧情脚本（角色台词、旁白、标题、选项）",
    "master": "游戏数据表（技能/道具/任务/歌曲等名称与说明）",
    "generic": "通用界面文本",
    "localization": "界面词条",
}

_FIELD_HINTS = {
    "name": "名称（技能卡、道具、角色、歌曲、任务名等），尽量简短",
    "title": "标题",
    "displayTitle": "曲名，保留 [Instrumental] 等后缀",
    "text": "正文或台词",
    "texts": "教程/提示段落正文",
    "message": "角色推送消息/台词，口语化",
    "description": "说明文本，常含 {threshold} 之类占位符，须原样保留",
    "label": "分类/功能的一行说明",
    "content": "内容短词（年级、星座、人名等）",
    "targetDescription": "目标描述（如「最终試験1位」→「最终考试第1名」）",
    "targetIdentityName": "徽章目标标识名（如「シーズン1」→「赛季1」）",
    "targetContentName": "徽章目标内容名（角色名、歌曲名等）",
    "homeDescription": "主页任务说明，祈使句（如「去挑战偶像培育吧」）",
    "acquisitionRouteDescription": "获取途径说明，顿号分隔的列表",
    "produceConditionDescription": "培育条件说明（如「培育中完成1次以上的训练」）",
    "produceCardCustomizeDescription": "强化效果短标签，保留 + / - 与字面 \\n",
    "composer": "作曲者姓名，保持原文写法",
    "arranger": "编曲者姓名，保持原文写法",
    "lyrics": "作词者姓名，保持原文写法",
    "regexp": "正则匹配片段：只翻译其中的日文，保留 $ ^ . * ( ) 等正则符号",
}


# ── Prompt Construction ──────────────────────────────────────────────────────


def _story_cn(key: str) -> str:
    for prefix, cn in STORY_TYPE_CN.items():
        if key.startswith(prefix):
            return cn
    return key


def _field_hint(field: str) -> str:
    if field.startswith("text["):
        return "选项文本（choicegroup 选项，按顺序编号）"
    base = field.split("[", 1)[0]
    return _FIELD_HINTS.get(field) or _FIELD_HINTS.get(base, "")


def _glossary_names(character_names: dict[str, str]) -> list[str]:
    names: list[str] = []
    for name in character_names.values():
        if name and "{" not in name and name not in names:
            names.append(name)
    return names


def item_label(item: dict) -> str:
    """Short 16-hex request-local identifier for an item."""
    return item.get("hash") or uid_label(item["uid"])


def _batch_refs(group: list[dict]) -> list[tuple[str, str]]:
    refs = getattr(group, "refs", None)
    if refs is not None:
        return refs
    out: list[tuple[str, str]] = []
    for item in group:
        cn = item.get("existing_cn", "")
        jp = item.get("jp", "")
        if cn and item.get("status") == "existing":
            out.append(format_ref(jp, cn))
            if len(out) >= 8:
                break
    return out


def build_contextual_prompt(
    group: list[dict], character_names: dict[str, str] | None = None
) -> str:
    return _build_prompt(group, None, character_names=character_names)


def build_repair_prompt(
    group: list[dict],
    failures: dict[str, str],
    character_names: dict[str, str] | None = None,
) -> str:
    return _build_prompt(group, failures, character_names=character_names)


def _build_prompt(
    group: list[dict],
    failures: dict[str, str] | None,
    *,
    character_names: dict[str, str] | None = None,
) -> str:
    names_map = character_names if character_names is not None else CHARACTER_NAMES_DEFAULTS
    first = group[0]
    category = first.get("category", "")
    ctx_item = next(
        (item for item in group if item.get("file_context", {}).get("character")),
        None,
    )
    ctx = ctx_item["file_context"] if ctx_item else {}
    context = getattr(group, "context", None)

    lines = ["[任务]"]
    lines.append("将《学园偶像大师》(学マス) 的游戏文本翻译为简体中文，译文会直接显示在游戏界面与剧情中。")
    lines.append("译文需简短自然、符合角色语气，避免书面语与直译腔，不添加原文没有的内容或标点。")
    for kind in dict.fromkeys(map(strategy, group)):
        lines.append(STRATEGIES[kind])
    lines.append("")
    lines.append("[输出格式]")
    lines.append("只输出一个 JSON 对象，不要 markdown 代码块、不要解释、不要输出其他文字：")
    lines.append('{"translations":[{"id":"输入行标识（16 位十六进制，原样回抄，不带括号）","translation":"简体中文译文"}]}')
    lines.append(f"本次共 {len(group)} 条：每条 id 必须出现且只出现一次，顺序与输入一致，不要合并或拆分条目。")
    lines.append("")
    lines.append("[规则]")
    lines.append("1. {user}、{0}、{threshold} 等花括号占位符原样保留，数量与位置不变。")
    lines.append(r"2. 原文中的字面 \n（反斜杠加 n，代表游戏内换行）原样保留且数量不变；不要新增或删除实际换行。")
    lines.append(r'   例：原文「A\nB」要返回 "translation": "A\\nB"（JSON 里反斜杠需要转义）。')
    lines.append(r"3. 保留 <r\=...>...</r> 等游戏标签结构，包括 r 后面的反斜杠。")
    lines.append("4. 保留数字、Lv、评价等级、♪、～、『』「」、【】等符号。")
    lines.append("5. 歌曲名、组合名、活动名、人名用官方简体中文写法；没有官方译名时保留原文，不要意译。")
    lines.append("6. 同一批次内称呼、语气、术语保持一致；同一角色始终使用同一译名。")
    lines.append("7. id 是输入行开头的 16 位十六进制标识：逐字符原样回抄，不要加括号、不要翻译、不要增删字符。")
    lines.append("8. 输入行 id 后的（角色）/（字段）括号标注只是上下文，不要写进译文。")
    lines.append("9. 文本内的英文标签 Lyrics/Composer/Arranger（以及 Choreography 等同类）译为 歌词/作曲/编曲，标签后的人名保持原文写法；不要整行原样返回。")
    if first.get("slots"):
        lines.append("10. 只翻译标识后的待译片段，不要补写完整效果中的其他文字。每段保留自己的标签、数值和换行，不跨段移动。")
        lines.append("例如「手札¦を¦生成」可译为「手牌¦¦生成」；删除助词时保留两个分隔符。")
        lines.append(r'实际换行在 JSON 字符串里写成 \n，不是 \\n。')

    lines.append("")
    lines.append("[背景]")
    lines.append(f"作品：学园偶像大师（学マス），日式偶像养成手游；文本类型：{_CATEGORY_CN.get(category, category)}。")
    glossary = _glossary_names(names_map)
    if glossary:
        lines.append("主要角色中文名：" + "、".join(glossary) + "（剧情中的日文称呼/昵称按此对应）")
    if ctx.get("character"):
        char_cn = resolve_character_cn(ctx["character"], names_map)
        lines.append(f"本批角色：{char_cn}；场景：{_story_cn(ctx.get('story_type', ''))}")
    hints = []
    for field in sorted({item.get("field", "") for item in group if item.get("field")}):
        hint = _field_hint(field)
        if hint:
            hints.append(f"- {field}：{hint}")
    if hints:
        lines.append("字段含义：")
        lines.extend(hints)

    lines.append("")
    lines.append("[本批上下文]")
    lines.append(f"文件: {first.get('file', '')}")
    lines.append(f"类别: {category}")
    if ctx.get("character"):
        lines.append(f"角色: {resolve_character_cn(ctx['character'], names_map)}")
        lines.append(f"场景类型: {_story_cn(ctx.get('story_type', ''))}")
        lines.append(f"章节: {ctx.get('chapter', '')}")
    fields = sorted({item.get("field", "") for item in group if item.get("field")})
    if category not in ("resource", "generic") and fields:
        lines.append(f"字段: {', '.join(fields)}")
    if first.get("scene"):
        lines.append(f"当前场景: {first['scene']}")
    if context:
        if context.profiles:
            lines.append("[角色设定]")
            for name, profile in context.profiles.items():
                lines.append(f"{name}：{profile}")
        if context.terms:
            for n, item in enumerate(group, 1):
                for term in context.terms.get(item["uid"], ()):
                    rule = "固定术语（必须使用）" if term.get("locked", True) else "推荐术语"
                    lines.append(f"第{n}条{rule}：{term['jp']} → {term['cn']}")
        if len(context.window) > len(group):
            lines.append("[场景上下文，仅供理解，不要输出]")
            targets = {item["uid"] for item in group}
            seen = 0
            # Splitting an oversized batch must also shrink its prompt-only context.
            start = context.window.index(first)
            end = context.window.index(group[-1], start)
            for neighbor in context.window[max(0, start - 3):end + 4]:
                if neighbor["uid"] in targets:
                    seen += 1
                    continue
                if neighbor["uid"] in context.rejected:
                    continue
                pos = "前文" if not seen else "后文" if seen == len(group) else f"第{seen}条之后"
                role = resolve_character_cn(neighbor.get("speaker", ""), names_map)
                cn = neighbor.get("cn") or ""
                if not cn and neighbor.get("status") == "existing":
                    cn = neighbor.get("existing_cn", "")
                jp, cn = format_ref(neighbor["jp"], cn)
                lines.append(f"{pos} {role}：{jp}" + (f" → {cn}" if cn else ""))
    for n, item in enumerate(group, 1):
        if item.get("status") == "changed" and item.get("existing_cn"):
            old = item.get("old_jp") or "旧原文未知"
            lines.append(f"第{n}条旧版本（按新原文修正）：{old} → {item['existing_cn']}")

    refs = _batch_refs(group)
    if refs:
        lines.append("")
        lines.append("[参考译文]")
        lines.append("以下历史译文仅供统一术语与语气（请勿在输出中重复它们，以固定术语为准）：")
        for ref_src, ref_cn in refs:
            if ref_src and ref_src != ref_cn:
                lines.append(f"- {ref_src} → {ref_cn}")
            else:
                lines.append(f"- {ref_cn}")

    if failures:
        lines.append("")
        lines.append("上一次请求中以下条目缺失或格式无效，请只重新翻译这些条目：")
        for item in group:
            if item["uid"] in failures:
                lines.append(f"[{item_label(item)}] 失败原因: {failures[item['uid']]}")
                previous = context.rejected.get(item["uid"]) if context else item.get("cn")
                if previous:
                    lines.append(f"当前错误译文（保留原有语气，修正上述问题）：{previous}")
                if item.get("slots"):
                    sep = item["separator"]
                    lines.append(f"必须输出 {len(item['slots']) - 1} 个 {sep}，按以下各段修正：")
                    for index, part in enumerate(item["jp"].split(sep), 1):
                        lines.append(f"片段 {index}: {json.dumps(part, ensure_ascii=False)}")

    lines.append("")
    lines.append(f"输入（{len(group)} 条，按顺序翻译）:")
    for item in group:
        label = item_label(item)
        jp = item["jp"]
        speaker = item.get("speaker", "")
        field = item.get("field", "")
        if item.get("slots"):
            full = "".join(node["text"] for node in item["description"])
            lines.append(f"完整效果（仅参考）: {full}")
            if item.get("term_refs"):
                lines.append("关联术语：" + "、".join(item["term_refs"]))
            lines.append(f"[{label}] （{len(item['slots'])} 段，分隔符 {item['separator']}） {jp}")
        elif speaker:
            lines.append(f"[{label}] （{resolve_character_cn(speaker, names_map)}） {jp}")
        elif category == "resource" and item.get("command"):
            role = {"title": "标题", "narration": "旁白", "choice": "选项"}.get(item["command"], "台词")
            lines.append(f"[{label}] （{role}） {jp}")
        elif category != "resource" and field and field != jp:
            lines.append(f"[{label}] （{field}） {jp}")
        else:
            lines.append(f"[{label}] {jp}")
    lines.append("")
    lines.append("直接输出 JSON 结果（不要任何解释或代码块标记）。")
    return "\n".join(lines)


# ── Response Parsing & Validation ────────────────────────────────────────────


class PartialTranslationError(RuntimeError):
    """Some items in a batch failed while verified translations were kept."""

    def __init__(self, message: str, translations: dict[str, str], failures: dict[str, str]):
        super().__init__(message)
        self.translations = translations
        self.failures = failures


_FENCE_RE = re.compile(r"```[^\n`]*\r?\n?(.*?)\r?\n?```", re.S)
_COMPLETE_ITEM_RE = re.compile(
    r'\{\s*"id"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,\s*"translation"\s*:\s*"((?:[^"\\]|\\.)*)"\s*\}'
)


def _json_body(content: str) -> str:
    text = content.strip()
    fence = _FENCE_RE.fullmatch(text)
    return fence.group(1).strip() if fence else text


def salvage_truncated_json(partial: str) -> str:
    """Recover complete `{"id", "translation"}` objects from a truncated JSON stream."""
    if not partial:
        return ""
    rows = []
    for m in _COMPLETE_ITEM_RE.finditer(partial):
        try:
            row = json.loads(m.group(0))
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    if not rows:
        return ""
    return json.dumps({"translations": rows}, ensure_ascii=False)


def parse_translations(content: str, group: list[dict]) -> dict[str, str]:
    """Map structured response to translations strictly by explicit label."""
    return _parse_response(content, group)[0]


def _parse_response(content, group):
    if not content or not group:
        return {}, "empty_response"
    labels: dict[str, str] = {}
    for item in group:
        label = item_label(item)
        previous = labels.get(label)
        if previous is not None and previous != item["uid"]:
            return {}, "label_collision"
        labels[label] = item["uid"]

    try:
        document = json.loads(_json_body(content))
    except json.JSONDecodeError:
        return {}, "invalid_json"
    rows = document.get("translations") if isinstance(document, dict) else document
    if not isinstance(rows, list):
        return {}, "invalid_schema"

    parsed: dict[str, str] = {}
    rejected: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        label = row.get("id")
        translation = row.get("translation")
        if not isinstance(label, str) or not isinstance(translation, str):
            continue
        uid = labels.get(label)
        if uid is None or uid in rejected:
            continue
        if uid in parsed:
            parsed.pop(uid)
            rejected.add(uid)
            continue
        parsed[uid] = translation
    return parsed, None if parsed else "no_matching_ids"


def _canonical_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def strip_lyric_source_line(item: dict, cn: str) -> str:
    """Reduce a response for a break-terminated generic lyric key to its translation."""
    source = item.get("jp", "")
    if item.get("category") != "generic" or not source.endswith(LINE_BREAKS):
        return cn
    text = strip_line_breaks(cn)
    end = repeated_source_end(text, source.rstrip("\r\n"))
    return strip_line_breaks(text[end:]) if end is not None else text


def normalize_newline_form(item: dict, cn: str) -> str:
    """Match unambiguous source encoding; the validator still checks each description slot."""
    jp = item.get("jp", "")
    if not cn or not jp:
        return cn
    literal_jp = jp.count(r"\n")
    actual_jp = _canonical_newlines(jp).count("\n")
    if item.get("slots") and actual_jp and not literal_jp and r"\n" in cn:
        decoded = cn.replace(r"\n", "\n")
        if _canonical_newlines(decoded).count("\n") == actual_jp:
            return decoded
    if not literal_jp or actual_jp:
        return cn
    if cn.count(r"\n") or _canonical_newlines(cn).count("\n") != literal_jp:
        return cn
    return _canonical_newlines(cn).replace("\n", r"\n")


class _Batch(list):
    """A target list with prompt-only context shared across its retries."""

    def __init__(self, items, context: Context | None = None):
        super().__init__(items)
        self.context = context or Context()
        self.refs = self.context.refs


def _checked(item: dict, cn: str, context: Context) -> tuple[str, str | None]:
    cn = normalize_newline_form(item, strip_lyric_source_line(item, cn))
    return cn, validate_translation(item, cn) or context.term_error(item, cn)


def _request_into(backend, batch: _Batch, names, translations, failures, *, repair=False):
    context = batch.context
    prompt = _build_prompt(batch, failures if repair else None, character_names=names)
    context.metrics["calls"] += 1
    error = None
    try:
        content = backend.translate(prompt)
    except FatalLLMError as exc:
        context.request_errors[error_label(exc)] += 1
        raise
    except OutputTruncatedError as exc:
        error = exc
        content = salvage_truncated_json(exc.partial_content)
    except (LLMError, RequestException, TimeoutError) as exc:
        error = exc
        content = ""
    parsed, invalid = _parse_response(content, batch)
    if error:
        code = "truncated" if isinstance(error, OutputTruncatedError) else (
            "oversize" if is_oversize_error(error) else "api")
        missing = f"{code}: {error_label(error)}"
        context.request_errors[error_label(error) if code == "api" else code] += 1
    elif invalid:
        code = invalid
        missing = f"模型响应无有效译文：{invalid}"
        context.request_errors[invalid] += 1
    else:
        code, missing = "missing_id", "响应缺少该 UID 的唯一有效译文"
    for item in batch:
        uid = item["uid"]
        if uid not in parsed:
            reason, kind = missing, code
        else:
            cn, reason = _checked(item, parsed[uid], context)
            if not reason:
                translations[uid] = cn
                failures.pop(uid, None)
                context.last_errors.pop(uid, None)
                continue
            context.rejected[uid] = cn
            kind = validation_code(reason)
        failures[uid] = reason
        context.last_errors[uid] = kind
        if context.metrics["calls"] == 1:
            context.first_errors[uid] = kind
    return error


def translate_group(
    group: list[dict],
    *,
    backend,
    character_names: dict[str, str] | None = None,
) -> dict[str, str]:
    """Salvage truncated output, split overflows, then repair only rejected rows."""
    context = group.context if isinstance(group, _Batch) else Context(refs=_batch_refs(group))
    translations = {}
    failures = {}

    def request(batch: _Batch, *, repair=False):
        return _request_into(backend, batch, character_names, translations, failures, repair=repair)

    def translate(batch: _Batch):
        error = request(batch)
        if context.metrics["calls"] == 1:
            context.metrics["first_pass"] = len(translations)
        pending = [item for item in batch if item["uid"] in failures]
        if not pending:
            return
        if is_oversize_error(error):
            if len(pending) > 1:
                split = len(pending) // 2
                translate(_Batch(pending[:split], context))
                translate(_Batch(pending[split:], context))
            elif len(batch) > 1:
                translate(_Batch(pending, context))
            return
        # Network retries already happen in the backend. Never multiply them per row.
        if error:
            return
        error = request(_Batch(pending, context), repair=True)
        # Two wholly unusable responses must not fan out into one API call per row.
        if not translations and not context.rejected and not error:
            return
        if len(batch) > 1 and (not error or is_oversize_error(error)):
            for item in pending:
                if item["uid"] in failures:
                    error = request(_Batch([item], context), repair=True)
                    if error and not is_oversize_error(error):
                        break

    translate(group if isinstance(group, _Batch) else _Batch(group, context))
    context.metrics["repaired"] = len(translations) - context.metrics["first_pass"]
    if failures:
        details = "; ".join(f"{uid}: {reason}" for uid, reason in list(failures.items())[:10])
        raise PartialTranslationError(
            f"{len(failures)}/{len(group)} items failed ({details})", translations, failures
        )
    return translations


# ── Contextual batching ──────────────────────────────────────────────────────


def group_key(item: dict) -> str:
    return f"{item.get('category', '')}:{item.get('file', '')}"


def _chunks(story, wanted, start, end, size, ceiling, contextual):
    chunk = []
    chars = 0
    last_kind = None
    for i in range(start, end):
        item = story[i]
        if item["uid"] not in wanted:
            continue
        kind = strategy(item)
        if kind == "choice":
            kind = ("choice", item.get("line"))
        elif kind == "narration":
            kind = "dialogue"
        length = len(item["jp"])
        if item.get("slots"):
            length += sum(len(node["text"]) for node in item["description"])
        if chunk and (
            kind != last_kind or len(chunk) >= size or chars + length > ceiling
            or ((contextual or kind == "lyrics") and i - chunk[-1] > 4)
        ):
            yield chunk
            chunk = []
            chars = 0
        chunk.append(i)
        chars += length
        last_kind = kind
    if chunk:
        yield chunk


def build_batches(
    items: list[dict],
    batch_size: int,
    *,
    max_batch_chars: int = 6000,
    context_items: list[dict] | None = None,
) -> list[list[dict]]:
    if batch_size <= 0 or max_batch_chars <= 0:
        raise ValueError("batch_size and max_batch_chars must be positive")
    groups = {}
    for item in items:
        groups.setdefault(group_key(item), {})[item["uid"]] = item
    source = {}
    for item in context_items if context_items is not None else items:
        key = group_key(item)
        if key in groups and (item.get("field") != "name" or item["uid"] in groups[key]):
            source.setdefault(key, {})[item["uid"]] = item

    batches = []
    for key, wanted in groups.items():
        by_uid = source.get(key, {})
        by_uid.update(wanted)
        story = list(by_uid.values())
        resource = story[0].get("category") == "resource"
        if resource:
            story.sort(key=story_order)
        ranges = scene_ranges(story) if resource else [(0, len(story))]
        for start, end in ranges:
            chunks = _chunks(story, wanted, start, end, batch_size, max_batch_chars, resource)
            for chunk in chunks:
                context = Context()
                if resource or strategy(story[chunk[0]]) == "lyrics":
                    context.window = story[max(start, chunk[0] - 3):min(end, chunk[-1] + 4)]
                else:
                    for i in range(max(0, chunk[0] - 8), min(len(story), chunk[-1] + 9)):
                        neighbor = story[i]
                        if neighbor["uid"] not in wanted and neighbor.get("status") == "existing":
                            add_ref(context, neighbor)
                            if len(context.refs) >= MEMORY_LIMIT // 2:
                                break  # Reserve space for cross-file matches.
                batches.append(_Batch((story[i] for i in chunk), context))
    return batches


def should_translate(item: dict, skip_changed: bool) -> bool:
    return item["status"] == "new" or (not skip_changed and item["status"] == "changed")


def _batches(config, items, targets):
    llm = config.get("llm", {})
    return build_batches(
        targets, llm.get("batch_size", 20), max_batch_chars=llm.get("max_batch_chars", 6000),
        context_items=items,
    )


def repair_items(config, items, failures: dict[str, str], backend=None) -> dict[str, str]:
    """One file-check repair pass. Return only valid replacements for the requested UIDs."""
    policy = Policy(config)
    targets = [item for item in items if item["uid"] in failures]
    valid = {}
    reasons = failures.copy()
    client = backend
    try:
        for batch in _batches(config, items, targets):
            policy.prepare(batch, batch.context)
            for item in batch:
                batch.context.rejected[item["uid"]] = item["cn"]
            if client is None:
                client = create_backend(config)
            _request_into(client, batch, policy.names, valid, reasons, repair=True)
    finally:
        if backend is None and client is not None:
            client.close()
    return valid


# ── Single-writer scheduler ──────────────────────────────────────────────────


def _accept(state, item, cn, origin, counts):
    state.accept(item, cn, origin)
    item["cn"] = cn  # Later batches read this same object in their context window.
    counts[origin] += 1


def _plan_file(state, key, config, policy, counts, report):
    items = state.items(key)
    targets = [item for item in items if item["cn"] is None and should_translate(item, False)]
    for batch in _batches(config, items, targets):
        context = batch.context
        policy.prepare(batch, context)
        pending = []
        for item in batch:
            if item.get("slots"):
                item["term_refs"] = state.description_refs(item)
            local = policy.local_decision(item, context)
            if local:
                cn, origin = local
                if origin == "kept":
                    _accept(state, item, cn, origin, counts)
                    state.review(item, "原文已更新，按 keep 策略沿用旧译文")
                    continue
                cn, reason = _checked(item, cn, context)
                if not reason:
                    _accept(state, item, cn, origin, counts)
                    continue
                if origin == "locked":
                    report.failure(state, item, reason, "locked")
                    counts["failed"] += 1
                    continue

            candidates = state.memory(item, limit=MEMORY_LIMIT)
            cn = memory_translation(item, candidates)
            if cn:
                cn, reason = _checked(item, cn, context)
                if not reason:
                    _accept(state, item, cn, "memory", counts)
                    continue
            for row in candidates:
                if row["category"] != item["category"] or row["origin"] in ("kept", "locked"):
                    continue
                if row.get("file") == item["file"] and row.get("scene") != item.get("scene"):
                    continue
                add_ref(context, row)
            pending.append(item)
        if len(pending) < len(batch):
            state.commit()
        if pending:
            yield batch if len(pending) == len(batch) else _Batch(pending, context)


# Network and provider errors must never turn a failed sync into a published package.
_UNUSABLE = {"api", "invalid_json", "invalid_schema", "empty_response", "no_matching_ids"}


def _fallback(item, context):
    # Reuse old text only for a cosmetic source change, and only after validation.
    prior = item.get("existing_cn")
    if (prior and item.get("old_jp") and item["old_jp"].split() == item["jp"].split()
            and not validate_translation(item, prior) and not context.term_error(item, prior)):
        mode = "previous"
    else:
        mode = "source"
    return {"source_hash": item["source_hash"], "mode": mode}


def run(
    config: dict | None = None,
    paths: dict[str, Path] | None = None,
    backend=None,
) -> dict[str, int]:
    """Keep at most one outstanding request per file; only the caller touches SQLite."""
    cfg = config if config is not None else load_config()
    policy = Policy(cfg)
    cache_dir = get_cache_dir(paths if paths is not None else resolve_paths(cfg))
    workers = cfg.get("llm", {}).get("max_concurrent", 5)
    limit = cfg.get("llm", {}).get("max_fallback_items", 0)
    if type(limit) is not int or not 0 <= limit <= 10:
        raise ValueError("llm.max_fallback_items must be an integer between 0 and 10")
    if workers < 1:
        raise ValueError("llm.max_concurrent must be positive")
    report = TranslationReport(cfg)
    approvals = {}
    outage_streak = 0
    counts = Counter(dict.fromkeys((
        "files", "batches", "machine", "memory", "locked", "kept", "reviewed", "failed",
        "calls", "first_pass", "repaired", "prompt_tokens", "completion_tokens", "total_tokens",
    ), 0))
    client = backend
    usage_before = Counter(getattr(client, "usage", {}))
    active = {}
    ready = deque()
    fatal = None
    try:
        with State(cache_dir) as state, ThreadPoolExecutor(max_workers=workers) as pool:
            state.set("ready", False)
            state.set("fallbacks", {})
            state.commit()
            files = iter(state.pending_files())
            while True:
                while not fatal and len(active) < workers:
                    if ready:
                        batches = ready.popleft()
                    else:
                        key = next(files, None)
                        if key is None:
                            break
                        counts["files"] += 1
                        batches = _plan_file(state, key, cfg, policy, counts, report)
                    batch = next(batches, None)
                    if batch is None:
                        continue
                    if client is None:
                        client = create_backend(cfg)
                    task = pool.submit(translate_group, batch, backend=client, character_names=policy.names)
                    active[task] = batch, batches
                if not active:
                    break
                done, _ = wait(active, return_when=FIRST_COMPLETED)
                for task in done:
                    batch, batches = active.pop(task)
                    counts["batches"] += 1
                    counts.update(batch.context.metrics)
                    failed = {}
                    try:
                        result = task.result()
                    except FatalLLMError as exc:
                        fatal = f"LLM request rejected: {error_label(exc)}"
                        result, failed = {}, {item["uid"]: fatal for item in batch}
                        for uid in failed:
                            batch.context.first_errors.setdefault(uid, "fatal")
                            batch.context.last_errors[uid] = "fatal"
                    except PartialTranslationError as exc:
                        result, failed = exc.translations, exc.failures
                    context = batch.context
                    report.batch(batch, failed)
                    if not result and failed and all(context.last_errors[u] in _UNUSABLE for u in failed):
                        outage_streak += 1
                        if outage_streak >= 3 and not fatal:
                            fatal = f"LLM circuit open: {outage_streak} consecutive unusable batches"
                    else:
                        outage_streak = 0
                    for item in batch:
                        uid = item["uid"]
                        if uid in failed:
                            code = context.last_errors[uid]
                            report.failure(state, item, failed[uid], code, context.rejected.get(uid))
                            counts["failed"] += 1
                            if (counts["failed"] <= limit and code in {
                                "placeholder", "newline", "markup", "segments", "empty", "numbers",
                                "untranslated", "brackets", "validation", "missing_id",
                            }):
                                approvals[item["segment_id"]] = _fallback(item, context)
                        else:
                            _accept(state, item, result[uid], "machine", counts)
                    state.commit()
                    ready.append(batches)
    finally:
        if backend is None and client is not None:
            client.close()
    counts.update(Counter(getattr(client, "usage", {})) - usage_before)
    if fatal or len(approvals) != counts["failed"]:
        approvals.clear()
    counts["fallbacks"] = len(approvals)
    report.write(cache_dir, approvals, fatal)
    with State(cache_dir) as state:
        state.set("translation_metrics", dict(counts))
        state.set("fallbacks", approvals)
    print(f"Translation: {dict(counts)}", flush=True)
    if fatal:
        raise FatalLLMError(fatal)
    if counts["failed"] and not approvals:
        raise RuntimeError(f"{counts['failed']} translations failed; see the manual review queue and reports/translation_failures.json")
    if approvals:
        print(f"::warning::Using {len(approvals)} temporary fallbacks; unresolved items will be retried.", flush=True)
    return dict(counts)


def main() -> None:
    try:
        run()
    except (RuntimeError, ValueError) as exc:
        print(f"  [ERROR] {exc}", flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
