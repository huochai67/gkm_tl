import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from lib.state import State
from lib.text_utils import uid_label
from run import run_pipeline
from stages import build, extract, package, validate
from tools.export_pending import apply_reviews


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = {key: root / key for key in (
            'cache_dir', 'output', 'server_cache', 'mod_cache', 'nightly_mod_cache')}
        self.cache = self.paths['cache_dir']
        self.cfg = {'paths': self.paths, 'validation': {'repair_attempts': 0}}
        self.raw = self.paths['server_cache'] / 'res_raw'
        self.raw.mkdir(parents=True)
        self.adv = self.raw / 'adv_test.txt'
        self.key = 'local-files/resource/adv_test.txt'
        self.base = self.paths['mod_cache'] / self.key
        self.base.parent.mkdir(parents=True)
        self.zip = self.paths['output'] / 'GakumasTranslationData.zip'

    def run_cached(self):
        run_pipeline(self.cfg, offline=True)
        return json.loads((self.cache / 'reports/run.json').read_text())

    def test_no_llm_still_builds_upstream_changes_and_removes_deleted_files(self):
        noise = '[message text=既存 clip=not-a-clip]\n' * 30
        self.adv.write_text(noise + '[narration text=こんにちは]\n')
        self.base.write_text(noise.replace('既存', r'<r\=既存>原有</r>') +
                             '[narration text=<r\\=こんにちは>你好</r>]\n')
        self.run_cached()
        with zipfile.ZipFile(self.zip) as archive:
            self.assertIn('你好', archive.read(self.key).decode())
        old_hash = self.zip.read_bytes()
        metrics = self.run_cached()
        self.assertEqual(metrics['files']['unchanged'], 1)
        self.assertEqual(metrics['build']['checked'], 0)
        self.assertFalse(metrics['packaged'])
        self.assertEqual(self.zip.read_bytes(), old_hash)
        self.base.write_text(self.base.read_text().replace('你好', '您好'))
        metrics = self.run_cached()
        self.assertTrue(metrics['packaged'])
        with zipfile.ZipFile(self.zip) as archive:
            self.assertIn('您好', archive.read(self.key).decode())
        self.base.unlink()
        self.adv.unlink()
        self.run_cached()
        with zipfile.ZipFile(self.zip) as archive:
            self.assertNotIn(self.key, archive.namelist())
        self.assertFalse((self.paths['output'] / 'GakumasTranslationData' / self.key).exists())

    def test_same_position_different_source_never_restores_old_checkpoint(self):
        self.adv.write_text('[narration text=こんにちは]\n')
        extract.run(self.cfg, self.paths)
        with State(self.cache) as state:
            original, = state.items(self.key)
            state.accept(original, '你好', 'machine')
        self.adv.write_text('[wait time=1]\n[narration text=こんにちは]\n')
        extract.run(self.cfg, self.paths)
        with State(self.cache) as state:
            moved, = state.items(self.key)
            self.assertEqual(moved['segment_id'], original['segment_id'])
            self.assertEqual(moved['cn'], '你好')
            self.assertEqual(moved['line'], 2)
        self.adv.write_text('[wait time=1]\n[narration text=おやすみ]\n')
        extract.run(self.cfg, self.paths)
        with State(self.cache) as state:
            new, = state.items(self.key)
            self.assertIsNone(new['cn'])
            self.assertNotEqual(moved['source_hash'], new['source_hash'])
            with self.assertRaises(ValueError):
                apply_reviews(state, [moved])
            apply_reviews(state, [dict(new, cn='晚安')])
        self.run_cached()
        with zipfile.ZipFile(self.zip) as archive:
            self.assertIn('晚安', archive.read(self.key).decode())
        with State(self.cache) as state:
            apply_reviews(state, [dict(new, cn='早点休息')])
        with self.assertRaises(RuntimeError):
            package.run(self.cfg, self.paths)

    def test_regression_on_official_error_line_blocks_then_only_failed_field_is_repaired(self):
        self.adv.write_text('[narration text=残り{0}回 clip=bad]\n[narration text=ありがとう]\n')
        extract.run(self.cfg, self.paths)
        with State(self.cache) as state:
            first, second = state.items(self.key)
            state.accept(first, '剩余次数', 'machine')
            state.accept(second, '谢谢', 'machine')
        with self.assertRaisesRegex(RuntimeError, 'placeholder'):
            build.run(self.cfg, self.paths)
        with self.assertRaises(RuntimeError):
            package.run(self.cfg, self.paths)
        with State(self.cache) as state:
            self.assertIn('placeholder', state.items(self.key)[0]['review'])
        self.cfg['validation']['repair_attempts'] = 1
        calls = []

        class Backend:
            def translate(self, prompt):
                calls.append(prompt)
                return json.dumps({'translations': [{'id': uid_label(first['uid']), 'translation': '剩余{0}次'}]})

        build.run(self.cfg, self.paths, backend=Backend())
        self.assertEqual(len(calls), 1)
        self.assertNotIn(uid_label(second['uid']), calls[0])
        result = validate.run(self.cfg, self.paths)
        self.assertEqual(result['review_count'], 0)
        package.run(self.cfg, self.paths)
        with zipfile.ZipFile(self.zip) as archive:
            output = archive.read(self.key).decode()
            self.assertIn('剩余{0}次', output)
            self.assertIn('谢谢', output)

    def test_partial_master_and_nightly_updates_invalidate_only_their_targets(self):
        master = self.paths['server_cache'] / 'master'
        master.mkdir()
        (master / 'Unit.yaml').write_text('- id: u\n  name: テスト\n')
        fallback = self.paths['nightly_mod_cache'] / 'local-files/masterTrans/Unit.json'
        fallback.parent.mkdir(parents=True)
        fallback.write_text(json.dumps({'data': [{'id': 'u', 'name': '测试'}]}))
        self.adv.write_text('[timeline]\n')
        self.run_cached()
        fallback.write_text(json.dumps({'data': [{'id': 'u', 'name': '试验'}]}))
        metrics = self.run_cached()
        self.assertEqual(metrics['files']['modified'], 1)
        self.assertEqual(metrics['build']['checked'], 0)
        with zipfile.ZipFile(self.zip) as archive:
            self.assertIn('试验', archive.read('local-files/masterTrans/Unit.json').decode())
        (master / 'Unit.yaml').write_text('- id: u\n  name: テスト変更\n')
        extract.run(self.cfg, self.paths)
        with State(self.cache) as state:
            changed, = state.items('local-files/masterTrans/Unit.json')
            self.assertEqual(changed['status'], 'changed')
            self.assertEqual(changed['old_jp'], 'テスト')

    def test_outliers_are_reviewable_but_do_not_block_valid_output(self):
        self.adv.write_text('[narration text=やあ]\n')
        extract.run(self.cfg, self.paths)
        with State(self.cache) as state:
            item, = state.items(self.key)
            state.accept(item, '异常长的句子。' * 12, 'machine')
        self.run_cached()
        with State(self.cache) as state:
            flagged, = state.items(self.key)
            self.assertIn('长度', flagged['review'])
        with zipfile.ZipFile(self.zip) as archive:
            self.assertIn('异常长', archive.read(self.key).decode())

    def test_modified_output_cannot_bypass_gate(self):
        self.adv.write_text('[timeline]\n')
        self.run_cached()
        output = self.paths['output'] / 'GakumasTranslationData' / self.key
        output.write_text('corrupt')
        with self.assertRaisesRegex(RuntimeError, 'modified'):
            package.run(self.cfg, self.paths)
        self.run_cached()
        self.assertEqual(output.read_text(), self.adv.read_text())
