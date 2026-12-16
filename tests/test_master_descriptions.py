import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path

from lib.master import CACHE_NAME, _SCHEMA
from lib.parser_master import extract_master_table, validate_descriptions
from lib.quality import validate_translation
from lib.state import State
from lib.text_utils import uid_label
from stages import build, extract, package, translate


def node(text, target=''):
    return {'produceDescriptionType': 'Label' if target else 'Plain', 'targetId': target, 'text': text}


class MasterDescriptions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = {k: root / k for k in ('server_cache', 'cache_dir', 'mod_cache', 'nightly_mod_cache', 'output')}
        self.master = self.paths['server_cache'] / 'master'
        self.master.mkdir(parents=True)
        self.rel = 'local-files/masterTrans/'
        self.mod = self.paths['mod_cache'] / self.rel
        self.mod.mkdir(parents=True)
        self.fallback = self.paths['nightly_mod_cache'] / self.rel
        self.fallback.mkdir(parents=True)

    def table(self, name, records, data=None, keys=('id',)):
        # JSON documents are also valid legacy YAML inputs.
        (self.master / f'{name}.yaml').write_text(json.dumps(records, ensure_ascii=False))
        if data is not None:
            (self.mod / f'{name}.json').write_text(json.dumps({'rules': {'primaryKeys': keys}, 'data': data}))
        return extract_master_table(self.master, name, self.mod, self.fallback, {})

    def test_new_drink_group_preserves_structure_and_numeric_slots_through_zip(self):
        uid = 'master:ProduceDrink:pdrink_01-1-012:produceDescriptions'
        source = [dict(node('適応力α', 'card'), originProduceExamEffectId='runtime'), node('を'),
                  node('山札のランダムな位置', 'deck'), node('に<nobr>2枚</nobr>'), node('生成', 'create')]
        self.table('ProduceDrink', [{'id': 'pdrink_01-1-012', 'name': 'アップルラテ', 'produceDescriptions': source}],
                   [{'id': 'old', 'name': '已有'}], ['id', 'produceDescriptions.produceDescriptionType', 'produceDescriptions.targetId'])
        self.table('ProduceCard', [{'id': 'card', 'name': '適応力α'}], [{'id': 'card', 'name': '适应力α'}])
        extract.run({}, self.paths)
        prompts = []
        replies = {uid: '适应力α¦在¦牌堆的随机位置¦生成<nobr>2张</nobr>¦卡牌',
                   'master:ProduceDrink:pdrink_01-1-012:name': '苹果拿铁'}

        class Backend:
            def translate(self, prompt):
                prompts.append(prompt)
                return json.dumps({'translations': [{'id': uid_label(k), 'translation': v} for k, v in replies.items()
                                                    if f'[{uid_label(k)}]' in prompt]})

        translate.run({}, self.paths, backend=Backend())
        self.assertIn('適応力αを山札のランダムな位置に<nobr>2枚</nobr>生成', prompts[-1])
        self.assertIn('適応力α → 适应力α', prompts[-1])
        build.run({}, self.paths)
        with zipfile.ZipFile(package.run({}, self.paths)) as archive:
            drink = json.loads(archive.read(self.rel + 'ProduceDrink.json'))['data'][-1]
        self.assertEqual(drink['name'], '苹果拿铁')
        self.assertEqual([n['targetId'] for n in drink['produceDescriptions']], ['card', '', 'deck', '', 'create'])
        self.assertEqual([n['text'] for n in drink['produceDescriptions']], replies[uid].split('¦'))
        self.assertNotIn('originProduceExamEffectId', drink['produceDescriptions'][0])

    def test_old_sqlite_catalog_with_only_nested_text_and_no_overlay(self):
        record = {'type': 'move', 'customizeProduceDescriptions': [node('移動'), node(''), node('3')]}
        db = sqlite3.connect(self.master / CACHE_NAME)
        with db:
            db.executescript(_SCHEMA)
            db.execute('PRAGMA user_version=0')
            db.execute("INSERT INTO catalog VALUES ('Moves','hash',0)")
            db.execute("INSERT INTO records VALUES ('Moves',0,?)", (json.dumps(record, ensure_ascii=False),))
        db.close()
        extract.run({}, self.paths)
        with State(self.paths['cache_dir']) as state:
            item, = state.items(self.rel + 'Moves.json')
            state.accept(item, '移动', 'reviewed')
        path = build.run({}, self.paths) / self.rel / 'Moves.json'
        overlay = json.loads(path.read_text())
        self.assertEqual(overlay['rules']['primaryKeys'], ['type', 'customizeProduceDescriptions.produceDescriptionType',
                                                           'customizeProduceDescriptions.targetId'])
        self.assertEqual(overlay['data'], [{'type': 'move', 'customizeProduceDescriptions': [node('移动'), node(''), node('3')]}])
        overlay['data'][0]['customizeProduceDescriptions'].pop()
        with self.assertRaisesRegex(RuntimeError, 'misaligned'):
            validate_descriptions(self.master, 'Moves', overlay, ['type'])

    def test_composite_keys_preserve_manual_nodes_and_fill_missing_part_from_nightly(self):
        field = 'examMissionProduceDescriptions'
        rows = [{'id': 'x', 'level': n, field: [node('手札', 'hand'), node(''), node('生成', 'make')]} for n in (1, 2)]
        base = [{'id': 'x', 'level': 2, field: [node('手牌', 'hand'), node('生成', 'make')]},
                {'id': 'x', 'level': 1, field: [node('手中', 'hand')]}]
        (self.fallback / 'Trigger.json').write_text(json.dumps({'data': [
            {'id': 'x', 'level': 1, field: [node('备用', 'hand'), node('创建', 'make')]}]}))
        self.table('Trigger', rows, base, ['id', 'level'])
        extract.run({}, self.paths)
        result = json.loads((build.run({}, self.paths) / self.rel / 'Trigger.json').read_text())
        self.assertEqual(result['data'][0][field], [node('手牌', 'hand'), node(''), node('生成', 'make')])
        self.assertEqual(result['data'][1][field], [node('手中', 'hand'), node(''), node('创建', 'make')])
        self.assertIn(field + '.targetId', result['rules']['primaryKeys'])

    def test_group_constraints_and_changed_context_invalidate_cached_translation(self):
        record = {'id': 'x', 'produceDescriptions': [node('を'), node('3'), node('に<nobr>2枚</nobr>')]}
        item, = self.table('Effect', [record])
        self.assertIsNone(validate_translation(item, '¦中<nobr>2张</nobr>'))
        for invalid in ('中<nobr>2张</nobr>', '¦中<nobr>3张</nobr>', '¦中2张', '¦に<nobr>2枚</nobr>'):
            self.assertIsNotNone(validate_translation(item, invalid))
        extract.run({}, self.paths)
        with State(self.paths['cache_dir']) as state:
            item, = state.items(self.rel + 'Effect.json')
            state.accept(item, '¦中<nobr>2张</nobr>', 'machine')
        record['produceDescriptions'][1]['text'] = '4'
        self.table('Effect', [record])
        extract.run({}, self.paths)
        with State(self.paths['cache_dir']) as state:
            new, = state.items(self.rel + 'Effect.json')
            self.assertIsNone(new['cn'])
            self.assertNotEqual(new['source_hash'], item['source_hash'])

    def test_real_line_breaks_recovered_only_in_corresponding_description_slots(self):
        group, = self.table('RefinePark', [{'id': 'r', 'produceDescriptions': [
            node('付与\n変更：'), node('に変更'), node('\n効果追加：'),
        ]}])
        decoded = translate.normalize_newline_form(group, r'赋予\n变更：¦变更¦\n追加效果：')
        self.assertEqual(decoded, '赋予\n变更：¦变更¦\n追加效果：')
        self.assertIsNone(validate_translation(group, decoded))
        misplaced = translate.normalize_newline_form(group, r'赋予\n变更：¦变更\n¦追加效果：')
        self.assertIsNotNone(validate_translation(group, misplaced))
        missing = translate.normalize_newline_form(group, r'赋予变更：¦变更¦\n追加效果：')
        self.assertIsNotNone(validate_translation(group, missing))

    def test_preserve_complete_manual_translation_but_update_stale_numeric_node(self):
        field = 'produceDescriptions'
        raw = [{'id': 'x', field: [node('手札'), node('を'), node('35')]}]
        old = [{'id': 'x', field: [node('手牌'), node(''), node('30')]}]
        self.table('Items', raw, old)
        extract.run({}, self.paths)
        result = json.loads((build.run({}, self.paths) / self.rel / 'Items.json').read_text())
        self.assertEqual(result['data'][0][field], [node('手牌'), node(''), node('35')])
