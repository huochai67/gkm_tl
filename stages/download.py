"""Stage 1: Probe upstream source fingerprints and synchronize changed assets."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.config import PROJECT_ROOT, get_cache_dir, load_config, resolve_paths
from lib.master_api import MasterApiClient
from lib.http import (
    create_session,
    download_bytes,
    extract_zip_atomically,
    github_headers,
    request_with_retry,
)
from lib.octo import OctoClient, is_adv_txt, merge_octo_database
from lib.master import master_is_current, sync_master, validate_master_manifest


def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _parse_optional_int_env(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid value for {name}: {raw!r}") from exc


def _load_previous_manifest(cache_dir: Path) -> dict[str, object]:
    """Load the last completed multi-source manifest, merged with CI env overrides."""
    manifest = dict(_read_json(cache_dir / "source_manifest.json"))
    env_octo = _parse_optional_int_env("PREVIOUS_OCTO_REVISION")
    if env_octo is not None:
        manifest["octo_revision"] = env_octo
    env_mod = (os.environ.get("PREVIOUS_MOD_VERSION") or "").strip()
    if env_mod:
        manifest["mod_version"] = env_mod
    env_master = (os.environ.get("PREVIOUS_MASTER_VERSION") or "").strip()
    if env_master:
        manifest["master_version"] = env_master
    return manifest


def _has_pending_checkpoint(cache_dir: Path) -> bool:
    for name in ("translate_checkpoint.jsonl", "translate_checkpoint.json"):
        fp = cache_dir / name
        if fp.exists() and fp.stat().st_size > 0:
            return True
    return False


def _probe_mod_release(session, owner: str, repo: str, mod_dir: Path) -> tuple[str, str | None]:
    """Return (latest_tag, asset_zip_url). Falls back to cached version on API failure."""
    api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    version_file = mod_dir / "version.txt"
    cached_tag = version_file.read_text(encoding="utf-8").strip() if version_file.exists() else ""
    try:
        resp = request_with_retry(
            session,
            "GET",
            api_url,
            headers=github_headers(),
            timeout=30.0,
            max_retries=2,
        )
        try:
            resp.raise_for_status()
            release = resp.json()
        finally:
            resp.close()
        tag = str(release["tag_name"]).strip()
        assets = release.get("assets") or []
        zip_url = assets[0]["browser_download_url"] if assets else None
        return tag, zip_url
    except Exception as exc:
        if cached_tag and (mod_dir / "local-files").exists():
            print(f"  [WARN] GitHub release check failed ({exc}); using cached mod {cached_tag}", flush=True)
            return cached_tag, None
        raise


def _sync_nightly(session, nightly_url: str, nightly_dir: Path) -> None:
    etag_file = nightly_dir / ".etag"
    headers = {"User-Agent": "gkm-tl/0.2"}
    if etag_file.exists() and (nightly_dir / "local-files").exists():
        etag = etag_file.read_text(encoding="utf-8").strip()
        if etag:
            headers["If-None-Match"] = etag

    resp = request_with_retry(
        session, "GET", nightly_url, headers=headers, timeout=120.0, max_retries=2
    )
    try:
        if resp.status_code == 304:
            print("  Nightly package unchanged (HTTP 304)", flush=True)
            return
        resp.raise_for_status()
        content = resp.content
        new_etag = (resp.headers.get("ETag") or "").strip()
    finally:
        resp.close()

    if not content:
        raise RuntimeError("Empty nightly archive response")
    extract_zip_atomically(content, nightly_dir)
    if new_etag:
        (nightly_dir / ".etag").write_text(new_etag, encoding="utf-8")
    print(f"  Extracted nightly package to {nightly_dir}", flush=True)


def _manifests_match(previous: dict[str, object], current: dict[str, object]) -> bool:
    """True when all tracked upstream sources match the last completed build."""
    return all(
        key in previous and previous[key] == current[key]
        for key in ("octo_revision", "mod_version", "master_version")
    )


def save_completed_manifest(cache_dir: Path) -> None:
    """Promote staged source manifest once pipeline work completes cleanly."""
    staged = cache_dir / "staged_source_manifest.json"
    if staged.exists():
        data = _read_json(staged)
        if data:
            _write_json_atomic(cache_dir / "source_manifest.json", data)


def _probe_master(config: dict) -> dict:
    client = MasterApiClient(config.get("master", {}))
    try:
        return client.fetch_master()
    finally:
        client.close()


def run(config: dict | None = None, paths: dict[str, Path] | None = None) -> bool:
    """Execute Stage 1. Returns False when all sources are unchanged (skip downstream)."""
    cfg = config if config is not None else load_config()
    resolved = paths if paths is not None else resolve_paths(cfg)
    cache_dir = get_cache_dir(resolved)
    server_dir = resolved["server_cache"]
    mod_dir = resolved["mod_cache"]
    nightly_dir = resolved["nightly_mod_cache"]
    master_dir = server_dir / "master"

    server_dir.mkdir(parents=True, exist_ok=True)
    mod_dir.mkdir(parents=True, exist_ok=True)

    previous_manifest = _load_previous_manifest(cache_dir)
    github_cfg = cfg.get("github", {})
    owner = github_cfg.get("owner", "chinosk6")
    repo = github_cfg.get("repo", "GakumasTranslationData")
    use_nightly = github_cfg.get("use_nightly", True)
    nightly_url = github_cfg.get(
        "nightly_url",
        "https://github.com/huochai67/gkm_tl/releases/download/nightly/GakumasTranslationData.zip",
    )

    print("[1/4] Checking Octo manifest...", flush=True)
    client = OctoClient(cfg.get("octo", {}))
    try:
        refreshed = False
        db = None
        local_db = client.load_local_db()
        if (
            local_db is not None
            and local_db.revision > 0
            and bool(local_db.urlFormat)
            and len(local_db.resourceList) > 0
        ):
            try:
                diff_db = client.fetch_database(int(local_db.revision))
                merged_db = merge_octo_database(local_db, diff_db)
                if not merged_db.urlFormat or len(merged_db.resourceList) == 0:
                    raise ValueError("Incremental Octo merge produced incomplete database")
                db = merged_db
                if (
                    db.revision != local_db.revision
                    or not getattr(client, "has_binary_local_db", lambda: True)()
                ):
                    client.save_local_db(db)
                refreshed = True
                if db.revision == local_db.revision:
                    print(f"  Octo manifest unchanged (revision {db.revision})", flush=True)
                else:
                    print(
                        f"  Incrementally updated from API (revision {local_db.revision} -> {db.revision})",
                        flush=True,
                    )
            except Exception as inc_error:
                print(
                    f"  Incremental refresh from revision {local_db.revision} failed ({inc_error}); retrying full manifest...",
                    flush=True,
                )

        if not refreshed:
            try:
                # Call with 0 args so existing FakeClient mocks in tests stay compatible.
                db = client.fetch_database()
                client.save_local_db(db)
                refreshed = True
                print(f"  Refreshed from API (revision {db.revision})", flush=True)
            except Exception as error:
                print(f"  API refresh failed: {error}", flush=True)
                db = local_db

        if not db:
            cache_candidates: list[Path] = []
            client_data_path = getattr(client, "data_path", None)
            if isinstance(client_data_path, Path):
                cache_candidates.append(client_data_path / "octocacheevai")
            cache_candidates.append(PROJECT_ROOT / "octocacheevai")
            seen_candidates: set[Path] = set()
            for fallback_cache in cache_candidates:
                if fallback_cache in seen_candidates:
                    continue
                seen_candidates.add(fallback_cache)
                db = client.load_octo_cache(fallback_cache)
                if db:
                    print(f"  Falling back to local octocacheevai (revision {db.revision})", flush=True)
                    break
            if not db:
                raise RuntimeError("Octo API refresh failed and no local database cache is available")
        elif not refreshed:
            print(f"  Falling back to local database cache (revision {db.revision})", flush=True)

        octo_index = {
            "revision": db.revision,
            "urlFormat": db.urlFormat,
            "resources": [
                {"name": r.name, "objectName": r.objectName}
                for r in db.resourceList
                if is_adv_txt(r.name)
            ],
        }
        _write_json_atomic(server_dir / "octo_index.json", octo_index)

        session = create_session()
        try:
            print("[2/4] Probing upstream translation release & Master database...", flush=True)
            mod_tag, mod_zip_url = _probe_mod_release(session, owner, repo, mod_dir)
            master_manifest = _probe_master(cfg)
            master_version = master_manifest["version"]
            print(f"  Upstream mod: {mod_tag} | Master: {master_version}", flush=True)

            current_manifest = {
                "octo_revision": int(db.revision),
                "mod_version": mod_tag,
                "master_version": master_version,
            }
            marker = cache_dir / "nothing_to_translate"
            # Stateless CI runners do not cache server/master across runs, so an explicit
            # PREVIOUS_MASTER_VERSION baseline from the last release can skip Stage 1 directly.
            has_ci_master_baseline = bool((os.environ.get("PREVIOUS_MASTER_VERSION") or "").strip())
            if (
                not _has_pending_checkpoint(cache_dir)
                and _manifests_match(previous_manifest, current_manifest)
                and (
                    (has_ci_master_baseline and bool(validate_master_manifest(master_manifest)))
                    or master_is_current(master_manifest, master_dir)
                )
            ):
                marker.write_text("", encoding="utf-8")
                print(
                    f"  All upstream sources unchanged (octo={db.revision}, mod={mod_tag}, master={master_version}); skipping pipeline.",
                    flush=True,
                )
                return False

            if marker.exists():
                marker.unlink()

            print("[3/4] Synchronizing Octo ADV scripts...", flush=True)
            count = client.download_adv_txts(db, server_dir / "res_raw")
            print(f"  {count} ADV scripts ready", flush=True)

            print("[4/4] Synchronizing translation packages & master YAML...", flush=True)
            mod_version_file = mod_dir / "version.txt"
            if (
                mod_version_file.exists()
                and mod_version_file.read_text(encoding="utf-8").strip() == mod_tag
                and (mod_dir / "local-files").exists()
            ):
                print(f"  Upstream mod already at {mod_tag}", flush=True)
            else:
                if not mod_zip_url:
                    raise RuntimeError(f"Release {mod_tag} has no downloadable ZIP asset")
                print(f"  Downloading upstream mod {mod_tag}...", flush=True)
                extract_zip_atomically(download_bytes(mod_zip_url, session=session, timeout=120.0), mod_dir)
                mod_version_file.write_text(mod_tag, encoding="utf-8")
                print(f"  Extracted to {mod_dir}", flush=True)

            if use_nightly:
                try:
                    print("  Checking nightly fallback package...", flush=True)
                    _sync_nightly(session, nightly_url, nightly_dir)
                except Exception as error:
                    if not (nightly_dir / "local-files").exists():
                        raise
                    print(f"  [WARN] Nightly refresh failed; using cached package: {error}", flush=True)
            else:
                print("  Skipping nightly fallback package (use_nightly=false)", flush=True)

            if sync_master(session, master_manifest, master_dir):
                print(f"  Exported Master {master_version} to {master_dir}", flush=True)
            else:
                print(f"  Master already at {master_version}", flush=True)

            _write_json_atomic(cache_dir / "staged_source_manifest.json", current_manifest)
            return True
        finally:
            session.close()
    finally:
        client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--master-only",
        action="store_true",
        help="Only synchronize Master YAML to <server_cache>/master",
    )
    args = parser.parse_args()
    if not args.master_only:
        run()
        return
    cfg = load_config()
    paths = resolve_paths(cfg)
    manifest = _probe_master(cfg)
    master_dir = paths["server_cache"] / "master"
    session = create_session()
    try:
        changed = sync_master(session, manifest, master_dir)
    finally:
        session.close()
    status = "Exported" if changed else "Already cached"
    print(f"{status} Master {manifest['version']}: {master_dir}", flush=True)


if __name__ == "__main__":
    main()
