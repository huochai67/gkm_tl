import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path

from lib.llm_backend import FatalLLMError, LLMError
from lib.state import State
from lib.text_utils import uid_label
from run import run_pipeline
from stages import build, extract, package, translate


class Responses:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.prompts = []

    def translate(self, prompt):
        self.prompts.append(prompt)
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, str):
            return reply
        return json.dumps({'translations': [
            {'id': uid_label(uid), 'translation': cn} for uid, cn in reply.items()
        ]})


class TranslationFailureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = {k: root / k for k in ('cache_dir', 'server_cache', 'mod_cache', 'nightly_mod_cache', 'output')}
        self.cfg = {'paths': self.paths, 'llm': {'max_fallback_items': 1, 'max_concurrent': 1}}
        self.raw = self.paths['server_cache'] / 'res_raw'
        self.raw.mkdir(parents=True)
        self.script = self.raw / 'adv_demo.txt'
        self.key = 'local-files/resource/adv_demo.txt'
        self.cache = self.paths['cache_dir']
        self.report = self.cache / 'reports/translation_failures.json'
        self.uid = 'adv_demo:1:text'
        self.archive = self.paths['output'] / 'GakumasTranslationData.zip'

    def test_single_failure_preserves_source_and_retries_only_unresolved_field(self):
        self.script.write_text('[narration text=残り{0}回]\n[narration text=ありがとう]\n')
        invalid = {self.uid: '错误译文'}
        backend = Responses({**invalid, 'adv_demo:2:text': '谢谢'}, invalid, invalid)
        run_pipeline(self.cfg, offline=True, backend=backend)
        with zipfile.ZipFile(self.archive) as z:
            output = z.read(self.key).decode()
            self.assertIn('[narration text=残り{0}回]', output)
            self.assertIn('谢谢', output)
            self.assertNotIn('错误译文', output)
        with State(self.cache) as state:
            self.assertEqual(state.pending_files(), [self.key])
            self.assertIsNone(state.items(self.key)[0]['cn'])
        report = json.loads(self.report.read_text())
        self.assertEqual(report['first_pass_errors'], {'placeholder': 1})
        self.assertEqual(report['by_strategy']['narration']['first_pass'], 1)
        failure, = report['failures']
        self.assertEqual((failure['uid'], failure['rejected'], failure['fallback']), (self.uid, '错误译文', 'source'))
        with self.assertRaisesRegex(RuntimeError, 'fallback limit'):
            package.run({}, self.paths)
        retry = Responses({self.uid: '还剩{0}次'})
        run_pipeline(self.cfg, offline=True, backend=retry)
        self.assertEqual(len(retry.prompts), 1)
        self.assertNotIn(uid_label('adv_demo:2:text'), retry.prompts[0])
        self.assertEqual(json.loads(self.report.read_text())['failures'], [])
        with zipfile.ZipFile(self.archive) as z:
            self.assertIn('还剩{0}次', z.read(self.key).decode())

    def test_master_source_fallback_retains_original_segments(self):
        master = self.paths['server_cache'] / 'master'
        master.mkdir()
        group = [{'text': '手札', 'targetId': 'hand'}, {'text': 'を', 'targetId': ''},
                 {'text': '1', 'targetId': ''}, {'text': 'に変更', 'targetId': 'change'}]
        (master / 'Cards.yaml').write_text(json.dumps([{'id': 'x', 'produceDescriptions': group}], ensure_ascii=False))
        rel = 'local-files/masterTrans/Cards.json'
        uid = 'master:Cards:x:produceDescriptions'
        bad = {uid: '错误的分段'}
        backend = Responses(bad, bad)
        run_pipeline(self.cfg, offline=True, backend=backend)
        self.assertIn('片段 3:', backend.prompts[-1])
        with zipfile.ZipFile(self.archive) as z:
            self.assertEqual(json.loads(z.read(rel))['data'][0]['produceDescriptions'], group)
        report = json.loads(self.report.read_text())
        self.assertEqual(report['by_master_table']['Cards.json']['failed'], 1)
        self.assertEqual(report['failures'][0]['code'], 'segments')
        with State(self.cache) as state:
            self.assertIsNone(state.items(rel)[0]['cn'])

    def test_cosmetic_change_may_reuse_valid_old_text_but_must_remain_pending(self):
        self.cfg['translation'] = {'changed_policy': 'retranslate'}
        self.script.write_text('[narration text=おはよう{0}]\n')
        extract.run(self.cfg, self.paths)
        with State(self.cache) as state:
            item, = state.items(self.key)
            item.update(status='changed', old_jp=' おはよう{0}', existing_cn='早上好{0}')
            state.replace(self.key, 'resource', 'updated', [item])
        bad = {self.uid: '缺少占位符'}
        translate.run(self.cfg, self.paths, Responses(bad, bad))
        output = build.run(self.cfg, self.paths)
        self.assertIn('早上好{0}', (output / self.key).read_text())
        with State(self.cache) as state:
            self.assertEqual(state.pending_files(), [self.key])
        self.script.write_text('[narration text=また明日{0}]\n')
        extract.run(self.cfg, self.paths)
        with self.assertRaisesRegex(RuntimeError, 'Pending translations'):
            build.run(self.cfg, self.paths)

    def test_over_limit_rejects_all_exceptions_and_keeps_package_blocked(self):
        self.script.write_text('[narration text=残り{0}回]\n[narration text=残り{1}枚]\n')
        invalid = {self.uid: '错误', 'adv_demo:2:text': '错误'}
        with self.assertRaisesRegex(RuntimeError, '2 translations failed'):
            run_pipeline(self.cfg, offline=True, backend=Responses(*[invalid] * 4))
        report = json.loads(self.report.read_text())
        self.assertEqual([r['fallback'] for r in report['failures']], [None, None])
        with self.assertRaisesRegex(RuntimeError, 'Pending translations'):
            build.run(self.cfg, self.paths)
        with self.assertRaisesRegex(RuntimeError, 'Incomplete build'):
            package.run(self.cfg, self.paths)

    def test_circuit_stops_outage_without_throwing_away_valid_batches(self):
        self.cfg['llm'].update(batch_size=1, max_fallback_items=10)
        self.script.write_text(''.join(f'[narration text=第{i}回]\n' for i in range(8)))
        denied = LLMError('HTTP 503: https://provider.example/?key=do-not-log')
        backend = Responses({self.uid: '第零回'}, denied, denied, denied)
        with redirect_stdout(io.StringIO()) as console, self.assertRaisesRegex(FatalLLMError, 'circuit'):
            run_pipeline(self.cfg, offline=True, backend=backend)
        self.assertEqual(len(backend.prompts), 4)
        self.assertNotIn('do-not-log', self.report.read_text() + console.getvalue())
        report = json.loads(self.report.read_text())
        self.assertEqual(report['request_errors'], {'HTTP 503': 3})
        self.assertEqual(report['failures'][0]['code'], 'api')
        with State(self.cache) as state:
            rows = state.items(self.key)
            self.assertEqual(rows[0]['cn'], '第零回')
            self.assertNotIn('review', rows[-1])
            self.assertIsNone(rows[-1]['cn'])
        self.assertFalse(self.archive.exists())

    def test_http_failure_is_not_a_content_fallback_even_under_limit(self):
        self.script.write_text('[narration text=テスト]\n')
        with self.assertRaisesRegex(RuntimeError, 'manual review'):
            run_pipeline(self.cfg, offline=True, backend=Responses(TimeoutError('connection lost')))
        self.assertEqual(json.loads(self.report.read_text())['request_errors'], {'TimeoutError': 1})
        self.assertFalse(self.archive.exists())

    def test_success_resets_outage_streak_and_records_first_pass_repairs(self):
        self.cfg['llm'].update(batch_size=1)
        self.script.write_text(''.join(f'[narration text=第{i}回]\n' for i in range(5)))
        backend = Responses(TimeoutError(), TimeoutError(), 'malformed', {'adv_demo:3:text': '第三回'},
                            TimeoutError(), {'adv_demo:5:text': '第五回'})
        with self.assertRaisesRegex(RuntimeError, '3 translations failed'):
            run_pipeline(self.cfg, offline=True, backend=backend)
        stats = json.loads(self.report.read_text())
        self.assertEqual(stats['by_strategy']['narration']['repaired'], 1)
        self.assertEqual(stats['first_pass_errors'], {'api': 3, 'invalid_json': 1})
        with State(self.cache) as state:
            self.assertEqual(state.items(self.key)[-1]['cn'], '第五回')

    def test_fatal_status_has_diagnostic_without_provider_body(self):
        self.script.write_text('[narration text=こんにちは]\n')
        with self.assertRaisesRegex(FatalLLMError, '401') as failure:
            run_pipeline(self.cfg, offline=True, backend=Responses(FatalLLMError('HTTP 401: private data')))
        self.assertNotIn('private data', str(failure.exception) + self.report.read_text())
        self.assertEqual(json.loads(self.report.read_text())['failures'][0]['code'], 'fatal')

    def test_unusable_response_never_qualifies_for_source_fallback(self):
        self.script.write_text('[narration text=テスト]\n')
        backend = Responses('not JSON', 'not JSON')
        with self.assertRaisesRegex(RuntimeError, 'manual review'):
            run_pipeline(self.cfg, offline=True, backend=backend)
        self.assertEqual(json.loads(self.report.read_text())['request_errors'], {'invalid_json': 2})
        self.assertFalse(self.archive.exists())
