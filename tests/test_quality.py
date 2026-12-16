import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from lib.parser_resource import build_resource_line
from lib.quality import audit_adv, validate_translation
from lib.script_checker import check_script_text
from tools.check_txt import main


class TranslationChecks(unittest.TestCase):
    def test_game_stats_and_placeholders_keep_sign_percent_precision_and_multiplicity(self):
        item = {"category": "master", "field": "description", "jp": "{0}の効果＋２.５％、3回、{0}に{limit}"}
        valid = "{0}效果+2.5%，3次，{0}获{limit}"
        self.assertIsNone(validate_translation(item, valid))
        for missing in ("{0}", "{limit}", "+", "%", ".", "3"):
            with self.subTest(missing=missing):
                self.assertIsNotNone(validate_translation(item, valid.replace(missing, "", 1)))
        self.assertIsNotNone(validate_translation(item, valid.replace("+", "-")))

    def test_new_tags_brackets_empty_segments_and_real_breaks_are_rejected(self):
        item = {"category": "resource", "jp": r"[<em>語</em>\n次"}
        self.assertIsNone(validate_translation(item, r"[<em>词</em>\n下"))
        for bad in (r"[<r\=读>词</r>\n下", r"[[<em>词</em>\n下", r"[</em>词<em>\n下",
                    r"[<em>词</em>\n", "[<em>词</em>\n下", " "):
            with self.subTest(cn=bad):
                self.assertIsNotNone(validate_translation(item, bad))
        self.assertIsNotNone(validate_translation({"category": "resource", "jp": "語"}, r"\\[词"))
        self.assertIsNone(validate_translation({"category": "resource", "jp": "語"}, r"\[词\]"))


class AdvDifferentialChecks(unittest.TestCase):
    def test_numeric_only_wrapper_is_checked_without_a_source_file(self):
        result = check_script_text(r"[message text=<r\={0}>正文</r>]")
        self.assertIn("wrapper_placeholder_mismatch", {i["code"] for i in result["issues"]})

    def test_identical_japanese_text_is_a_warning_not_a_blocker(self):
        raw = "[narration text=テスト]"
        built = build_resource_line(raw, {"text": "テスト"})
        result = audit_adv(raw, raw, built, "adv.txt", [])
        self.assertFalse(result["blocking"])
        self.assertIn(("untranslated_text", "warning"), {
            (i["code"], i["severity"]) for i in result["issues"] if i["classification"] == "introduced"
        })

    def test_existing_issues_do_not_hide_extra_same_line_occurrences(self):
        raw = "[unreleased_command foo=bar]\n[message text=あ[ name=な]"
        old = raw.replace("な", "坏]")
        new = old.replace("あ[", "译[[")
        item = {"line": 2, "field": "text", "jp": "あ[", "cn": "译[[", "fresh": True,
                "uid": "adv:2:text", "segment_id": 123}
        report = audit_adv(raw, old, new, "adv.txt", [item])
        self.assertEqual([i["uid"] for i in report["blocking"]], [item["uid"]])
        self.assertEqual(report["summary"]["inherited"], 1)
        self.assertEqual(
            {i["code"] for i in report["issues"] if i["classification"] == "official"},
            {"unknown_command", "stray_bracket_in_text"},
        )
        shifted = audit_adv("[timeline]\n" + raw, "[timeline]\n" + old, "[timeline]\n" + new,
                            "adv.txt", [dict(item, line=3, uid="adv:3:text")])
        self.assertEqual(report["blocking"][0]["fingerprint"], shifted["blocking"][0]["fingerprint"])

    def test_choice_index_distinguishes_resolved_and_new_issues(self):
        raw = "[choicegroup choices=[choice text={0}あ] choices=[choice text={0}い]]"
        old = raw.replace("{0}あ", "甲")
        new = raw.replace("{0}い", "乙")
        items = [{"line": 1, "field": "text[1]", "jp": "{0}い", "cn": "乙", "fresh": True, "uid": "second"}]
        issues = audit_adv(raw, old, new, "adv.txt", items)["issues"]
        self.assertEqual(
            {(i["field"], i["classification"], i["uid"]) for i in issues if i["code"] == "source_placeholder_mismatch"},
            {("text[0]", "resolved", ""), ("text[1]", "introduced", "second")},
        )

    def test_title_and_newlines_use_plugin_encoding(self):
        raw = r"[title title=序章{0}\n clip=none]"
        item = {"line": 1, "field": "text", "jp": r"序章{0}\n", "cn": r"第一章\n", "fresh": True, "uid": "title"}
        clean = build_resource_line(raw, {"text": r"第一章{0}\n"})
        self.assertFalse(audit_adv(raw, raw, clean, "adv.txt", [item])["blocking"])
        built = build_resource_line(raw, {"text": item["cn"]})
        issues = audit_adv(raw, raw, built, "adv.txt", [item])["blocking"]
        self.assertIn(("source_placeholder_mismatch", "title"), [(i["code"], i["uid"]) for i in issues])

    def test_trusted_corruption_is_inherited_but_a_shared_builder_bug_is_not(self):
        raw = "[message text=あ name=な clip=none]"
        upstream = {"line": 1, "field": "name", "jp": "な", "cn": "名 unknown=1", "fresh": False}
        trusted = build_resource_line(raw, {"name": upstream["cn"]})
        self.assertFalse(audit_adv(raw, trusted, trusted, "adv.txt", [upstream])["blocking"])
        for broken in (trusted.replace(" clip=none", ""), trusted.replace("unknown=1", "unknown=2"), ""):
            with self.subTest(broken=broken):
                issues = audit_adv(raw, broken, broken, "adv.txt", [upstream])["blocking"]
                self.assertTrue(issues)
                self.assertTrue(all(not issue["uid"] for issue in issues))

    def test_trusted_name_damage_and_new_text_error_share_a_line(self):
        raw = "[message text={0}さん name=な clip=none]"
        trusted = build_resource_line(raw, {"name": "名 unknown=1"})
        built = build_resource_line(raw, {"name": "名 unknown=1", "text": "先生"})
        items = [
            {"line": 1, "field": "name", "cn": "名 unknown=1", "fresh": False},
            {"line": 1, "field": "text", "cn": "先生", "fresh": True, "uid": "new"},
        ]
        blocked = audit_adv(raw, trusted, built, "adv.txt", items)["blocking"]
        self.assertEqual({i["uid"] for i in blocked}, {"new"})
        self.assertIn("source_placeholder_mismatch", {i["code"] for i in blocked})

    def test_extra_command_does_not_reclassify_later_official_errors(self):
        raw = "[message text=あ]\n[upstream_bad]"
        built = "[timeline]\n" + raw
        result = audit_adv(raw, raw, built, "adv.txt", [])
        self.assertEqual({i["code"] for i in result["blocking"]}, {"command_mismatch", "line_count_mismatch"})
        self.assertEqual(next(i for i in result["issues"] if i["code"] == "unknown_command")["classification"], "official")

    def test_missing_nested_non_text_parameters_are_not_sent_for_retranslation(self):
        raw = "[choicegroup choices=[choice text=あ hideMessage=true]]"
        new = "[choicegroup choices=[choice text=甲]]"
        items = [{"line": 1, "field": "text[0]", "jp": "あ", "cn": "甲", "fresh": True, "uid": "choice"}]
        issues = audit_adv(raw, raw, new, "adv.txt", items)["blocking"]
        self.assertEqual([(i["code"], i["uid"]) for i in issues], [("non_text_param_modified", "")])

    def test_cli_requires_explicit_gate_and_handles_missing_source(self):
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            root = Path(temp)
            raw, trusted, built, report = (root / n for n in ("raw.txt", "old.txt", "adv.txt", "report.json"))
            raw.write_text("[unknown]\n[message text={0}テスト]", encoding="utf-8")
            trusted.write_text("[unknown]\n[message text=旧]", encoding="utf-8")
            built.write_text(trusted.read_text(encoding="utf-8"), encoding="utf-8")
            args = [str(built), "--source", str(raw), "--json", str(report)]
            self.assertEqual(main(args), 1)
            args.append("--regressions-only")
            self.assertEqual(main(args), 1)
            args.extend(["--baseline", str(trusted)])
            self.assertEqual(main(args), 0)
            file = json.loads(report.read_text(encoding="utf-8"))["files"][0]
            self.assertEqual({i["classification"] for i in file["issues"]}, {"official", "inherited"})
            raw.unlink()
            self.assertEqual(main(args), 1)
            self.assertEqual(json.loads(report.read_text(encoding="utf-8"))["files"][0]["issues"][0]["code"], "source_not_found")
