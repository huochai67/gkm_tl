"""Single-writer translation state. File boundaries are also the unit of cache invalidation."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath
from uuid import uuid4

from lib.text_utils import uid_label

_SCHEMA = """
CREATE TABLE metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE inputs (path TEXT PRIMARY KEY, stamp TEXT NOT NULL, digest TEXT NOT NULL);
CREATE TABLE files (
    path TEXT PRIMARY KEY, category TEXT NOT NULL, fingerprint TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE segments (
    id TEXT PRIMARY KEY, path TEXT NOT NULL REFERENCES files ON DELETE CASCADE,
    source_hash TEXT NOT NULL, jp TEXT NOT NULL, status TEXT NOT NULL, payload TEXT NOT NULL,
    cn TEXT, origin TEXT NOT NULL, review TEXT
);
CREATE INDEX by_file ON segments(path);
CREATE INDEX pending ON segments(path) WHERE cn IS NULL;
CREATE INDEX memory ON segments(jp) WHERE cn IS NOT NULL;
CREATE INDEX reviews ON segments(path) WHERE review IS NOT NULL;
CREATE TABLE artifacts (
    path TEXT PRIMARY KEY, build_key TEXT NOT NULL, stamp TEXT NOT NULL,
    digest TEXT NOT NULL, validation TEXT NOT NULL
);
CREATE TABLE audits (
    path TEXT PRIMARY KEY, summary TEXT NOT NULL, issues TEXT NOT NULL, blocked INTEGER NOT NULL
);
CREATE TABLE runs (id INTEGER PRIMARY KEY, started TEXT DEFAULT CURRENT_TIMESTAMP,
                   outcome TEXT NOT NULL, metrics TEXT NOT NULL);
PRAGMA user_version=1;
"""


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def digest(*parts) -> str:
    return hashlib.blake2b(encode(parts).encode(), digest_size=16).hexdigest()


def stamp(path: Path) -> str:
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_ino}"


def file_hash(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def output_key(item: dict) -> str:
    category = item['category']
    name = item['file']
    if category == 'resource':
        name = f'local-files/resource/{name}'
    elif category == 'master':
        name = f'local-files/masterTrans/{name}'
    elif category == 'localization':
        name = 'local-files/localization.json'
    if not name.startswith('local-files/') or '..' in PurePosixPath(name).parts or '\\' in name:
        raise ValueError(f'Invalid plugin path: {name!r}')
    return name


def _pair(old: list[dict], items: list[dict]) -> dict[str, dict]:
    if not old or not items:
        return {}
    if items[0]['category'] != 'resource':
        return {it['uid']: it for it in old}

    # Do not let repeated name fields anchor dialogue after insertions or deletions.
    def signature(it):
        return it.get('command'), it['field'], it.get('speaker'), it['jp']

    before = [it for it in old if it['field'] != 'name']
    after = [it for it in items if it['field'] != 'name']
    matcher = SequenceMatcher(None, list(map(signature, before)), list(map(signature, after)), autojunk=False)
    pairs = {}
    names = {it['line']: it for it in old if it['field'] == 'name'}
    current_names = {it['line']: it for it in items if it['field'] == 'name'}
    for tag, i, end, j, stop in matcher.get_opcodes():
        if tag == 'equal' or (tag == 'replace' and end-i == stop-j):
            for prior, now in zip(before[i:end], after[j:stop]):
                if signature(prior)[:3] == signature(now)[:3]:
                    pairs[now['uid']] = prior
                    if prior['line'] in names and now['line'] in current_names:
                        pairs[current_names[now['line']]['uid']] = names[prior['line']]
    return pairs


class State:
    def __init__(self, cache_dir: Path):
        cache_dir.mkdir(parents=True, exist_ok=True)
        self.root = cache_dir
        self._invalidated = False
        self.db = sqlite3.connect(cache_dir / 'state.db', timeout=30)
        self.db.row_factory = sqlite3.Row

    def __enter__(self):
        try:
            self.db.execute('PRAGMA foreign_keys=ON')
            self.db.execute('PRAGMA journal_mode=WAL')
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            if version == 0:
                self.db.executescript('BEGIN IMMEDIATE;\n' + _SCHEMA)
                self._import_legacy()
                self.commit()
            elif version != 1:
                raise RuntimeError(f'Unsupported translation database version: {version}')
            return self
        except BaseException:
            self.db.close()
            raise

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.commit()
        finally:
            self.db.close()

    def commit(self):
        self.db.commit()

    def get(self, name: str, default=None):
        row = self.db.execute('SELECT value FROM metadata WHERE name=?', (name,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, name: str, value):
        self.db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)', (name, encode(value)))

    def input_hash(self, path: Path, hint: str = '') -> str:
        """Read content only on a stat or upstream fingerprint change."""
        key = str(path)
        current = stamp(path) + ':' + hint
        row = self.db.execute('SELECT digest FROM inputs WHERE path=? AND stamp=?', (key, current)).fetchone()
        if row:
            return row[0]
        value = file_hash(path)
        self.db.execute('INSERT OR REPLACE INTO inputs VALUES (?,?,?)', (key, current, value))
        return value

    def pending_files(self) -> list[str]:
        return [row[0] for row in self.db.execute('SELECT DISTINCT path FROM segments WHERE cn IS NULL ORDER BY path')]

    def require_coverage(self, config):
        """Only explicitly authorized, source-bound exceptions may remain untranslated."""
        approvals = self.get('fallbacks', {})
        pending = self.db.execute('SELECT id,source_hash FROM segments WHERE cn IS NULL')
        allowed = {}
        for sid, source in pending:
            if approvals.get(sid, {}).get('source_hash') != source:
                raise RuntimeError('Pending translations; run stages.translate before build')
            allowed[sid] = approvals[sid]
        if len(allowed) > config.get('llm', {}).get('max_fallback_items', 0):
            raise RuntimeError('Pending translations exceed the configured fallback limit')
        return allowed

    @staticmethod
    def unpack(row) -> dict:
        item = json.loads(row['payload'])
        item.update(jp=row['jp'], segment_id=row['id'], source_hash=row['source_hash'],
                    status=row['status'], cn=row['cn'], origin=row['origin'],
                    fresh=row['origin'] in ('machine', 'memory', 'locked', 'reviewed'))
        if row['review']:
            item['review'] = row['review']
        return item

    def items(self, key: str) -> list[dict]:
        return [self.unpack(row) for row in self.db.execute(
            'SELECT * FROM segments WHERE path=? ORDER BY rowid', (key,))]

    def replace(self, path: str, category: str, fingerprint: str, items: list[dict], *,
                previous: list[dict] | None = None, imported: bool = False):
        old = self.items(path) if previous is None else previous
        paired = _pair(old, items)
        self.db.execute('''INSERT INTO files(path,category,fingerprint) VALUES (?,?,?)
            ON CONFLICT(path) DO UPDATE SET fingerprint=excluded.fingerprint, revision=revision+1''',
            (path, category, fingerprint))
        self.db.execute('DELETE FROM segments WHERE path=?', (path,))

        def rows():
            for item in items:
                uid = item['uid']
                prior = paired.get(uid)
                sid = prior['segment_id'] if prior else uuid4().hex
                jp = item['jp']
                source_hash = digest(jp, item.get('speaker'), item.get('command'))
                if 'description' in item:
                    source_hash = digest(source_hash, item['description'], item['slots'])
                status = item['status']
                existing = item.get('existing_cn', '')
                cn, origin, review = None, '', None
                if imported and item.get('cn') and status == 'new':
                    cn, origin = item['cn'], 'machine'
                if status == 'existing':
                    cn, origin = existing, item.get('origin') or 'upstream'
                if prior and prior['source_hash'] == source_hash:
                    # Never interpret our own temporary Nightly fallback as a new translation.
                    if prior.get('review') and prior['cn'] is None and origin == 'nightly':
                        status, cn, origin = prior['status'], None, ''
                        existing = prior.get('existing_cn', '')
                        item['old_jp'] = prior.get('old_jp')
                    if prior['cn'] is None and status != 'existing':
                        review = prior.get('review')
                    if prior['origin'] == 'reviewed' or (status != 'existing' and prior['fresh']):
                        cn, origin = prior['cn'], prior['origin']
                        review = prior.get('review')
                    elif status == 'new' and prior['status'] == 'changed' and prior.get('existing_cn'):
                        existing, status = prior['existing_cn'], 'changed'
                        item['old_jp'] = prior.get('old_jp')
                elif prior and prior['cn'] and status == 'new' and category != 'resource' and 'description' not in item:
                    # Keyed data can deliberately keep the old translation for review.
                    # Never attach an old ADV translation to a new line by location alone.
                    existing, status = prior['cn'], 'changed'
                if status == 'changed' and prior:
                    item.setdefault('old_jp', prior['jp'])
                item['existing_cn'] = existing
                if imported:
                    item['hash'] = uid_label(uid)
                payload = {k: v for k, v in item.items() if k not in ('jp', 'cn', 'status', 'origin')}
                yield sid, path, source_hash, jp, status, encode(payload), cn, origin, review
        self.db.executemany('INSERT INTO segments VALUES (?,?,?,?,?,?,?,?,?)', rows())

    def accept(self, item: dict, cn: str, origin: str):
        if not self._invalidated:
            self.set('ready', False)
            self._invalidated = True
        cur = self.db.execute('''UPDATE segments SET cn=?, origin=?, review=NULL
            WHERE id=? AND source_hash=?''', (cn, origin, item['segment_id'], item['source_hash']))
        if not cur.rowcount:
            raise RuntimeError(f"Stale translation: {item['uid']}")
        self.db.execute('UPDATE files SET revision=revision+1 WHERE path=?', (output_key(item),))

    def flag_outliers(self, items: list[dict]):
        """Flag unusual machine output for humans; heuristics never reject a valid script."""
        local = defaultdict(set)
        for item in items:
            if item['origin'] in ('machine', 'memory') and len(item['jp']) >= 8:
                local[item['cn']].add(item['jp'])
        for item in items:
            if item['origin'] not in ('machine', 'memory') or item.get('review'):
                continue
            if len(item['cn']) > max(60, 3 * len(item['jp'])):
                self.review(item, '译文长度异常，请检查是否夹带解释')
            elif len(local.get(item['cn'], ())) >= 3:
                self.review(item, '多条不同原文使用相同译文，请检查')

    def review(self, item: dict, reason: str):
        self.db.execute('UPDATE segments SET review=? WHERE id=? AND source_hash=?',
                        (reason, item['segment_id'], item['source_hash']))

    def description_refs(self, item: dict) -> list[str]:
        """Look up linked cards and label names by both target ID and exact Japanese text."""
        refs = {}
        for idx in item['slots']:
            node = item['description'][idx]
            target = node.get('targetId')
            if not target:
                continue
            jp = node['text']
            rows = self.db.execute('''SELECT DISTINCT cn FROM segments WHERE jp=? AND cn IS NOT NULL
                AND review IS NULL AND origin <> 'kept' AND json_extract(payload,'$.field')='name'
                AND json_extract(payload,'$.record_id')=? LIMIT 2''', (jp, target)).fetchall()
            if len(rows) == 1:
                refs[jp] = rows[0][0]
        return [f'{jp} → {cn}' for jp, cn in refs.items()]

    def memory(self, item: dict, limit: int = 8) -> list[dict]:
        """Bounded, indexed exact and shared-prefix lookup. Only decided pairs are eligible."""
        jp = item['jp']
        query = '''SELECT * FROM segments WHERE cn IS NOT NULL AND cn <> '' AND jp <> cn
                   AND review IS NULL AND origin NOT IN ('kept','nightly') AND '''
        rows = self.db.execute(query + 'jp=? LIMIT ?', (jp, limit + 1)).fetchall()
        if len(rows) < limit and len(jp) >= 3:
            prefix = jp[:3]
            rows.extend(self.db.execute(query + 'jp>=? AND jp<? AND jp<>? LIMIT ?',
                        (prefix, prefix + '\U0010ffff', jp, limit-len(rows))))
        return [self.unpack(row) for row in rows]

    def _import_legacy(self):
        """One-time, read-only import. UID-only checkpoints have no proof of source identity."""
        translated = self.root / 'translated.json'
        extract = self.root / 'extract.json'
        if not translated.exists() and not extract.exists():
            return
        # The extraction may be from an interrupted newer run. Never bind a translation
        # to its rows without comparing the Japanese source as well as the UID.
        newer = (translated.exists() and extract.exists() and
                 extract.stat().st_mtime_ns > translated.stat().st_mtime_ns)
        prior = {}
        if newer:
            for item in json.loads(translated.read_text(encoding='utf-8')):
                if item.get('cn') and item.get('jp'):
                    prior[(item['uid'], item['jp'], item.get('speaker'))] = item['cn']
        grouped = defaultdict(list)
        source = extract if newer or not translated.exists() else translated
        for item in json.loads(source.read_text(encoding='utf-8')):
            if not all(k in item for k in ('jp', 'uid', 'category', 'file', 'field', 'status')):
                raise ValueError('Incomplete legacy translation row; cannot determine source identity')
            if newer:
                item['cn'] = prior.get((item['uid'], item['jp'], item.get('speaker')))
            grouped[output_key(item)].append(item)
        for key, items in grouped.items():
            self.replace(key, items[0]['category'], 'legacy', items, previous=[], imported=True)
        if any((self.root / f'translate_checkpoint.{suffix}').exists() for suffix in ('json', 'jsonl')):
            print('Legacy checkpoint has no source fingerprints; preserving file, not reusing UID-only entries.')
