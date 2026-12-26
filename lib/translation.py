"""Translation decisions and prompt context. No database or network access."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from lib.characters import CHARACTER_NAMES_DEFAULTS, resolve_character_cn
from lib.text_utils import LINE_BREAKS, VERBATIM_MASTER_FIELDS


STRATEGIES = {
    "description": "效果描述：结合完整句子翻译指定片段。每条 translation 只返回待译片段，按原顺序用指定分隔符连接。保留每段的数字、正负号、标签和换行；助词可译为空但不能少分隔符。不要输出整句参考或字段名。",
    "dialogue": "角色台词：结合前后文判断指代和情绪，保留角色的称呼、语气和停顿。",
    "narration": "旁白和标题：保持叙事视角与时态连贯，标题凝练，不添加人物口吻。",
    "choice": "分支选项：代入玩家，简洁、平行且相互区分，不补写选择的结果。",
    "lyrics": "歌词：结合相邻歌词保持意象与节奏，只返回本行译文，不重复日文或末尾换行。",
    "master": "游戏数据：数值、单位、正负号和触发条件须准确，技能术语统一；创作者姓名原样保留。",
    "ui": "界面文案：优先固定译法，按钮与菜单保持简短，不加解释或冗余标点。",
}


def strategy(item: dict) -> str:
    if "description" in item:
        return "description"
    category = item.get("category")
    if category == "resource":
        if item.get("field", "").startswith("text[") or item.get("command") == "choice":
            return "choice"
        return "narration" if item.get("command") in ("narration", "title") else "dialogue"
    if category == "master":
        return "master"
    if category == "generic" and item["jp"].endswith(LINE_BREAKS):
        return "lyrics"
    return "ui"


@dataclass(slots=True)
class Context:
    refs: list[tuple[str, str]] = field(default_factory=list)
    window: list[dict] = field(default_factory=list)
    profiles: dict[str, str] = field(default_factory=dict)
    terms: dict[str, list[dict]] = field(default_factory=dict)
    rejected: dict[str, str] = field(default_factory=dict)
    metrics: Counter = field(default_factory=Counter)
    first_errors: dict[str, str] = field(default_factory=dict)
    last_errors: dict[str, str] = field(default_factory=dict)
    request_errors: Counter = field(default_factory=Counter)

    def term_error(self, item: dict, cn: str) -> str | None:
        for term in self.terms.get(item["uid"], ()):
            if not term.get("locked", True):
                continue
            if term["cn"] not in cn or (term["jp"] == item["jp"] and term["cn"] != cn):
                return f"固定术语必须使用 {term['jp']} → {term['cn']}"
        return None


class Policy:
    def __init__(self, config: dict):
        options = config.get("translation", {})
        self.names = config.get("character_names", CHARACTER_NAMES_DEFAULTS)
        fallback = "keep" if config.get("llm", {}).get("skip_changed", True) else "retranslate"
        self.changed = options.get("changed_policy", fallback)
        if self.changed not in ("keep", "review", "retranslate"):
            raise ValueError("translation.changed_policy must be keep, review or retranslate")
        self.profiles = {
            resolve_character_cn(key, self.names): profile
            for key, profile in options.get("character_profiles", {}).items()
        }
        self.terms = options.get("terms", [])
        for term in self.terms:
            if not all(isinstance(term.get(k), str) and term[k].strip() for k in ("jp", "cn")):
                raise ValueError("translation.terms requires nonempty jp and cn strings")
            if not isinstance(term.get("locked", True), bool):
                raise ValueError("translation.terms.locked must be a boolean")
            if term.get("scope") not in (None, "resource", "generic", "localization", *STRATEGIES):
                raise ValueError(f"Unknown translation term scope: {term['scope']}")

    def prepare(self, items: list[dict], context: Context) -> None:
        for item in items:
            speaker = resolve_character_cn(item.get("speaker", ""), self.names)
            lead = resolve_character_cn(item.get("file_context", {}).get("character", ""), self.names)
            for name in (speaker, lead):
                if name in self.profiles:
                    context.profiles[name] = self.profiles[name]
            if self.terms:
                context.terms[item["uid"]] = self._matching_terms(item, speaker)

    def _matching_terms(self, item: dict, speaker: str) -> list[dict]:
        matches = {}
        for term in self.terms:
            jp = term["jp"]
            if jp not in item["jp"]:
                continue
            if term.get("scope") not in (None, item.get("category"), strategy(item)):
                continue
            if any(k in term and term[k] != item.get(k) for k in ("file", "field")):
                continue
            if "speaker" in term and resolve_character_cn(term["speaker"], self.names) != speaker:
                continue
            rank = sum(k in term for k in ("scope", "speaker", "field", "file"))
            if jp not in matches or rank > matches[jp][0]:
                matches[jp] = rank, term
            elif rank == matches[jp][0] and term["cn"] != matches[jp][1]["cn"]:
                raise ValueError(f"Conflicting glossary entries for {jp!r} in {item['uid']}")
        # A name or phrase takes precedence over a shorter term inside that phrase.
        remaining = item["jp"]
        selected = []
        for jp in sorted(matches, key=len, reverse=True):
            if jp in remaining:
                selected.append(matches[jp][1])
                remaining = remaining.replace(jp, "\0")
        return selected

    def local_decision(self, item: dict, context: Context) -> tuple[str, str] | None:
        for term in context.terms.get(item["uid"], ()):
            if term.get("locked", True) and term["jp"] == item["jp"]:
                return term["cn"], "locked"
        if item.get("category") == "master" and item.get("field") in VERBATIM_MASTER_FIELDS:
            return item["jp"], "locked"
        prior = item.get("existing_cn")
        if item["status"] == "changed" and prior:
            if self.changed == "keep":
                return prior, "kept"
            if self.changed == "review" and item.get("old_jp"):
                # Never infer that a number, sign, punctuation or wording change is cosmetic.
                if item["old_jp"].split() == item["jp"].split():
                    return prior, "reviewed"
        return None


_TRUST = {"locked": 3, "reviewed": 3, "upstream": 2, "machine": 1, "memory": 1}
MEMORY_LIMIT = 8


def memory_translation(item: dict, candidates: list[dict]) -> str | None:
    """Only reuse an exact, unambiguous translation within its original scope."""
    kind = strategy(item)
    if kind == "lyrics" or len(candidates) > MEMORY_LIMIT:
        return None
    best = 0
    choices = set()
    for row in candidates:
        if row["jp"] != item["jp"] or row["category"] != item["category"]:
            continue
        if kind == "description" and row["source_hash"] != item["source_hash"]:
            continue
        if row["field"] != item["field"] or (row.get("speaker") or "") != (item.get("speaker") or ""):
            continue
        if row.get("command") != item.get("command") or row.get("scene") != item.get("scene"):
            continue
        if row["origin"] == "locked" and row.get("file") != item.get("file"):
            continue  # A file-specific glossary override is not a global lock.
        rank = _TRUST.get(row["origin"], 0)
        if not rank or rank < best:
            continue
        if item["category"] == "resource":
            # Never infer voice from another character's text or reuse generic machine dialogue.
            if rank < 2 or (kind == "dialogue" and not item.get("speaker")):
                continue
        if rank > best:
            choices.clear()
            best = rank
        choices.add(row["cn"])
    return choices.pop() if len(choices) == 1 else None


def format_ref(jp: str, cn: str) -> tuple[str, str]:
    def compact(value: str) -> str:
        text = value.strip("\r\n").replace("\r\n", r"\n").replace("\n", r"\n")
        return text if len(text) <= 100 else text[:97] + "..."

    return compact(jp), compact(cn)


def add_ref(context: Context, item: dict) -> None:
    if len(context.refs) >= MEMORY_LIMIT or item.get("field") in VERBATIM_MASTER_FIELDS:
        return
    cn = item.get("cn") or item.get("existing_cn")
    if cn and item.get("field") != "name" and item["jp"] != "{user}":
        pair = format_ref(item["jp"], cn)
        if pair not in context.refs:
            context.refs.append(pair)


def story_order(item: dict) -> tuple[int, int]:
    choice = re.fullmatch(r"text\[(\d+)\]", item.get("field", ""))
    return item.get("line", 0), int(choice[1]) if choice else 0


def scene_ranges(story: list[dict]):
    """Use parsed scene changes and titles, including ones that already have translations."""
    start = 0
    for index in range(1, len(story)):
        prev, curr = story[index - 1], story[index]
        if (
            curr.get("scene") != prev.get("scene")
            or curr.get("command") == "title"
            or curr.get("line", 0) - prev.get("line", 0) > 40
        ):
            yield start, index
            start = index
    yield start, len(story)
