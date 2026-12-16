import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from lib.llm_backend import OpenAIBackend
from lib.state import State, output_key
from lib.text_utils import uid_label
from stages.translate import repair_items, run


def line(n, jp, **fields):
    item = dict(
        uid=f"a:{n}", category="resource", file="a.txt", line=n, command="message",
        field="text", speaker="咲季", jp=jp, status="new", existing_cn="",
    )
    item.update(fields)
    return item


class Replies:
    def __init__(self, *answers):
        self.prompts = []
        self.answers = iter(answers)

    def translate(self, prompt):
        self.prompts.append(prompt)
        return json.dumps({"translations": [
            {"id": uid_label(uid), "translation": cn} for uid, cn in next(self.answers).items()
        ]})


class TranslationTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.cache = Path(root.name)
        self.paths = {"cache_dir": self.cache}

    def save(self, *items):
        with State(self.cache) as state:
            state.replace(output_key(items[0]), items[0]["category"], "source", list(items))

    def test_next_scene_batch_reads_committed_dialogue_and_does_not_leak_other_scene(self):
        self.save(
            line(1, "関係ない話", scene="駅", status="existing", existing_cn="无关的对话"),
            line(2, "先に行くよ", scene="教室"),
            line(3, "待ってよ", scene="教室"),
        )
        backend = Replies({"a:2": "我先走了"}, {"a:3": "等等我"})
        cfg = {"llm": {"batch_size": 1}, "translation": {"character_profiles": {"hski": "说话直率"}}}
        run(cfg, self.paths, backend)
        first, second = backend.prompts
        self.assertIn("说话直率", first)
        self.assertIn("待ってよ", first)
        self.assertNotIn("関係ない話", first)
        self.assertIn("先に行くよ → 我先走了", second)

    def test_memory_reuses_only_unambiguous_matching_voice_and_otherwise_supplies_references(self):
        self.save(
            line(1, "ありがとう", file="b.txt", status="existing", existing_cn="谢谢"),
            line(2, "ありがとう", file="b.txt", status="existing", existing_cn="多谢", speaker="ことね"),
            line(3, "そうだね", file="b.txt", status="existing", existing_cn="是啊"),
            line(4, "そうだね", file="b.txt", status="existing", existing_cn="没错"),
        )
        self.save(line(5, "ありがとう"), line(6, "そうだね"))
        backend = Replies({"a:6": "是这样呢"})
        metrics = run({}, self.paths, backend)
        self.assertEqual(metrics["memory"], 1)
        self.assertIn("そうだね → 没错", backend.prompts[0])
        self.assertNotIn(uid_label("a:5"), backend.prompts[0])
        with State(self.cache) as state:
            self.assertEqual([i["cn"] for i in state.items(output_key(line(5, "")))], ["谢谢", "是这样呢"])

    def test_scoped_term_is_applied_without_llm_and_enforced_inside_sentences(self):
        self.save(line(1, "初星学園"), line(2, "初星学園です"))
        cfg = {"translation": {"terms": [
            {"jp": "初星学園", "cn": "初星学园", "scope": "dialogue", "speaker": "hski"},
            {"jp": "初星学園", "cn": "别的译名", "scope": "master"},
        ]}}
        backend = Replies({"a:2": "这是学校"}, {"a:2": "这是初星学园"})
        metrics = run(cfg, self.paths, backend)
        self.assertEqual((metrics["locked"], metrics["calls"], metrics["repaired"]), (1, 2, 1))
        self.assertNotIn("别的译名", backend.prompts[0])
        self.assertIn("这是学校", backend.prompts[1])
        self.assertIn("固定术语", backend.prompts[1])

    def test_review_keeps_cosmetic_change_but_sends_meaning_change_with_prior_version(self):
        self.save(
            line(1, "待って ", old_jp="待って", status="changed", existing_cn="等等"),
            line(2, "5人が来た", old_jp="3人が来た", status="changed", existing_cn="来了3人"),
        )
        backend = Replies({"a:2": "来了5人"})
        metrics = run({"translation": {"changed_policy": "review"}}, self.paths, backend)
        self.assertEqual(metrics["reviewed"], 1)
        self.assertNotIn(uid_label("a:1"), backend.prompts[0])
        self.assertIn("3人が来た → 来了3人", backend.prompts[0])

    def test_locked_term_cannot_override_placeholder_rules_or_release_bad_text(self):
        item = line(1, "{0}さん")
        self.save(item)
        cfg = {"translation": {"terms": [{"jp": "{0}さん", "cn": "同学"}]}}
        with self.assertRaisesRegex(RuntimeError, "manual review"):
            run(cfg, self.paths)
        with State(self.cache) as state:
            pending, = state.items(output_key(item))
        self.assertIsNone(pending["cn"])
        self.assertIn("占位符", pending["review"])

    def test_token_cost_includes_truncated_request_but_not_backend_history(self):
        self.save(line(1, "おはよう"), line(2, "こんばんは"))
        replies = iter([
            ("stop", "previous run"),
            ("length", json.dumps({"translations": [
                {"id": uid_label("a:1"), "translation": "早上好"}
            ]})[:-2]),
            ("stop", json.dumps({"translations": [
                {"id": uid_label("a:2"), "translation": "晚上好"}
            ]})),
        ])

        def request(*args, **kwargs):
            finish, content = next(replies)
            return SimpleNamespace(status_code=200, json=lambda: {
                "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
                "choices": [{"finish_reason": finish, "message": {"content": content}}],
            })

        backend = OpenAIBackend(
            {"base_url": "https://example.invalid", "api_key": "test", "model": "test"},
            session=SimpleNamespace(request=request),
        )
        backend.translate("history")
        metrics = run({}, self.paths, backend)
        self.assertEqual(metrics["calls"], 2)
        self.assertEqual(metrics["total_tokens"], 56)
        self.assertEqual(metrics["first_pass"], 1)
        self.assertEqual(metrics["repaired"], 1)

    def test_file_repair_only_returns_requested_valid_fixes(self):
        items = [line(1, "こんにちは", cn="你好"), line(2, "{0}さん", cn="错误称呼")]
        backend = Replies({"a:1": "不要改动", "a:2": "{0}先生"})
        result = repair_items({}, items, {"a:2": "占位符缺失"}, backend)
        self.assertEqual(result, {"a:2": "{0}先生"})
        self.assertIn("错误称呼", backend.prompts[0])
        self.assertIn("占位符缺失", backend.prompts[0])
        self.assertNotIn(uid_label("a:1"), backend.prompts[0])
