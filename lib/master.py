"""Download encrypted Campus Master packs and publish their protobuf rows as YAML.

Wire/database and YAML conventions follow vertesan/campus master/master.go and
master/protoyaml.go. Bundled schema provenance and license: lib/proto/master/.
"""

from __future__ import annotations

import inspect
import re
import shutil
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from google.protobuf.json_format import MessageToDict
from sqlcipher3 import dbapi2 as sqlcipher

from lib.http import request_with_retry
from lib.proto.master import master_message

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


def _is_current(version: str, packs: list[dict], destination: Path) -> bool:
    if destination.is_symlink():
        return False
    try:
        if (destination / ".master_version").read_text(encoding="utf-8") != version:
            return False
    except (OSError, UnicodeError):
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


def _export_pack(pack: dict, database: Path, output: Path) -> None:
    name = pack["type"]
    message_class = master_message(name)
    # mode=ro prevents SQLCipher from silently creating a missing downloaded DB.
    with closing(sqlcipher.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        # PRAGMA cannot bind parameters; the raw key is strictly hex-validated.
        db.execute(f'''PRAGMA key = "x'{pack['crypto_key']}'"''')
        rows = db.execute(f'SELECT data FROM "{name}"')
        with output.open("w", encoding="utf-8", newline="\n") as stream:
            empty = True
            for (blob,) in rows:
                message = message_class.FromString(blob)
                data = MessageToDict(
                    message,
                    preserving_proto_field_name=True,
                    use_integers_for_enums=False,
                    **{_DEFAULT_FIELDS_OPTION: True},
                )
                _null_message_fields(message, data)
                # Stream one list entry at a time instead of retaining a whole table.
                yaml.dump(
                    [data], stream, Dumper=_YAML_DUMPER,
                    allow_unicode=True, sort_keys=False, width=4096,
                )
                empty = False
            if empty:
                stream.write("[]\n")


def sync_master(session, manifest: dict, destination: Path) -> bool:
    """Publish every pack together; leave the previous version intact on failure.

    Return False only when the version and all requested YAML files are cached.
    Downloaded databases and staging files are siblings of the destination so
    publication can use same-filesystem renames. Obsolete tables disappear with
    the old directory, never through incremental edits to a published version.
    """
    version, packs = validate_master_manifest(manifest)
    destination = Path(destination).absolute()
    if destination.is_symlink() or (destination.exists() and not destination.is_dir()):
        raise ValueError("Master destination must be a directory, not a symlink or file")
    if _is_current(version, packs, destination):
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{destination.name}-", dir=destination.parent))
    replacement = work / "yaml"
    backup = work / "previous"
    try:
        replacement.mkdir()
        for pack in packs:
            database = work / f"{pack['type']}.db"
            with closing(request_with_retry(
                session, "GET", pack["download_url"],
                headers=_DOWNLOAD_HEADERS, timeout=120.0,
            )) as response:
                response.raise_for_status()
                if not response.content:
                    raise ValueError(f"Empty Master pack: {pack['type']}")
                database.write_bytes(response.content)
            _export_pack(pack, database, replacement / f"{pack['type']}.yaml")
            database.unlink()
        (replacement / ".master_version").write_text(version, encoding="utf-8")
        if destination.exists():
            destination.replace(backup)
        try:
            replacement.replace(destination)
        except BaseException:
            if backup.exists():
                backup.replace(destination)
            raise
        if backup.exists():
            shutil.rmtree(backup)
        return True
    finally:
        # If even rollback fails, retain the previous directory for recovery.
        if not backup.exists():
            shutil.rmtree(work)
