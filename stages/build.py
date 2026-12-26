"""Stage 4: Build plugin-compatible output via 3-layer overlay merge and script validation."""

from __future__ import annotations

import json
import os
import shutil
import sys
from tempfile import TemporaryDirectory
from datetime import date
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.config import get_cache_dir, load_config, resolve_paths
from lib.master_description import materialize_description
from lib.parser_master import (
    index_master_records,
    master_target_index,
    primary_key_paths,
    validate_descriptions,
)
from lib.state import State, digest, file_hash, stamp
from stages import validate
from lib.text_utils import LINE_BREAKS, repeated_source_end


def build_version() -> str:
    return os.environ.get("BUILD_VERSION") or f"auto-{date.today().isoformat()}"


def _set_dotted_key(record: dict, dotted_path: str, value) -> None:
    parts = dotted_path.split(".")
    cur = record
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def _assign_master_field(record: dict, field_spec: str, cn: str) -> None:
    """Assign scalar `field` or indexed string-list element `field[idx]` on a record."""
    if "[" in field_spec and field_spec.endswith("]"):
        base, idx_str = field_spec[:-1].split("[", 1)
        try:
            idx = int(idx_str)
        except ValueError:
            record[field_spec] = cn
            return
        arr = record.get(base)
        if not isinstance(arr, list):
            arr = []
            record[base] = arr
        while len(arr) <= idx:
            arr.append("")
        arr[idx] = cn
    else:
        record[field_spec] = cn


def apply_master(out_dir: Path, fname: str, items: list[dict], *, master_dir: Path | None = None) -> tuple[int, set[str]]:
    """Apply Master translations to `fname`, inserting new records when absent from base."""
    fp = out_dir / "local-files" / "masterTrans" / fname
    existed = fp.exists()
    if existed:
        data = json.loads(fp.read_text(encoding="utf-8"))
        records = data.setdefault("data", [])
        key_paths = next((it["key_paths"] for it in items if it.get("key_paths")), None) or primary_key_paths(data)
    else:
        inferred_keys = next(
            (it["key_paths"] for it in items if isinstance(it.get("key_paths"), list) and it["key_paths"]),
            ["id"],
        )
        key_paths = list(inferred_keys)
        records = []
        data = {
            "rules": {"primaryKeys": list(key_paths)},
            "data": records,
        }

    described = set()
    positions = index_master_records(records, key_paths)
    records_by_id = {
        rec.get("id"): rec for rec in records if isinstance(rec, dict) and rec.get("id")
    }
    created_rows: dict[tuple, dict] = {}
    applied_uids: set[str] = set()
    count = 0

    for item in items:
        cn = item.get("cn") or item.get("existing_cn") or ""
        if not cn and "description" not in item:
            continue

        record: dict | None = None
        key = item.get("key")
        occurrence = item.get("key_occurrence")
        occurrence = occurrence if isinstance(occurrence, int) else 0

        if isinstance(key, list) and len(key) == len(key_paths):
            pos = master_target_index(positions, tuple(key), occurrence)
            if pos is not None:
                record = records[pos]

        if record is None and item.get("record_id") and not isinstance(key, list):
            record = records_by_id.get(item["record_id"])

        # Append a new overlay row when the source Master added a record not yet in MOD.
        if record is None:
            if isinstance(key, list) and len(key) == len(key_paths) and any(
                v is not None and v != "" for v in key
            ):
                row_id = ("key", tuple(key), occurrence)
                record = created_rows.get(row_id)
                if record is None:
                    record = {}
                    for kp, kv in zip(key_paths, key):
                        if kv is not None:
                            _set_dotted_key(record, kp, kv)
                    if item.get("record_id") and "id" not in record and "id" in key_paths:
                        record["id"] = item["record_id"]
                    records.append(record)
                    created_rows[row_id] = record
                    positions.setdefault(tuple(key), []).append(len(records) - 1)
                    if record.get("id"):
                        records_by_id.setdefault(record["id"], record)
            elif item.get("record_id"):
                rid = item["record_id"]
                row_id = ("id", rid)
                record = created_rows.get(row_id)
                if record is None:
                    record = {"id": rid}
                    records.append(record)
                    created_rows[row_id] = record
                    records_by_id.setdefault(rid, record)
            elif isinstance(key, list) and len(key) == len(key_paths):
                row_id = ("idless", item.get("uid", "").rsplit(":", 1)[0], occurrence)
                record = created_rows.get(row_id)
                if record is None:
                    record = {}
                    records.append(record)
                    created_rows[row_id] = record

        if record is None:
            continue

        field = item["field"]
        if "description" in item:
            if field not in described:
                declared = data.setdefault("rules", {}).setdefault("primaryKeys", list(key_paths))
                for name in item["description_keys"]:
                    dotted = f"{field}.{name}"
                    if dotted not in declared:
                        declared.append(dotted)
                described.add(field)
            record[field] = materialize_description(item, cn)
        else:
            _assign_master_field(record, field, cn)
        if item.get("uid"):
            applied_uids.add(item["uid"])
        count += 1

    if master_dir and (described or any("producedescriptions." in path.lower()
                                       for path in data.get("rules", {}).get("primaryKeys", []))):
        validate_descriptions(master_dir, Path(fname).stem, data, key_paths)

    if count > 0 or existed:
        fp.parent.mkdir(parents=True, exist_ok=True)
        tmp = fp.with_name(fp.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, fp)
    return count, applied_uids


def _keeps_source_line(data: dict, fname: str = "") -> bool:
    """True when the file stores `<source line>\\n<translation>` bilingual values."""
    total = 0
    repeated = 0
    for key, value in data.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        source = key.rstrip("\r\n")
        if not source or source == key:
            continue
        total += 1
        if repeated_source_end(value, source) is not None:
            repeated += 1
    if total > 0:
        return repeated * 2 >= total
    lower = fname.lower()
    return "lyrics" in lower or "srt_live_" in lower


def _lyric_value(key: str, cn: str, keeps_source_line: bool) -> str:
    terminator = "\r\n" if key.endswith("\r\n") else "\n"
    body = key.rstrip("\r\n")
    if keeps_source_line:
        return f"{body}\n{cn}{terminator}"
    return f"{cn}{terminator}"


def apply_generic(out_dir: Path, items: list[dict]) -> int:
    count = 0
    by_file: dict[str, list[dict]] = {}
    for item in items:
        by_file.setdefault(item["file"], []).append(item)

    for fname, file_items in by_file.items():
        fp = out_dir / fname
        existed = fp.exists()
        data = json.loads(fp.read_text(encoding="utf-8")) if existed else {}
        keeps_source_line = _keeps_source_line(data, fname)
        changed = False
        for item in file_items:
            field = item["field"]
            translated = item.get("cn")
            if translated and field.endswith(LINE_BREAKS):
                # Only wrap fresh bare translations; existing_cn verbatim values
                # (when translated == existing_cn) keep their container intact.
                if translated != item.get("existing_cn"):
                    translated = _lyric_value(field, translated, keeps_source_line)
            cn = translated or item.get("existing_cn") or ""
            if not cn:
                continue
            if data.get(field) != cn or field not in data:
                changed = True
            data[field] = cn
            count += 1
        if changed:
            fp.parent.mkdir(parents=True, exist_ok=True)
            tmp = fp.with_name(fp.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, fp)
    return count


def _parse_path(path: str) -> list[str | int]:
    parts: list[str | int] = []
    for segment in path.split("."):
        while segment:
            if "[" not in segment:
                parts.append(segment)
                break
            name, rest = segment.split("[", 1)
            if name:
                parts.append(name)
            idx, segment = rest.split("]", 1)
            parts.append(int(idx))
    return parts


def _set_path(data, path: str, value: str) -> bool:
    cur = data
    parts = _parse_path(path)
    for part in parts[:-1]:
        if isinstance(part, int):
            if not isinstance(cur, list) or part >= len(cur):
                return False
            cur = cur[part]
        else:
            if not isinstance(cur, dict) or part not in cur:
                return False
            cur = cur[part]

    leaf = parts[-1]
    if isinstance(leaf, int):
        if not isinstance(cur, list) or leaf >= len(cur):
            return False
        cur[leaf] = value
    else:
        if not isinstance(cur, dict) or leaf not in cur:
            return False
        cur[leaf] = value
    return True


def apply_localization(out_dir: Path, items: list[dict]) -> int:
    fp = out_dir / "local-files" / "localization.json"
    if not items or not fp.exists():
        return 0
    data = json.loads(fp.read_text(encoding="utf-8"))
    count = 0
    for item in items:
        cn = item.get("cn") or item.get("existing_cn") or ""
        if not cn:
            continue
        field = item["field"]
        if isinstance(data, dict) and field in data:
            data[field] = cn
            count += 1
        elif _set_path(data, field, cn):
            count += 1
    tmp = fp.with_name(fp.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, fp)
    return count


def _build_key(row, base, version):
    return digest(version, row["fingerprint"] if row else "", row["revision"] if row else 0, base)


def _unchanged(path, artifact):
    return path.is_file() and (stamp(path) == artifact["stamp"] or file_hash(path) == artifact["digest"])


def _apply_fallbacks(items, approvals):
    """Render a safe substitute in memory only. SQLite cn remains NULL for the next run."""
    for item in items:
        if item["cn"] is not None:
            continue
        mode = approvals[item["segment_id"]]["mode"]
        if mode == "previous":
            item.update(cn=item["existing_cn"], fresh=True, existing_cn="")
        elif item["category"] == "resource":
            item["existing_cn"] = ""  # No wrapper: leave the original ADV span untouched.
        elif "description" in item:
            # These are the original nodes with trusted translations already aligned.
            item["slots"] = []
        else:
            item.update(cn=item["jp"], existing_cn=item["jp"])


def _materialize(state, cfg, paths, work, key, category, base, backend, approvals):
    dest = work / key
    dest.parent.mkdir(parents=True, exist_ok=True)
    items = state.items(key) if category else []
    if approvals:
        _apply_fallbacks(items, approvals)
    if any(it["origin"] in ("machine", "memory") for it in items):
        state.flag_outliers(items)
    if category == "resource":
        source = paths["server_cache"] / "res_raw" / dest.name
        built, repairs = validate.validated_resource(
            state, cfg, key, source.read_text(encoding="utf-8"), items, backend)
        dest.write_text(built, encoding="utf-8")
        return repairs

    if base:
        shutil.copyfile(paths[base[0]] / key, dest)
    if category == "master":
        _, applied = apply_master(work, dest.name, items, master_dir=paths["server_cache"] / "master")
        if any((i["cn"] or "description" in i) and i["uid"] not in applied for i in items):
            raise RuntimeError(f"Missing Master target in {key}")
    elif category == "generic":
        apply_generic(work, items)
    elif category == "localization":
        apply_localization(work, items)
    elif key.startswith("local-files/resource/adv_") and dest.suffix == ".txt":
        # Overlay-only scripts are inherited verbatim, not fixes for the model.
        validate.validated_resource(state, cfg, key, dest.read_text(encoding="utf-8"), [], backend)
    return 0


def _build(state, cfg, paths, out_dir, work, backend, approvals):
    sources = {r["path"]: r for r in state.db.execute("""
        SELECT * FROM files
    """)}
    bases = state.get("overlays", {})
    artifacts = {r["path"]: r for r in state.db.execute("SELECT * FROM artifacts")}
    rules = validate.rules_version()
    builder = digest(file_hash(Path(__file__)), file_hash(Path(__file__).parents[1] / "lib/parser_resource.py"))
    populated = {row[0] for row in state.db.execute(
        "SELECT path FROM files WHERE category <> 'master' OR EXISTS (SELECT 1 FROM segments WHERE path=files.path)"
    )}
    targets = populated | bases.keys()
    pending = set(state.pending_files()) if approvals else set()
    stats = {"rebuilt": 0, "reused": 0, "removed": 0, "repaired_batches": 0, "checked": 0}
    for key in sorted(targets):
        row = sources.get(key)
        category = row["category"] if row else None
        base = bases.get(key)
        path = out_dir / key
        prior = artifacts.get(key)
        build_key = _build_key(row, base, builder)
        check_key = rules if key.startswith("local-files/resource/adv_") and path.suffix == ".txt" else ""
        if (key not in pending and prior and prior["build_key"] == build_key and prior["validation"] == check_key
                and _unchanged(path, prior)):
            stats["reused"] += 1
            if stamp(path) != prior["stamp"]:
                state.db.execute("UPDATE artifacts SET stamp=? WHERE path=?", (stamp(path), key))
            continue
        repairs = _materialize(state, cfg, paths, work, key, category, base, backend, approvals)
        if repairs:
            row = state.db.execute("SELECT * FROM files WHERE path=?", (key,)).fetchone()
            build_key = _build_key(row, base, builder)
            stats["repaired_batches"] += repairs
        if check_key:
            stats["checked"] += 1
        generated = work / key
        path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(generated, path)
        state.db.execute("INSERT OR REPLACE INTO artifacts VALUES (?,?,?,?,?)",
                         (key, build_key, stamp(path), file_hash(path), check_key))
        stats["rebuilt"] += 1
        if stats["rebuilt"] % 64 == 0:
            state.commit()
    for key in artifacts.keys() - targets:
        (out_dir / key).unlink(missing_ok=True)
        state.db.execute("DELETE FROM artifacts WHERE path=?", (key,))
        stats["removed"] += 1
    state.db.execute("DELETE FROM audits WHERE path NOT IN (SELECT path FROM artifacts)")
    return stats


def run(config: dict | None = None, paths: dict[str, Path] | None = None, *, backend=None) -> Path:
    """Only materialize changed targets. A failed run cannot publish a partial directory."""
    cfg = config if config is not None else load_config()
    paths = paths if paths is not None else resolve_paths(cfg)
    out_dir = paths["output"] / "GakumasTranslationData"
    (out_dir / "local-files/resource").mkdir(parents=True, exist_ok=True)
    with State(get_cache_dir(paths)) as state:
        state.set("ready", False)
        state.commit()
        approvals = state.require_coverage(cfg)
        if not state.get("indexed") and not state.db.execute("SELECT 1 FROM files LIMIT 1").fetchone():
            raise RuntimeError("No extracted input; run stages.extract before build")
        try:
            with TemporaryDirectory(dir=paths["output"]) as scratch:
                stats = _build(state, cfg, paths, out_dir, Path(scratch), backend, approvals)
        finally:
            validate.report(state)
        version = out_dir / "version.txt"
        content = digest(list(map(tuple, state.db.execute("SELECT path,digest FROM artifacts ORDER BY path"))))
        if state.get("content") != content or not state.get("version"):
            state.set("version", build_version())
        expected = state.get("version")
        if not version.exists() or version.read_text(encoding="utf-8") != expected:
            version.write_text(expected, encoding="utf-8")
        state.set("content", content)
        state.set("build", stats)
        state.set("ready", True)
        print(f"Build: {stats}", flush=True)
    return out_dir


def main() -> None:
    run()


if __name__ == "__main__":
    main()
