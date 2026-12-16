"""Per-table Master extraction, composite primary-key indexing, and snapshot diffing."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterator
from itertools import chain
from pathlib import Path

import yaml
from yaml import YAMLError

from lib.master import CACHE_NAME, iter_records, iter_translatable_fields, open_cache
from lib.master_description import description_item, description_keys, is_description
from lib.state import file_hash
from lib.text_utils import (
    VERBATIM_MASTER_FIELDS,
    contains_japanese,
    looks_like_japanese_source,
)

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

_MISSING = object()
_DEFAULT_PRIMARY_KEYS = ("id",)


def _scalar_value(record: dict, path: str):
    """Read a dotted primary-key value; missing or relational paths yield _MISSING."""
    current = record
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    if isinstance(current, (str, int, float, bool)) or current is None:
        return current
    return _MISSING


def infer_source_primary_keys(records: list[dict]) -> list[str]:
    """Infer usable scalar primary-key fields for a newly added Master table."""
    if not records or not isinstance(records[0], dict):
        return list(_DEFAULT_PRIMARY_KEYS)
    sample = records[0]
    if "id" in sample and _scalar_value(sample, "id") is not _MISSING:
        if "order" in sample and _scalar_value(sample, "order") is not _MISSING:
            # Check if `id` alone has duplicates across records.
            ids = [r.get("id") for r in records if isinstance(r, dict)]
            if len(set(ids)) < len(ids):
                return ["id", "order"]
        return ["id"]
    candidates = [
        k
        for k in sample
        if (k == "type" or k.endswith(("Id", "Type", "Level", "Number", "Index", "Order", "Step")))
        and _scalar_value(sample, k) is not _MISSING
    ]
    return candidates[:4] or list(_DEFAULT_PRIMARY_KEYS)


def primary_key_paths(overlay: dict, source_records: list[dict] | None = None) -> list[str]:
    """Key paths the overlay can evaluate as scalars on its own rows."""
    rules = overlay.get("rules") or {}
    declared = rules.get("primaryKeys")
    records = overlay.get("data") or []
    if declared:
        keys = [key for key in declared if isinstance(key, str)]
        probe = records[0] if records else (source_records[0] if source_records else None)
        if probe is not None:
            usable = [path for path in keys if _scalar_value(probe, path) is not _MISSING]
            if usable:
                return usable
        elif keys:
            return keys
    if records:
        if _scalar_value(records[0], "id") is not _MISSING:
            return ["id"]
        inferred = infer_source_primary_keys(records)
        if inferred:
            return inferred
    if source_records:
        return infer_source_primary_keys(source_records)
    return list(_DEFAULT_PRIMARY_KEYS)


def master_record_key(record: dict, key_paths: list[str]) -> tuple:
    values = []
    for path in key_paths:
        value = _scalar_value(record, path)
        values.append(None if value is _MISSING else value)
    return tuple(values)


def index_master_records(records: list[dict], key_paths: list[str]) -> dict[tuple, list[int]]:
    """Map each primary key to the record positions carrying it, in file order."""
    index: dict[tuple, list[int]] = {}
    for position, record in enumerate(records):
        if isinstance(record, dict):
            index.setdefault(master_record_key(record, key_paths), []).append(position)
    return index


def master_target_index(
    positions: dict[tuple, list[int]], key: tuple, occurrence: int
) -> int | None:
    """Resolve the occurrence-th record with this key, or None when absent."""
    matches = positions.get(key)
    if not matches or occurrence >= len(matches):
        return None
    return matches[occurrence]


def master_uid_id(key: tuple, occurrence: int, key_count: int, fallback_index: int) -> str:
    """Stable record identity: primary-key values, plus the occurrence for duplicates."""
    has_any = any(value is not None and value != "" for value in key)
    identity = "|".join(
        "" if value is None else str(value).replace("\\", "\\\\").replace("|", "\\|")
        for value in key
    )
    if not has_any:
        return f"_idx{fallback_index}"
    if key_count > 1:
        identity = f"{identity}#{occurrence}"
    return identity


def _lookup_field_value(record: dict, field_spec: str) -> str:
    """Read scalar `field` or indexed string-list element `field[idx]` from an overlay row."""
    if "[" in field_spec and field_spec.endswith("]"):
        base, idx_str = field_spec[:-1].split("[", 1)
        arr = record.get(base)
        try:
            idx = int(idx_str)
        except ValueError:
            return ""
        if isinstance(arr, list) and 0 <= idx < len(arr) and isinstance(arr[idx], str):
            return arr[idx]
        return ""
    val = record.get(field_spec)
    return val if isinstance(val, str) else ""


def master_tables(
    master_dir: Path, fingerprint: Callable[[Path], str] | None = None
) -> dict[str, str]:
    """Read only the catalog, or use the caller's stat-cached hashes for legacy YAML."""
    if (master_dir / CACHE_NAME).is_file():
        with open_cache(master_dir) as db:
            return dict(db.execute("SELECT name, fingerprint FROM catalog ORDER BY name"))
    hash_file = fingerprint or file_hash
    return {path.stem: hash_file(path) for path in sorted(master_dir.glob("*.yaml"))}


def _source_records(master_dir: Path, name: str) -> Iterator[dict]:
    if (master_dir / CACHE_NAME).is_file():
        with open_cache(master_dir) as db:
            # Old catalogs marked tables with only nested text as empty. Inspect
            # their stored records once on reindex, without redownloading Master.
            if db.execute("SELECT has_text FROM catalog WHERE name=?", (name,)).fetchone() != (1,):
                if db.execute("PRAGMA user_version").fetchone()[0] or not db.execute(
                    """SELECT 1 FROM records WHERE name=? AND data GLOB '*[ぁ-ヺ一-鿿]*' LIMIT 1""", (name,)
                ).fetchone():
                    return
            yield from iter_records(db, name)
        return

    text = (master_dir / f"{name}.yaml").read_text(encoding="utf-8")
    if text.isascii() and "\\u" not in text and "\\U" not in text:
        return
    if not contains_japanese(text) and "\\u" not in text and "\\U" not in text:
        return
    try:
        records = yaml.load(text, Loader=_YAML_LOADER)
    except YAMLError as exc:
        print(f"  Skipping invalid Master YAML {name}: {exc}", flush=True)
        return
    if isinstance(records, list):
        yield from records


def _overlay(directory: Path | None, name: str) -> dict:
    if directory is None:
        return {}
    path = directory / f"{name}.json"
    return json.loads(path.read_bytes()) if path.is_file() else {}


def extract_master_table(
    master_dir: Path,
    name: str,
    mod_master_dir: Path,
    fallback_mod_master_dir: Path | None,
    previous: dict[str, str],
) -> list[dict]:
    source = _source_records(master_dir, name)
    first = next(source, _MISSING)
    if first is _MISSING:
        return []
    primary = _overlay(mod_master_dir, name)
    fallback = _overlay(fallback_mod_master_dir, name)
    overlay = primary or fallback
    records = chain((first,), source)
    # Only id/order inference needs a table-wide duplicate check. With a real
    # overlay the key is determined by its own records or a single source row.
    if not overlay.get("data") and isinstance(first, dict) and "id" in first and "order" in first:
        records = list(records)
        key_paths = primary_key_paths(overlay, records)
    else:
        key_paths = primary_key_paths(overlay, [first])

    # Count every key, including non-text rows, but retain only the source fields
    # needed to resolve duplicate UIDs after the last occurrence is known.
    key_counts: Counter = Counter()
    pending = []
    for rec_idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        key = master_record_key(rec, key_paths)
        occurrence = key_counts[key]
        key_counts[key] += 1
        fields = tuple(iter_translatable_fields(rec))
        descriptions = [(field, value) for field, value in rec.items() if is_description(field, value)]
        if fields or descriptions:
            pending.append((rec_idx, rec.get("id", ""), key, occurrence, fields, descriptions))
    del records

    targets = []
    declared = overlay.get("rules", {}).get("primaryKeys", [])
    for layer, origin in ((primary, "upstream"), (fallback, "nightly")):
        rows = layer.get("data") or []
        if rows:
            targets.append((rows, index_master_records(rows, key_paths), origin))

    results = []
    for rec_idx, rec_id, key, occurrence, fields, descriptions in pending:
        uid_id = master_uid_id(key, occurrence, key_counts[key], rec_idx)
        parent = {
            "category": "master", "file": f"{name}.json", "record_id": rec_id,
            "key_paths": key_paths, "key": list(key), "key_occurrence": occurrence,
        }
        matches = []
        for rows, positions, origin in targets:
            position = master_target_index(positions, key, occurrence)
            if position is not None:
                matches.append((rows[position], origin))
        for field_spec, val in fields:
            verbatim = field_spec in VERBATIM_MASTER_FIELDS
            existing_cn = ""
            selected = ""
            for match, origin in matches:
                candidate = _lookup_field_value(match, field_spec)
                # Empty and Japanese-copy stubs do not mask a usable fallback.
                if not candidate or (
                    not verbatim and candidate.strip() == val.strip() and looks_like_japanese_source(val)
                ):
                    continue
                existing_cn = candidate
                selected = origin
                break

            uid = f"master:{name}:{uid_id}:{field_spec}"
            previous_jp = previous.get(uid)
            changed = previous_jp is not None and previous_jp != val
            if verbatim:
                if not existing_cn or (changed and existing_cn == previous_jp):
                    existing_cn = val
                status = "existing"
            elif not existing_cn:
                status = "new"
            else:
                status = "changed" if changed else "existing"
            results.append({
                "uid": uid,
                **parent,
                "field": field_spec,
                "jp": val,
                "existing_cn": existing_cn,
                "origin": selected,
                "status": status,
            })
        for field, nodes in descriptions:
            patch = description_item(field, nodes, matches, declared)
            if patch is not None:
                results.append({**parent, "uid": f"master:{name}:{uid_id}:{field}", **patch})
    return results


def validate_descriptions(master_dir: Path, name: str, overlay: dict, key_paths: list[str]) -> int:
    """Compare final node coverage against the source, not just extracted translation counts."""
    declared = overlay.get("rules", {}).get("primaryKeys", [])
    rows = overlay["data"]
    positions = index_master_records(rows, key_paths)
    seen = Counter()
    total = 0
    for record in _source_records(master_dir, name):
        if not isinstance(record, dict):
            continue
        key = master_record_key(record, key_paths)
        occurrence = seen[key]
        seen[key] += 1
        for field, nodes in record.items():
            if not is_description(field, nodes):
                continue
            pos = master_target_index(positions, key, occurrence)
            actual = rows[pos].get(field, []) if pos is not None else []
            keys = description_keys(field, nodes, declared)
            if len(actual) != len(nodes) or any(
                not isinstance(dst.get("text"), str) or
                any(src.get(k) != dst.get(k) for k in keys)
                for src, dst in zip(nodes, actual)
            ):
                raise RuntimeError(f"Missing or misaligned description: {name} {key} #{occurrence} {field}")
            total += 1
    return total


def extract_master_text(
    yaml_dir: Path,
    mod_master_dir: Path,
    source_snapshot_path: Path | None = None,
    fallback_mod_master_dir: Path | None = None,
) -> list[dict]:
    """Standalone extraction for either a published cache or legacy YAML inputs."""
    previous = {}
    if source_snapshot_path and source_snapshot_path.is_file():
        previous = json.loads(source_snapshot_path.read_bytes())
    if (yaml_dir / CACHE_NAME).is_file():
        names = master_tables(yaml_dir)
    else:
        names = (path.stem for path in sorted(yaml_dir.glob("*.yaml")))
    results = []
    for name in names:
        results.extend(extract_master_table(yaml_dir, name, mod_master_dir, fallback_mod_master_dir, previous))
    return results
