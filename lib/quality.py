"""Shared translation checks and source-relative ADV regression reports."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter, defaultdict

from lib.master_description import description_error
from lib.parser_resource import _normalize_resource_translation, wrap_resource_translation
from lib.script_checker import (
    check_events,
    command_structure,
    markup_tokens,
    parse_adv,
    placeholders,
    source_parity,
    summarize_script,
    text_spans,
    unescaped_tokens,
)
from lib.text_utils import VERBATIM_MASTER_FIELDS, looks_like_japanese_source


_STAT = re.compile(
    r"(?:[+\-×][ \t]*)?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?(?:[ \t]*%)?"
    r"|[+\-×](?=[ \t]*\{)|%"
)


def _stats(text: str) -> Counter:
    text = unicodedata.normalize("NFKC", text).replace("−", "-")
    return Counter(re.sub(r"[, \t]", "", token) for token in _STAT.findall(text))


def _brackets(text: str) -> Counter:
    return Counter(token for _, token in unescaped_tokens(text) if token in "[]")


def _breaks(text: str) -> int:
    return text.count("\n") + text.count("\r") - text.count("\r\n")


def validate_translation(item: dict, cn: str) -> str | None:
    """Reject invalid new translations. Trusted upstream text is not an LLM response."""
    if not cn.strip():
        return "空译文"
    jp = item.get("jp", "")
    category = item.get("category")
    if item.get("slots") and (error := description_error(item, cn)):
        return error
    if category == "generic":
        # Lyrics have an optional trailing record separator outside the actual text.
        jp = re.sub(r"(?:\r\n|[\r\n])\Z", "", jp)
        cn = re.sub(r"(?:\r\n|[\r\n])\Z", "", cn)
    if _breaks(jp) != _breaks(cn):
        return r"换行数量与原文不一致（原文中的字面 \n 必须原样保留）"
    if jp.count(r"\n") != cn.count(r"\n") or jp.count(r"\r") != cn.count(r"\r"):
        return r"字面 \n 或 \r 数量与原文不一致"
    if ("{" in jp or "{" in cn) and placeholders(jp) != placeholders(cn):
        return "占位符与原文不一致"
    credit = category == "master" and item.get("field") in VERBATIM_MASTER_FIELDS
    if not credit and cn.strip() == jp.strip() and looks_like_japanese_source(jp):
        return "译文与日文原文相同，疑似未翻译"
    if category == "master" and not credit and _stats(jp) != _stats(cn):
        return "数值、正负号或百分比与原文不一致"
    if ("<" in jp or "<" in cn) and markup_tokens(jp) != markup_tokens(cn):
        return "标签结构与原文不一致"
    if category == "resource":
        if ("[" in cn or "]" in cn) and _brackets(cn) - _brackets(jp):
            return "资源译文含有未转义的方括号 [ 或 ]，会破坏指令解析"
        if item.get("field") == "name" and any(t == "=" for _, t in unescaped_tokens(cn)):
            return "角色名含有未转义的等号"
        if r"\n" in jp and any(s.strip() and not t.strip() for s, t in zip(jp.split(r"\n"), cn.split(r"\n"))):
            return "译文包含空段落"
    return None


_STRUCTURE = {
    "line_count_mismatch", "command_mismatch", "non_text_command_modified",
    "non_text_param_modified", "missing_text_field",
}


def _render(field: str, jp: str, cn: str) -> str:
    if field == "name":
        return cn
    if field.startswith("text["):
        return _normalize_resource_translation(cn)
    return wrap_resource_translation(jp, cn)


def _trusted_line(source: dict, target: dict, items: dict) -> bool:
    """Can trusted text alone explain a malformed line, without touching its skeleton?"""
    raw = source["raw"]
    for key, (start, end) in reversed(text_spans(source)):
        field = "text" if key == "title" else key
        item = items.get((source["line"], field))
        if item:
            cn = item.get("existing_cn" if item.get("fresh") else "cn")
            if cn:
                raw = raw[:start] + _render(field, raw[start:end], cn) + raw[end:]
    return raw == target["raw"]


def _signature(issue: dict, event: dict | None, original: dict | None, item: dict | None) -> str:
    # Anchor to the logical field or the original command, never a physical line
    # number. Include actual differing parameters, not just their names.
    code = issue["code"]
    detail = issue["message"]
    if code in _STRUCTURE and event:
        detail = (detail, command_structure(event))
    anchor = (item or {}).get("segment_id") or (original or event or {}).get("raw", "")
    parts = (issue["file"], anchor, code, issue["severity"], issue["command"], issue["field"], detail)
    return hashlib.blake2s(repr(parts).encode(), digest_size=16).hexdigest()


def audit_adv(
    source: str,
    baseline: str,
    built: str,
    filename: str,
    items: list[dict],
    *,
    check_untranslated: bool = True,
    script_summary: bool = False,
    trusted_baseline_file: bool = False,
) -> dict:
    """Compare a generated script with the official and trusted-only versions.

    A generated baseline can share builder bugs with the output. It is evidence
    for text issues, not permission to drop a command or alter a parameter.
    A CLI-supplied, independently trusted script does not have that limitation.
    """
    by_field = {(i["line"], i["field"]): i for i in items}
    original = parse_adv(source)
    versions = {source: original}
    for text in (baseline, built):
        if text not in versions:
            versions[text] = parse_adv(text, reuse=versions.get(baseline, original))

    reports = {}
    for text, events in versions.items():
        issues = check_events(events, filename, check_untranslated=check_untranslated)
        if events is original:
            locations = {event["line"]: (event, event) for event in events}
        else:
            parity, aligned = source_parity(original, events, file=filename)
            issues.extend(parity)
            locations = {event["line"]: (event, src) for src, event in aligned}
        for issue in issues:
            event, src = locations.get(issue["line"], (None, None))
            field = "text" if issue["field"] == "title" else issue["field"]
            item = by_field.get((src["line"], field)) if src else None
            issue["fingerprint"] = _signature(issue, event, src, item)
            issue["uid"] = ""
            if (text == built and item and item.get("fresh") and issue["code"] not in _STRUCTURE
                    and event["type"] == src["type"] and item.get("cn") is not None):
                span = dict(text_spans(event)).get(issue["field"])
                source_span = dict(text_spans(src)).get(issue["field"])
                if span and source_span:
                    jp = src["raw"][source_span[0]:source_span[1]]
                    value = event["raw"][span[0]:span[1]]
                    if jp == item.get("jp", jp) and value != jp and (
                        value == item["cn"] or value == _render(field, jp, item["cn"])
                    ):
                        issue["uid"] = item["uid"]
        reports[text] = (issues, locations)

    # Multiset union (maximum, NOT sum): official errors normally appear in
    # both controls. Consume each matching occurrence once, even on one line.
    official = defaultdict(list)
    inherited = defaultdict(list)
    for issue in reports[source][0]:
        official[issue["fingerprint"]].append(issue)
    if baseline != source:
        counts = Counter()
        for issue in reports[baseline][0]:
            key = issue["fingerprint"]
            counts[key] += 1
            if counts[key] <= len(official.get(key, ())):
                continue
            if not trusted_baseline_file and issue["code"] in _STRUCTURE:
                event, src = reports[baseline][1].get(issue["line"], (None, None))
                if (not src or issue["code"] in {"line_count_mismatch", "command_mismatch"}
                        or not _trusted_line(src, event, by_field)):
                    continue
            inherited[key].append(issue)

    result = []
    summary = dict.fromkeys(("official", "inherited", "introduced", "resolved", "blocking"), 0)
    blocking = []
    for issue in reports[built][0]:
        key = issue["fingerprint"]
        classification = "introduced"
        if official.get(key):
            official[key].pop()
            classification = "official"
        elif inherited.get(key):
            inherited[key].pop()
            classification = "inherited"
        if classification != "introduced":
            issue["uid"] = ""
        block = classification == "introduced" and issue["severity"] == "error"
        issue.update(classification=classification, blocking=block)
        summary[classification] += 1
        result.append(issue)
        if block:
            blocking.append(issue)
    for control in (official, inherited):
        for remaining in control.values():
            for issue in remaining:
                issue.update(classification="resolved", blocking=False, uid="")
                result.append(issue)
                summary["resolved"] += 1
    summary["blocking"] = len(blocking)
    report = {"issues": result, "blocking": blocking, "summary": summary}
    if script_summary:
        report["script_summary"] = summarize_script(built, filename, events=versions[built])
    return report
