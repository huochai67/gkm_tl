import copy
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import requests
import yaml
from google.protobuf.message import DecodeError
from sqlcipher3 import dbapi2 as sqlcipher

from lib.master import CACHE_NAME, export_yaml, master_is_current, sync_master
from lib.parser_master import extract_master_table, extract_master_text, master_tables
from lib.proto.master import master_message


class _PackHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.downloads.append(self.path)
        content = self.server.packs.get(self.path)
        if content is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_args):
        pass


class MasterTests(unittest.TestCase):
    KEY = "ab" * 32

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _PackHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.destination = self.root / "master"
        self.export = self.root / "yaml"
        self.session = requests.Session()
        self.addCleanup(self.session.close)
        self.server.packs = {}
        self.server.downloads = []
        self.pack_number = 0

    def pack(self, table, *rows):
        """Serve a real SQLCipher database containing serialized protobuf rows."""
        self.pack_number += 1
        database = self.root / f"pack-{self.pack_number}.db"
        with closing(sqlcipher.connect(str(database))) as db:
            db.execute(f'''PRAGMA key = "x'{self.KEY}'"''')
            db.execute(f'CREATE TABLE "{table}" (data BLOB NOT NULL)')
            db.executemany(
                f'INSERT INTO "{table}" (data) VALUES (?)',
                ((row if isinstance(row, bytes) else row.SerializeToString(),) for row in rows),
            )
            db.commit()
        content = database.read_bytes()
        self.assertNotEqual(content[:16], b"SQLite format 3\x00")
        path = f"/pack-{self.pack_number}"
        self.server.packs[path] = content
        return {"type": table, "download_url": self.url + path, "crypto_key": self.KEY}

    def manifest(self, *packs, version="v1"):
        return {"version": version, "packs": list(packs)}

    def table(self, name):
        return yaml.safe_load((self.export / f"{name}.yaml").read_text(encoding="utf-8"))

    def snapshot(self):
        return {path.name: path.read_bytes() for path in self.destination.iterdir()}

    def test_encrypted_tables_preserve_proto_names_enums_defaults_and_int64(self):
        achievement = master_message("Achievement")(
            id="achievement-1", category=1, name="初めての達成", targetIds1=["idol-1"]
        )
        bgm = master_message("Bgm")(page="home", viewStartTime=9007199254740993)
        piece = master_message("IdolCardPiece")(idolCardId="idol-1")
        progress = master_message("AchievementProgress")(achievementId="achievement-1")
        progress.rewards.add(resourceId="reward-1")
        manifest = self.manifest(
            self.pack("Achievement", achievement, master_message("Achievement")()),
            self.pack("Bgm", bgm),
            self.pack("IdolCardPiece", piece),
            self.pack("AchievementProgress", progress),
            self.pack("AssetDownload"),
        )
        self.assertTrue(sync_master(self.session, manifest, self.destination))
        self.assertEqual(set(self.snapshot()), {CACHE_NAME})
        self.assertEqual(export_yaml(self.destination, self.export), 5)
        first, default = self.table("Achievement")
        self.assertEqual(first["name"], "初めての達成")
        self.assertEqual(first["category"], "AchievementCategory_Idol")
        self.assertEqual(first["targetIds1"], ["idol-1"])
        self.assertNotIn("target_ids1", first)
        self.assertEqual(default["category"], "AchievementCategory_Unknown")
        self.assertEqual(default["targetIds1"], [])
        self.assertEqual(default["targetValue"], 0)
        self.assertIs(default["isTrueEndAchievement"], False)
        self.assertEqual(default["description"], "")
        self.assertEqual(self.table("Bgm")[0]["viewStartTime"], "9007199254740993")
        self.assertEqual(self.table("Bgm")[0]["viewEndTime"], "0")
        self.assertIsNone(self.table("IdolCardPiece")[0]["exchangeReward"])
        reward = self.table("AchievementProgress")[0]["rewards"][0]
        self.assertEqual(reward["resourceId"], "reward-1")
        self.assertEqual(reward["resourceType"], "ResourceType_Unknown")
        self.assertEqual(reward["quantity"], 0)
        self.assertEqual(self.table("AssetDownload"), [])
        self.assertTrue(master_is_current(manifest, self.destination))
        self.assertEqual((self.export / ".master_version").read_text(), "v1")
        self.assertTrue(master_is_current(manifest, self.export))
        self.assertFalse(sync_master(self.session, manifest, self.export))
        self.assertEqual(len(self.server.downloads), 5)

    def test_complete_cache_skips_network_and_incomplete_cache_is_rebuilt(self):
        manifest = self.manifest(
            self.pack("Achievement", master_message("Achievement")(id="one")),
            self.pack("Bgm", master_message("Bgm")()),
        )
        self.assertFalse(master_is_current(manifest, self.destination))
        self.assertTrue(sync_master(self.session, manifest, self.destination))
        self.assertFalse(sync_master(self.session, manifest, self.destination))
        self.assertEqual(len(self.server.downloads), 2)
        with closing(sqlite3.connect(self.destination / CACHE_NAME)) as db:
            db.execute("DELETE FROM catalog WHERE name='Bgm'")
            db.commit()
        self.assertFalse(master_is_current(manifest, self.destination))
        self.assertTrue(sync_master(self.session, manifest, self.destination))
        self.assertEqual(len(self.server.downloads), 4)
        self.assertTrue(master_is_current(manifest, self.destination))

    def test_new_version_removes_obsolete_tables(self):
        old = self.manifest(self.pack("Achievement"), self.pack("Bgm"))
        sync_master(self.session, old, self.destination)
        new = self.manifest(self.pack("Achievement"), version="v2")
        self.assertTrue(sync_master(self.session, new, self.destination))
        self.assertEqual(set(master_tables(self.destination)), {"Achievement"})
        self.assertTrue(master_is_current(new, self.destination))
        self.assertFalse(master_is_current(old, self.destination))

    def test_fingerprints_follow_decoded_content_and_duplicate_order_not_version(self):
        achievement = master_message("Achievement")
        first = achievement(id="repeat", name="一番")
        second = achievement(id="repeat", name="二番")
        bgm = master_message("Bgm")(page="home")
        old = self.manifest(self.pack("Achievement", first, second), self.pack("Bgm", bgm))
        sync_master(self.session, old, self.destination)
        before = master_tables(self.destination)
        new = self.manifest(self.pack("Bgm", bgm), self.pack("Achievement", second, first), version="v2")
        sync_master(self.session, new, self.destination)
        after = master_tables(self.destination)
        self.assertEqual(before["Bgm"], after["Bgm"])
        self.assertNotEqual(before["Achievement"], after["Achievement"])
        cache = (self.destination / CACHE_NAME).read_bytes()
        self.assertNotIn(self.KEY.encode(), cache)
        self.assertNotIn(self.url.encode(), cache)

    def test_extract_one_table_and_round_trip_legacy_yaml(self):
        achievement = master_message("Achievement")
        manifest = self.manifest(self.pack(
            "Achievement",
            achievement(id="repeat", name="初めて", targetIds1=["カード"]),
            achievement(id="repeat", name="二回目"),
        ))
        sync_master(self.session, manifest, self.destination)
        primary = self.root / "primary"
        fallback = self.root / "fallback"
        primary.mkdir()
        fallback.mkdir()
        (primary / "Achievement.json").write_text(
            '{"data":[{"id":"repeat","name":""},{"id":"repeat","name":"第二次"}]}', encoding="utf-8"
        )
        (primary / "Unrelated.json").write_text("not JSON")
        (fallback / "Achievement.json").write_text(
            '{"data":[{"id":"repeat","name":"首次"}]}', encoding="utf-8"
        )
        previous = {"master:Achievement:repeat#0:name": "初回"}
        items = extract_master_table(self.destination, "Achievement", primary, fallback, previous)
        by_uid = {item["uid"]: item for item in items}
        first = by_uid["master:Achievement:repeat#0:name"]
        self.assertEqual((first["existing_cn"], first["status"]), ("首次", "changed"))
        self.assertEqual(by_uid["master:Achievement:repeat#1:name"]["existing_cn"], "第二次")
        self.assertEqual(by_uid["master:Achievement:repeat#0:targetIds1[0]"]["jp"], "カード")
        export_yaml(self.destination, self.export)
        self.assertEqual(extract_master_table(self.export, "Achievement", primary, fallback, previous), items)
        self.assertEqual(
            extract_master_text(self.destination, primary, fallback_mod_master_dir=fallback),
            extract_master_text(self.export, primary, fallback_mod_master_dir=fallback),
        )

    def test_non_text_occurrences_still_affect_overlay_alignment(self):
        achievement = master_message("Achievement")
        manifest = self.manifest(self.pack(
            "Achievement", achievement(id="same"), achievement(id="same", name="二番")
        ))
        sync_master(self.session, manifest, self.destination)
        (self.root / "Achievement.json").write_text(
            '{"data":[{"id":"same","name":"第一"},{"id":"same","name":"第二"}]}', encoding="utf-8"
        )
        item, = extract_master_text(self.destination, self.root)
        self.assertEqual((item["uid"], item["existing_cn"]), ("master:Achievement:same#1:name", "第二"))

    def test_export_does_not_replace_input_or_unrelated_yaml(self):
        sync_master(self.session, self.manifest(self.pack("Bgm")), self.destination)
        self.export.mkdir()
        config = self.export / "config.yaml"
        config.write_text("keep: true\n")
        with self.assertRaises(ValueError):
            export_yaml(self.destination, self.destination)
        with self.assertRaises(ValueError):
            export_yaml(self.destination, self.export)
        self.assertEqual(config.read_text(), "keep: true\n")

    def test_upgrading_legacy_cache_prefers_sqlite_even_with_obsolete_yaml(self):
        self.destination.mkdir()
        (self.destination / ".master_version").write_text("old")
        (self.destination / "Bgm.yaml").write_text("- id: b\n  name: 旧曲\n", encoding="utf-8")
        old = self.manifest(self.pack("Bgm"), version="old")
        self.assertTrue(master_is_current(old, self.destination))
        self.assertEqual(set(master_tables(self.destination)), {"Bgm"})
        new = self.manifest(self.pack("Achievement"))
        sync_master(self.session, new, self.destination)
        self.assertEqual(set(master_tables(self.destination)), {"Achievement"})
        self.assertFalse(master_is_current(old, self.destination))
        self.assertEqual(extract_master_text(self.destination, self.root), [])

    def test_decode_failure_leaves_entire_previous_version_unchanged(self):
        old = self.manifest(self.pack("Achievement", master_message("Achievement")(id="old")))
        sync_master(self.session, old, self.destination)
        before = self.snapshot()
        broken = self.manifest(
            self.pack("Achievement", master_message("Achievement")(id="new")),
            self.pack("Bgm", b"\xff"), version="v2",
        )
        with self.assertRaises(DecodeError):
            sync_master(self.session, broken, self.destination)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(master_is_current(old, self.destination))
        self.assertEqual(list(self.root.glob(".master-*")), [])

    def test_wrong_crypto_key_cannot_publish(self):
        old = self.manifest(self.pack("Achievement"))
        sync_master(self.session, old, self.destination)
        before = self.snapshot()
        pack = self.pack("Bgm")
        pack["crypto_key"] = "cd" * 32
        with self.assertRaises(sqlcipher.DatabaseError):
            sync_master(self.session, self.manifest(pack, version="v2"), self.destination)
        self.assertEqual(self.snapshot(), before)

    def test_missing_download_does_not_create_a_published_directory(self):
        pack = self.pack("Bgm")
        self.server.packs.clear()
        with self.assertRaises(requests.HTTPError):
            sync_master(self.session, self.manifest(pack), self.destination)
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.root.glob(".master-*")), [])

    def test_publish_failure_restores_previous_directory(self):
        old = self.manifest(self.pack("Achievement"))
        sync_master(self.session, old, self.destination)
        before = self.snapshot()
        new = self.manifest(self.pack("Bgm"), version="v2")
        replace = Path.replace

        def fail_publication(source, target):
            if source.name == CACHE_NAME:
                raise OSError("injected publication failure")
            return replace(source, target)

        with patch.object(Path, "replace", fail_publication):
            with self.assertRaisesRegex(OSError, "publication failure"):
                sync_master(self.session, new, self.destination)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(self.root.glob(".master-*")), [])

    def test_unknown_schema_cannot_publish_even_with_matching_cache_marker(self):
        manifest = self.manifest(self.pack("Bgm"))
        sync_master(self.session, manifest, self.destination)
        before = self.snapshot()
        manifest["packs"][0]["type"] = "UnrecognizedNewMasterTable"
        (self.destination / "UnrecognizedNewMasterTable.yaml").write_text("[]\n")
        for operation in (master_is_current, lambda m, d: sync_master(self.session, m, d)):
            with self.assertRaisesRegex(ValueError, "Unknown Master table schema"):
                operation(manifest, self.destination)
        self.assertEqual((self.destination / CACHE_NAME).read_bytes(), before[CACHE_NAME])
        self.assertEqual(len(self.server.downloads), 1)

    def test_invalid_table_names_and_keys_fail_before_download(self):
        valid = self.manifest(self.pack("Bgm"))
        for name in ("../Bgm", "Bgm/child", 'Bgm";DROP TABLE Bgm;--', "Bgm.yaml", "Bgm\\child"):
            with self.subTest(name=name):
                manifest = copy.deepcopy(valid)
                manifest["packs"][0]["type"] = name
                with self.assertRaises(ValueError):
                    sync_master(self.session, manifest, self.destination)
        for key in ("", "ab", "zz" * 32, "ab" * 32 + "'", "secret-key-must-not-leak"):
            with self.subTest(key_length=len(key)):
                manifest = copy.deepcopy(valid)
                manifest["packs"][0]["crypto_key"] = key
                with self.assertRaisesRegex(ValueError, "Invalid Master crypto key") as error:
                    sync_master(self.session, manifest, self.destination)
                if key:
                    self.assertNotIn(key, str(error.exception))
        self.assertEqual(self.server.downloads, [])
        self.assertFalse(self.destination.exists())

    def test_empty_manifest_and_duplicate_tables_are_rejected(self):
        pack = self.pack("Bgm")
        for manifest in (self.manifest(), self.manifest(pack, pack)):
            with self.assertRaises(ValueError):
                sync_master(self.session, manifest, self.destination)
        self.assertEqual(self.server.downloads, [])


if __name__ == "__main__":
    unittest.main()
