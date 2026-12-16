"""Decode encrypted Campus Master packs into an atomically published SQLite cache.

Wire/database and YAML conventions follow vertesan/campus master/master.go and
master/protoyaml.go. Bundled schema provenance and license: lib/proto/master/.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from google.protobuf.json_format import MessageToDict
from sqlcipher3 import dbapi2 as sqlcipher

from lib.http import request_with_retry
from lib.master_description import is_description
from lib.proto.master import master_message
from lib.text_utils import contains_japanese

CACHE_NAME = "master.sqlite3"
_VERSION_FILE = ".master_version"
_SCHEMA = """
PRAGMA user_version=1;
CREATE TABLE metadata (version TEXT NOT NULL);
CREATE TABLE catalog (name TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, has_text INTEGER NOT NULL);
CREATE TABLE records (
    name TEXT NOT NULL, position INTEGER NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(name, position)
) WITHOUT ROWID;
"""

_TABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z", re.ASCII)
_RAW_KEY = re.compile(r"(?:[0-9a-fA-F]{64}|[0-9a-fA-F]{96})\Z", re.ASCII)
_YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)
# protobuf 4.x uses the old name; 5.x+ changed it without a compatibility alias.
_DEFAULT_FIELDS_OPTION = (
    "always_print_fields_with_no_presence"
    if "always_print_fields_with_no_presence" in inspect.signature(MessageToDict).parameters
    else "including_default_value_fields"
)
_DOWNLOAD_HEADERS = {
    "User-Agent": "UnityPlayer/6000.0.77f1 (UnityWebRequest/1.0, libcurl/8.10.1-DEV)",
    "Accept": "*/*",
    "X-Unity-Version": "6000.0.77f1",
}


def validate_master_manifest(manifest: dict) -> tuple[str, list[dict]]:
    """Validate Master manifest structure, pack names, keys, URLs, and bundled schemas."""
    version = manifest.get("version")
    packs = manifest.get("packs")
    if not isinstance(version, str) or not version or version.strip() != version:
        raise ValueError("Master manifest must contain a nonempty version string")
    if not isinstance(packs, list) or not packs:
        raise ValueError("Master manifest must contain at least one pack")
    seen = set()
    for pack in packs:
        if not isinstance(pack, dict):
            raise ValueError("Invalid Master pack")
        name = pack.get("type")
        if not isinstance(name, str) or not _TABLE_NAME.fullmatch(name):
            raise ValueError("Invalid Master pack table name")
        if name in seen:
            raise ValueError(f"Duplicate Master pack: {name}")
        seen.add(name)
        key = pack.get("crypto_key")
        if not isinstance(key, str) or not _RAW_KEY.fullmatch(key):
            # Never echo a key or a manifest in diagnostics.
            raise ValueError(f"Invalid Master crypto key for {name}")
        url = pack.get("download_url")
        if not isinstance(url, str):
            raise ValueError(f"Invalid Master download URL for {name}")
        parsed = urlsplit(url)
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            raise ValueError(f"Invalid Master download URL for {name}")
        master_message(name)  # Unknown tables must fail even when a cache exists.
    return version, packs


def open_cache(directory: Path):
    uri = (directory / CACHE_NAME).absolute().as_uri() + "?mode=ro"
    return closing(sqlite3.connect(uri, uri=True))


def iter_records(db: sqlite3.Connection, name: str) -> Iterator[dict]:
    rows = db.execute("SELECT data FROM records WHERE name=? ORDER BY position", (name,))
    for (data,) in rows:
        yield json.loads(data)


def _is_current(version: str, packs: list[dict], destination: Path) -> bool:
    cache = destination / CACHE_NAME
    if destination.is_symlink() or cache.is_symlink():
        return False
    try:
        if cache.exists():
            with open_cache(destination) as db:
                if db.execute("SELECT version FROM metadata").fetchone() != (version,):
                    return False
                return {name for (name,) in db.execute("SELECT name FROM catalog")} == {
                    pack["type"] for pack in packs
                }
        if (destination / _VERSION_FILE).read_text(encoding="utf-8") != version:
            return False
    except (OSError, UnicodeError, sqlite3.DatabaseError):
        return False
    return all(
        (destination / f"{pack['type']}.yaml").is_file()
        and not (destination / f"{pack['type']}.yaml").is_symlink()
        for pack in packs
    )


def master_is_current(manifest: dict, destination: Path) -> bool:
    """Check the published version and presence of every requested table."""
    version, packs = validate_master_manifest(manifest)
    return _is_current(version, packs, Path(destination))


def _null_message_fields(message, data: dict) -> None:
    """Match Go protojson EmitUnpopulated for absent singular message fields."""
    for field in message.DESCRIPTOR.fields:
        if field.message_type is None:
            continue
        name = field.name
        repeated = getattr(field, "is_repeated", None)
        if repeated is None:  # Older protobuf runtimes expose only label.
            repeated = field.label == field.LABEL_REPEATED
        if repeated:
            if field.message_type.GetOptions().map_entry:
                value_field = field.message_type.fields_by_name["value"]
                if value_field.message_type is not None:
                    for key, value in getattr(message, name).items():
                        json_key = str(key).lower() if isinstance(key, bool) else str(key)
                        _null_message_fields(value, data[name][json_key])
            else:
                for value, item in zip(getattr(message, name), data.get(name, [])):
                    _null_message_fields(value, item)
        elif message.HasField(name):
            _null_message_fields(getattr(message, name), data[name])
        elif field.containing_oneof is None:
            data[name] = None


def iter_translatable_fields(record: dict) -> Iterator[tuple[str, str]]:
    """Scalar strings and string lists. Description groups need the parent row and overlay."""
    for field, value in record.items():
        if isinstance(value, str):
            if contains_japanese(value):
                yield field, value
        elif isinstance(value, list) and value and all(isinstance(x, str) for x in value):
            for idx, elem in enumerate(value):
                if contains_japanese(elem):
                    yield f"{field}[{idx}]", elem


def _decode_pack(pack: dict, database: Path) -> Iterator[dict]:
    name = pack["type"]
    message_class = master_message(name)
    # mode=ro prevents SQLCipher from silently creating a missing downloaded DB.
    with closing(sqlcipher.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        # PRAGMA cannot bind parameters; the raw key is strictly hex-validated.
        db.execute(f'''PRAGMA key = "x'{pack['crypto_key']}'"''')
        for (blob,) in db.execute(f'SELECT data FROM "{name}"'):
            message = message_class.FromString(blob)
            data = MessageToDict(
                message,
                preserving_proto_field_name=True,
                use_integers_for_enums=False,
                **{_DEFAULT_FIELDS_OPTION: True},
            )
            _null_message_fields(message, data)
            yield data


def _store_pack(db: sqlite3.Connection, pack: dict, database: Path) -> None:
    name = pack["type"]
    digest = hashlib.sha256()
    has_text = False
    for position, record in enumerate(_decode_pack(pack, database)):
        # Preserve schema field order for inferred primary keys and row order for
        # duplicate-key occurrences. Version, URLs and encryption keys are not row data.
        data = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()
        digest.update(data)
        has_text = (has_text or any(iter_translatable_fields(record))
                    or any(is_description(k, v) for k, v in record.items()))
        db.execute("INSERT INTO records VALUES (?,?,CAST(? AS TEXT))", (name, position, data))
    db.execute("INSERT INTO catalog VALUES (?,?,?)", (name, digest.hexdigest(), has_text))


def sync_master(session, manifest: dict, destination: Path) -> bool:
    """Publish every pack together; leave the previous version intact on failure.

    A matching legacy YAML directory is also a cache hit. SQLite takes precedence
    once published; a single rename switches both version and all table contents.
    """
    version, packs = validate_master_manifest(manifest)
    destination = Path(destination).absolute()
    if destination.is_symlink() or (destination.exists() and not destination.is_dir()):
        raise ValueError("Master destination must be a directory, not a symlink or file")
    if _is_current(version, packs, destination):
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{destination.name}-", dir=destination.parent) as tmp:
        cache = Path(tmp) / CACHE_NAME
        database = Path(tmp) / "pack.db"
        with closing(sqlite3.connect(cache)) as db:
            db.executescript(_SCHEMA)
            db.execute("INSERT INTO metadata VALUES (?)", (version,))
            for pack in packs:
                with closing(request_with_retry(
                    session, "GET", pack["download_url"],
                    headers=_DOWNLOAD_HEADERS, timeout=120.0,
                )) as response:
                    response.raise_for_status()
                    if not response.content:
                        raise ValueError(f"Empty Master pack: {pack['type']}")
                    database.write_bytes(response.content)
                del response
                _store_pack(db, pack, database)
                database.unlink()
            db.commit()
        destination.mkdir(exist_ok=True)
        cache.replace(destination / CACHE_NAME)
    return True


def _write_yaml(master_dir: Path, output: Path) -> int:
    if not (master_dir / CACHE_NAME).exists():
        tables = list(master_dir.glob("*.yaml"))
        if not tables:
            raise FileNotFoundError(f"No Master cache in {master_dir}")
        for path in tables:
            shutil.copyfile(path, output / path.name)
        marker = master_dir / _VERSION_FILE
        if marker.is_file():
            shutil.copyfile(marker, output / _VERSION_FILE)
        return len(tables)

    with open_cache(master_dir) as db:
        (version,) = db.execute("SELECT version FROM metadata").fetchone()
        tables = db.execute("SELECT name FROM catalog ORDER BY name").fetchall()
        for (name,) in tables:
            if not _TABLE_NAME.fullmatch(name):
                raise ValueError("Invalid cached Master table name")
            with (output / f"{name}.yaml").open("w", encoding="utf-8", newline="\n") as stream:
                for data in iter_records(db, name):
                    yaml.dump(
                        [data], stream, Dumper=_YAML_DUMPER,
                        allow_unicode=True, sort_keys=False, width=4096,
                    )
                if not stream.tell():
                    stream.write("[]\n")
        (output / _VERSION_FILE).write_text(version, encoding="utf-8")
        return len(tables)


def export_yaml(master_dir: Path, destination: Path) -> int:
    """Export all rows (including non-text tables) into a dedicated YAML directory."""
    source = master_dir.resolve()
    target = destination.resolve()
    if destination.is_symlink() or source.is_relative_to(target) or target.is_relative_to(source):
        raise ValueError("Master export must be separate from the source directory")
    if target.exists() and any(
        not p.is_file() or (p.name != _VERSION_FILE and p.suffix != ".yaml") for p in target.iterdir()
    ):
        raise ValueError("Master export destination contains unrelated files")
    target.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{target.name}-", dir=target.parent))
    replacement = work / "yaml"
    backup = work / "previous"
    try:
        replacement.mkdir()
        count = _write_yaml(source, replacement)
        if target.exists():
            if not (target / _VERSION_FILE).is_file() and any(
                not (replacement / p.name).exists() for p in target.iterdir()
            ):
                raise ValueError("Master export destination contains unrelated YAML files")
            target.replace(backup)
        try:
            replacement.replace(target)
        except BaseException:
            if backup.exists():
                backup.replace(target)
            raise
        if backup.exists():
            shutil.rmtree(backup)
        return count
    finally:
        # If even rollback fails, retain the previous directory for recovery.
        if not backup.exists():
            shutil.rmtree(work)
