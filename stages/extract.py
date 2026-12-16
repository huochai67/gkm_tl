"""Stage 2: Extract translatable items across 4 game formats with sequence-aligned diffing."""

from __future__ import annotations

import difflib
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.characters import resolve_character_cn
from lib.config import get_cache_dir, load_config, resolve_paths
from lib.parser_generic import extract_generic_file
from lib.parser_localization import extract_localization_text
from lib.parser_master import extract_master_table, master_tables
from lib.state import State, digest, file_hash
from lib.parser_resource import (
    extract_resource_text,
    extract_resource_text_from_str,
    get_existing_resource_translation,
    normalize_resource_source,
    parse_adv_context,
    resource_sources_equal,
    split_resource_translation,
)
from lib.text_utils import uid_label


def _group_line_units(items: list[dict], *, is_mod: bool) -> list[dict]:
    """Group extracted resource fields by script line into alignable command units."""
    by_line: dict[int, list[dict]] = {}
    for item in items:
        by_line.setdefault(item["line"], []).append(item)

    units: list[dict] = []
    for line_no, group in by_line.items():
        first_cmd = group[0]["command"]
        cmd_kind = "choicegroup" if first_cmd == "choice" else first_cmd
        fields = {it["field"]: it["jp"] for it in group}
        if cmd_kind == "choicegroup":
            choice_keys = sorted(
                (k for k in fields if k.startswith("text[")),
                key=lambda f: int(f[5:-1]),
            )
            sig = (cmd_kind, len(choice_keys))
        else:
            raw_text = fields.get("text", "")
            if is_mod:
                old_jp, _ = split_resource_translation(raw_text)
                norm = normalize_resource_source(old_jp)
            else:
                norm = normalize_resource_source(raw_text)
            sig = (cmd_kind, norm)
        units.append(
            {
                "line": line_no,
                "cmd_kind": cmd_kind,
                "sig": sig,
                "fields": fields,
            }
        )
    return units


def align_resource_mod_fields(
    server_items: list[dict], mod_items: list[dict]
) -> dict[tuple[int, str], str]:
    """Map `(server_line, field) -> mod_raw_value` using sequence alignment on line shifts."""
    if not server_items or not mod_items:
        return {}

    # Fast path: identical line numbers and command/field layout.
    if len(server_items) == len(mod_items) and all(
        s["line"] == m["line"] and s["command"] == m["command"] and s["field"] == m["field"]
        for s, m in zip(server_items, mod_items)
    ):
        return {(s["line"], s["field"]): m["jp"] for s, m in zip(server_items, mod_items)}

    s_units = _group_line_units(server_items, is_mod=False)
    m_units = _group_line_units(mod_items, is_mod=True)
    s_sigs = [u["sig"] for u in s_units]
    m_sigs = [u["sig"] for u in m_units]

    paired: dict[tuple[int, str], str] = {}

    def _bind(s_u: dict, m_u: dict) -> None:
        for field in s_u["fields"]:
            if field in m_u["fields"]:
                paired[(s_u["line"], field)] = m_u["fields"][field]

    matcher = difflib.SequenceMatcher(None, s_sigs, m_sigs, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for su, mu in zip(s_units[i1:i2], m_units[j1:j2]):
                _bind(su, mu)
        elif tag == "replace" and (i2 - i1) == (j2 - j1):
            # Only pair 1-to-1 replacements of the same command kind in-place;
            # insertions/deletions with mismatched counts stay `new` rather than
            # stealing an unrelated neighbour's translation.
            for su, mu in zip(s_units[i1:i2], m_units[j1:j2]):
                if su["cmd_kind"] == mu["cmd_kind"]:
                    _bind(su, mu)
    return paired


def add_fallback_items(primary_items: list[dict], fallback_items: list[dict]) -> list[dict]:
    """Keep primary entries and fill untranslated or missing ones from fallback."""
    items = [dict(item) for item in primary_items]
    by_uid = {item["uid"]: item for item in items}
    for item in fallback_items:
        current = by_uid.get(item["uid"])
        if current is None:
            copied = dict(item)
            by_uid[copied["uid"]] = copied
            items.append(copied)
        elif current.get("status") == "new" and item.get("status") == "existing":
            current["existing_cn"] = item["existing_cn"]
            current["status"] = "existing"
    return items


def tag_labels(items: list[dict]) -> None:
    """Attach the 16-hex request digest `hash` to each item."""
    for item in items:
        item["hash"] = uid_label(item["uid"])


@dataclass
class ChangeSet:
    added: set[str] = field(default_factory=set)
    modified: set[str] = field(default_factory=set)
    removed: set[str] = field(default_factory=set)
    unchanged: set[str] = field(default_factory=set)

    def counts(self):
        return {name: len(files) for name, files in vars(self).items()}


def _resource(fp, primary, fallback, character_names):
    server = extract_resource_text_from_str(fp.read_text(encoding="utf-8"), with_context=True)
    layers = []
    for source, origin in ((primary, "upstream"), (fallback, "nightly")):
        if source:
            layers.append((align_resource_mod_fields(server, extract_resource_text(source)), origin))
    speakers = {i["line"]: i["jp"] for i in server if i["field"] == "name"}
    context = parse_adv_context(fp.stem)
    for item in server:
        line, field_name, jp = item["line"], item["field"], item["jp"]
        key = (line, field_name)
        item.update(uid=f"{fp.stem}:{line}:{field_name}", file=fp.name, category="resource",
                    existing_cn="", status="new")
        for mapping, origin in layers:
            if key not in mapping:
                continue
            old, cn = get_existing_resource_translation(field_name, mapping[key], jp)
            if cn:
                item.update(existing_cn=cn, origin=origin, status="existing")
                if not resource_sources_equal(old, jp):
                    item.update(status="changed", old_jp=old)
                break
        if jp == "{user}":
            item.update(existing_cn=jp, status="existing")
        if field_name == "name":
            item["existing_cn"] = item["existing_cn"] or resolve_character_cn(jp, character_names)
            item["status"] = "existing"
        else:
            item.update(speaker=speakers.get(line, ""), file_context=context)
    return server


def _overlay_files(root: Path) -> dict[str, Path]:
    return {fp.relative_to(root).as_posix(): fp for fp in root.rglob("*")
            if fp.is_file() and fp.name != ".etag" and fp != root / "version.txt"}


def _generic(key, primary, fallback):
    def read(fp):
        if not fp:
            return []
        if key == "local-files/localization.json":
            return extract_localization_text(fp)
        return extract_generic_file(fp, key)
    items = read(primary)
    if fallback:
        trusted = {item["uid"] for item in items if item["status"] == "existing"}
        items = add_fallback_items(items, read(fallback))
        for item in items:
            if item["status"] == "existing" and item["uid"] not in trusted:
                item["origin"] = "nightly"
    return items


def _invalidate_policy(state, cfg):
    policy = digest(cfg.get("translation", {}), cfg.get("llm", {}).get("skip_changed", True))
    if state.get("policy", policy) != policy:
        state.db.execute("""UPDATE segments SET cn=NULL, origin='', review=NULL
            WHERE origin IN ('kept','locked','machine','memory')""")
    state.set("policy", policy)


def run(config: dict | None = None, paths: dict[str, Path] | None = None) -> ChangeSet:
    """Index changed files, keeping all four formats and the overlay inventory in one transaction."""
    cfg = config if config is not None else load_config()
    resolved = paths if paths is not None else resolve_paths(cfg)
    cache = get_cache_dir(resolved)
    server = resolved["server_cache"]
    mod = resolved["mod_cache"]
    nightly = resolved["nightly_mod_cache"] if cfg.get("github", {}).get("use_nightly", True) else None
    names = cfg.get("character_names", {})
    names_key = digest(names)
    lib = Path(__file__).resolve().parents[1] / "lib"
    parser_keys = {name: file_hash(lib / f"parser_{name}.py")
                   for name in ("resource", "master", "generic", "localization")}
    parser_keys["master"] = digest(parser_keys["master"], file_hash(lib / "master.py"),
                                     file_hash(lib / "master_description.py"))
    common = digest(file_hash(Path(__file__)), file_hash(lib / "text_utils.py"))
    raw = {f"local-files/resource/{p.name}": p for p in (server / "res_raw").glob("adv_*.txt")}
    log = server / "download_log.json"
    octo = json.loads(log.read_text(encoding="utf-8")) if log.exists() else {}
    primary = _overlay_files(mod)
    fallback = _overlay_files(nightly) if nightly else {}
    changes = ChangeSet()
    with State(cache) as state:
        state.set("ready", False)
        _invalidate_policy(state, cfg)
        known = dict(state.db.execute("SELECT path,fingerprint FROM files"))
        tables = {f"local-files/masterTrans/{name}.json": value
                  for name, value in master_tables(server / "master", state.input_hash).items()}
        snapshot = cache / "master_source_snapshot.json"
        legacy = (json.loads(snapshot.read_text(encoding="utf-8"))
                  if not state.get("indexed") and snapshot.exists() else {})
        inventory = {}
        for key in sorted(raw.keys() | tables.keys() | primary.keys() | fallback.keys()):
            main_fp, extra_fp = primary.get(key), fallback.get(key)
            main_hash = state.input_hash(main_fp) if main_fp else ""
            extra_hash = state.input_hash(extra_fp) if extra_fp else ""
            if main_fp or extra_fp:
                inventory[key] = ("mod_cache" if main_fp else "nightly_mod_cache", main_hash or extra_hash)
            if key in raw:
                category = "resource"
                fp = raw[key]
                source = (state.input_hash(fp, octo.get(fp.name, "")), names_key)
            elif key in tables:
                category, source = "master", tables[key]
            elif key.startswith("local-files/genericTrans/") and key.endswith(".json"):
                category, source = "generic", ""
            elif key == "local-files/localization.json":
                category, source = "localization", ""
            else:
                continue  # Non-text files are copied by the builder without parsing.
            fingerprint = digest(common, parser_keys[category], source, main_hash, extra_hash)
            previous = known.pop(key, None)
            if previous == fingerprint:
                changes.unchanged.add(key)
                continue
            (changes.modified if previous else changes.added).add(key)
            prior = state.items(key) if previous else []
            if category == "resource":
                items = _resource(raw[key], main_fp, extra_fp, names)
            elif category == "master":
                old_jp = {i["uid"]: (i.get("old_jp") or i["jp"]) if not i["fresh"] else i["jp"]
                          for i in prior if i["cn"] or i["status"] == "changed"}
                items = extract_master_table(
                    server / "master", Path(key).stem, mod / "local-files/masterTrans",
                    nightly / "local-files/masterTrans" if nightly else None, old_jp or legacy,
                )
                for item in items:
                    if item["status"] == "changed":
                        item["old_jp"] = old_jp.get(item["uid"]) or legacy.get(item["uid"])
            else:
                items = _generic(key, main_fp, extra_fp)
            tag_labels(items)
            state.replace(key, category, fingerprint, items, previous=prior)
        changes.removed.update(known)
        state.db.executemany("DELETE FROM files WHERE path=?", ((key,) for key in known))
        state.set("overlays", inventory)
        state.set("indexed", True)
        state.set("changes", changes.counts())
    print(f"Extraction: {changes.counts()}", flush=True)
    return changes


def main() -> None:
    run()


if __name__ == "__main__":
    main()
