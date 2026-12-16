"""Octo asset server client, manifest decryption, and content-addressed downloader."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from google.protobuf.json_format import ParseDict, ParseError
from google.protobuf.message import DecodeError
from requests.adapters import HTTPAdapter

from lib.config import PROJECT_ROOT
from lib.http import create_session, request_with_retry
from lib.proto import octodb_pb2 as octop

UNITY_VERSION = "6000.0.77f1"
UNITY_UA = f"UnityPlayer/{UNITY_VERSION} (UnityWebRequest/1.0, libcurl/8.10.1-DEV)"


class DownloadError(RuntimeError):
    """Raised when one or more Octo assets fail to download after retries."""

    def __init__(self, failed: dict[str, str], total: int):
        sample = ", ".join(f"{k} ({v})" for k, v in list(failed.items())[:5])
        if len(failed) > 5:
            sample += f", ... +{len(failed) - 5} more"
        super().__init__(f"Failed to download {len(failed)}/{total} ADV files: {sample}")
        self.failed = failed
        self.total = total


def _resource_fingerprint(resource) -> str:
    """Stable content identity for an Octo resource entry."""
    obj = getattr(resource, "objectName", "") or ""
    md5 = getattr(resource, "md5", "") or ""
    return f"{obj}:{md5}" if md5 else obj


def is_adv_txt(name: str) -> bool:
    """Return True if resource name targets an ADV script (including traversal paths)."""
    if not name or not name.endswith(".txt"):
        return False
    if name.startswith("adv_"):
        return True
    if "/" in name or "\\" in name:
        basename = Path(name.replace("\\", "/")).name
        return basename.startswith("adv_")
    return False


def _validate_adv_filename(name: str) -> str:
    """Reject path separators or parent traversal in Octo ADV resource names."""
    if (
        not name
        or "/" in name
        or "\\" in name
        or Path(name).name != name
        or name in {".", ".."}
    ):
        raise ValueError(f"Unsafe Octo ADV resource name: {name!r}")
    return name


def _decrypt_aes_cbc_pkcs7(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    """Decrypt AES-CBC payload and strictly verify block alignment and PKCS#7 padding."""
    if len(key) not in (16, 24, 32):
        raise ValueError(f"Invalid AES key length: {len(key)}")
    if len(iv) != 16:
        raise ValueError(f"Invalid AES IV length: {len(iv)}")
    if len(ciphertext) < 16 or len(ciphertext) % 16 != 0:
        raise ValueError(f"Invalid AES-CBC ciphertext length: {len(ciphertext)}")
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    pt = cipher.update(ciphertext) + cipher.finalize()
    pad_len = pt[-1]
    if not 1 <= pad_len <= 16 or pt[-pad_len:] != bytes([pad_len]) * pad_len:
        raise ValueError("Invalid PKCS#7 padding")
    return pt[:-pad_len]


def trim_octo_database(db: octop.Database) -> octop.Database:
    """Return a compact Database keeping metadata and validated adv_*.txt entries only."""
    trimmed = octop.Database(revision=db.revision, urlFormat=db.urlFormat)
    if db.tagname:
        trimmed.tagname.extend(db.tagname)
    for r in db.resourceList:
        if not is_adv_txt(r.name):
            continue
        _validate_adv_filename(r.name)
        trimmed.resourceList.add().CopyFrom(r)
    return trimmed


def merge_octo_database(base_db: octop.Database, diff_db: octop.Database) -> octop.Database:
    """Merge an incremental /list/{rev} response onto base_db using Data.State."""
    if diff_db.revision < base_db.revision:
        raise ValueError(
            f"Incremental Octo revision {diff_db.revision} < base {base_db.revision}"
        )

    by_name: dict[str, octop.Data] = {}
    id_to_name: dict[int, str] = {}
    for r in base_db.resourceList:
        if not is_adv_txt(r.name):
            continue
        _validate_adv_filename(r.name)
        copied = octop.Data()
        copied.CopyFrom(r)
        by_name[r.name] = copied
        if r.id:
            id_to_name[r.id] = r.name

    for r in diff_db.resourceList:
        if r.state == octop.Data.DELETE:
            target_name = r.name or id_to_name.get(r.id, "")
            removed = by_name.pop(target_name, None) if target_name else None
            if removed is not None and removed.id:
                id_to_name.pop(removed.id, None)
            if r.id:
                id_to_name.pop(r.id, None)
            continue

        if not is_adv_txt(r.name):
            if r.id and r.id in id_to_name:
                old_name = id_to_name.pop(r.id)
                by_name.pop(old_name, None)
            continue

        _validate_adv_filename(r.name)
        if r.state == octop.Data.LATEST and not r.objectName and r.name in by_name:
            continue

        if r.id and r.id in id_to_name and id_to_name[r.id] != r.name:
            old_name = id_to_name.pop(r.id)
            by_name.pop(old_name, None)

        copied = octop.Data()
        copied.CopyFrom(r)
        by_name[r.name] = copied
        if r.id:
            id_to_name[r.id] = r.name

    merged = octop.Database(
        revision=diff_db.revision,
        urlFormat=diff_db.urlFormat or base_db.urlFormat,
    )
    tags = diff_db.tagname if diff_db.tagname else base_db.tagname
    if tags:
        merged.tagname.extend(tags)
    for name in sorted(by_name):
        merged.resourceList.add().CopyFrom(by_name[name])
    return merged


class OctoClient:
    """Client for Octo manifest sync, encrypted local cache fallback, and asset downloads."""

    def __init__(self, octo_cfg: dict):
        self.app_id = octo_cfg.get("app_id", 400)
        self.client_secret = octo_cfg.get("client_secret", "")
        self.version = octo_cfg.get("version", "")
        self.base_url = octo_cfg.get("url", "")
        self.api_key_seed = octo_cfg.get("api_key_seed", "")
        cache_key_hex = octo_cfg.get("cache_key", "")
        cache_iv_hex = octo_cfg.get("cache_iv", "")
        try:
            self.cache_key = bytes.fromhex(cache_key_hex) if cache_key_hex else b""
        except ValueError:
            self.cache_key = b""
        try:
            self.cache_iv = bytes.fromhex(cache_iv_hex) if cache_iv_hex else b""
        except ValueError:
            self.cache_iv = b""
        raw_data_path = Path(octo_cfg.get("data_path", "cache/octo"))
        self.data_path = (
            raw_data_path if raw_data_path.is_absolute() else PROJECT_ROOT / raw_data_path
        )
        self.data_path.mkdir(parents=True, exist_ok=True)
        self._local_db_pb_path = self.data_path / "OctoManifest.pb"
        self._local_db_json_path = self.data_path / "OctoManifest.json"
        self.verify_ssl = bool(octo_cfg.get("verify_ssl", True))
        self._pool_maxsize = 32
        self._session = create_session(pool_maxsize=self._pool_maxsize, verify=self.verify_ssl)
        self._session.headers.update(
            {
                "User-Agent": UNITY_UA,
                "X-Unity-Version": UNITY_VERSION,
            }
        )

    def close(self) -> None:
        self._session.close()

    def _ensure_pool_size(self, workers: int) -> None:
        if workers > self._pool_maxsize:
            adapter = HTTPAdapter(pool_connections=workers, pool_maxsize=workers)
            self._session.mount("https://", adapter)
            self._session.mount("http://", adapter)
            self._pool_maxsize = workers

    def has_binary_local_db(self) -> bool:
        """True when the compact binary Protobuf manifest cache exists on disk."""
        return self._local_db_pb_path.is_file()

    def fetch_database(self, revision: int = 0) -> octop.Database:
        url = f"{self.base_url.rstrip('/')}/v2/pub/a/{self.app_id}/v/{self.version}/list/{revision}"
        headers = {
            "User-Agent": UNITY_UA,
            "Accept": f"application/x-protobuf,x-octo-app/{self.app_id}",
            "X-OCTO-KEY": self.client_secret,
            "X-Unity-Version": UNITY_VERSION,
        }
        resp = request_with_retry(
            self._session, "GET", url, headers=headers, timeout=30.0, max_retries=2
        )
        try:
            if resp.status_code < 200 or resp.status_code >= 300:
                raise RuntimeError(f"Octo database request failed: HTTP {resp.status_code}")
            payload = resp.content
        finally:
            resp.close()

        if len(payload) < 32:
            raise ValueError("Octo database response is too short")
        key = hashlib.sha256(self.api_key_seed.encode()).digest()
        pt = _decrypt_aes_cbc_pkcs7(key, payload[:16], payload[16:])
        return octop.Database.FromString(pt)

    def load_octo_cache(self, cache_path: Path) -> octop.Database | None:
        if (
            not cache_path.is_file()
            or len(self.cache_key) not in (16, 24, 32)
            or len(self.cache_iv) != 16
        ):
            return None
        try:
            data = cache_path.read_bytes()
            if len(data) < 17:
                return None
            pt = _decrypt_aes_cbc_pkcs7(self.cache_key, self.cache_iv, data[1:])
            if len(pt) < 16:
                return None
            return octop.Database.FromString(pt[16:])
        except (OSError, ValueError, DecodeError):
            return None

    def load_local_db(self) -> octop.Database | None:
        if self._local_db_pb_path.is_file():
            try:
                return trim_octo_database(
                    octop.Database.FromString(self._local_db_pb_path.read_bytes())
                )
            except (OSError, ValueError, DecodeError):
                pass
        if self._local_db_json_path.is_file():
            try:
                raw = json.loads(self._local_db_json_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    return None
                return trim_octo_database(
                    ParseDict(raw, octop.Database(), ignore_unknown_fields=True)
                )
            except (OSError, ValueError, json.JSONDecodeError, ParseError, DecodeError):
                return None
        return None

    def save_local_db(self, db: octop.Database) -> None:
        compact = trim_octo_database(db)
        self.data_path.mkdir(parents=True, exist_ok=True)
        tmp = self._local_db_pb_path.with_name("OctoManifest.pb.tmp")
        tmp.write_bytes(compact.SerializeToString())
        os.replace(tmp, self._local_db_pb_path)
        self._local_db_json_path.unlink(missing_ok=True)

    @staticmethod
    def _save_download_log(log_path: Path, log: dict[str, str]) -> None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_log = log_path.with_name(f"{log_path.name}.{os.getpid()}.tmp")
        try:
            tmp_log.write_text(json.dumps(log, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_log, log_path)
        except Exception:
            tmp_log.unlink(missing_ok=True)
            raise

    def has_complete_adv_cache(self, db: octop.Database, dest_dir: Path) -> bool:
        """True when every adv_*.txt in db is already cached with matching fingerprint and size."""
        log_path = dest_dir.parent / "download_log.json"
        if not dest_dir.is_dir() or not log_path.exists():
            return False
        try:
            log = json.loads(log_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return False
        if not isinstance(log, dict):
            return False
        for r in db.resourceList:
            if not is_adv_txt(r.name):
                continue
            _validate_adv_filename(r.name)
            fp = dest_dir / r.name
            if log.get(r.name) != _resource_fingerprint(r) or not fp.is_file():
                return False
            st_size = fp.stat().st_size
            expected_size = int(getattr(r, "size", 0) or 0)
            if expected_size > 0:
                if st_size != expected_size:
                    return False
            elif st_size <= 0:
                return False
        return True

    def download_adv_txts(self, db: octop.Database, dest_dir: Path, workers: int = 32) -> int:
        url_fmt = db.urlFormat
        adv_txts = [
            r
            for r in db.resourceList
            if is_adv_txt(r.name) and _validate_adv_filename(r.name)
        ]
        dest_dir.mkdir(parents=True, exist_ok=True)

        headers = {
            "User-Agent": UNITY_UA,
            "X-Unity-Version": UNITY_VERSION,
        }
        log_path = dest_dir.parent / "download_log.json"
        log: dict[str, str] = {}
        log_dirty = False
        if log_path.exists():
            try:
                loaded = json.loads(log_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    log = loaded
                else:
                    log_dirty = True
            except (json.JSONDecodeError, OSError):
                log = {}
                log_dirty = True

        expected_names = {r.name for r in adv_txts}
        # Prune log entries and delete stale files for scripts removed from server manifest.
        for stale_name in list(log):
            if stale_name not in expected_names:
                log.pop(stale_name, None)
                log_dirty = True
        for existing_fp in dest_dir.glob("adv_*.txt"):
            if existing_fp.is_file() and existing_fp.name not in expected_names:
                existing_fp.unlink(missing_ok=True)

        def _is_cached(r) -> bool:
            dest = dest_dir / r.name
            if log.get(r.name) != _resource_fingerprint(r) or not dest.is_file():
                return False
            st_size = dest.stat().st_size
            expected_size = int(getattr(r, "size", 0) or 0)
            return st_size == expected_size if expected_size > 0 else st_size > 0

        remaining = [r for r in adv_txts if not _is_cached(r)]
        if not remaining:
            if log_dirty or not log_path.exists():
                self._save_download_log(log_path, log)
            return len(adv_txts)

        self._ensure_pool_size(workers)
        failed: dict[str, str] = {}

        def dl_one(r) -> tuple[str, str, str | None]:
            dest = dest_dir / r.name
            fp_tag = _resource_fingerprint(r)
            url = url_fmt.replace("{o}", r.objectName)
            expected_size = int(getattr(r, "size", 0) or 0)
            expected_md5 = (getattr(r, "md5", "") or "").strip().lower()
            last_err = "download failed"
            for _attempt in range(3):
                try:
                    resp = request_with_retry(
                        self._session,
                        "GET",
                        url,
                        headers=headers,
                        timeout=30.0,
                        max_retries=2,
                    )
                    try:
                        if resp.status_code < 200 or resp.status_code >= 300:
                            return (r.name, fp_tag, f"HTTP {resp.status_code}")
                        content = resp.content
                    finally:
                        resp.close()
                    if not content:
                        last_err = "empty response"
                        continue
                    if expected_size > 0 and len(content) != expected_size:
                        last_err = f"size mismatch: expected {expected_size}, got {len(content)}"
                        continue
                    if expected_md5:
                        actual_md5 = hashlib.md5(content).hexdigest().lower()
                        if actual_md5 != expected_md5:
                            last_err = f"MD5 mismatch: expected {expected_md5}, got {actual_md5}"
                            continue
                    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                    try:
                        tmp.write_bytes(content)
                        os.replace(tmp, dest)
                    except Exception:
                        tmp.unlink(missing_ok=True)
                        raise
                    return (r.name, fp_tag, None)
                except Exception as exc:
                    return (r.name, fp_tag, str(exc)[:120])
            return (r.name, fp_tag, last_err)

        try:
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                futs = {pool.submit(dl_one, r): r.name for r in remaining}
                for fut in as_completed(futs):
                    name, fp_tag, err = fut.result()
                    if err is None:
                        log[name] = fp_tag
                    else:
                        log.pop(name, None)
                        failed[name] = err
        finally:
            self._save_download_log(log_path, log)

        if failed:
            raise DownloadError(failed, len(adv_txts))
        return len(adv_txts)
