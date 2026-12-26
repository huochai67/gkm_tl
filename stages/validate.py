"""Differential ADV validation, repair and publication gate."""
from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.config import get_cache_dir, load_config, resolve_paths
from lib.parser_resource import render_line
from lib.quality import audit_adv
from lib.state import State, digest, encode, file_hash, stamp


def rules_version() -> str:
    lib = Path(__file__).resolve().parents[1] / 'lib'
    return digest(*(file_hash(lib / f'{name}.py') for name in ('quality', 'script_checker', 'text_utils')))


def render(source: str, filename: str, items: list[dict], *, check: bool = True):
    lines = source.split('\n')
    grouped = defaultdict(list)
    for item in items:
        grouped[item['line']].append(item)
    baseline = list(lines) if check else None
    for line_no, group in grouped.items():
        if not 1 <= line_no <= len(lines):
            raise RuntimeError(f'{filename}:{line_no}: source changed since extraction')
        idx = line_no - 1
        raw = lines[idx]
        lines[idx] = render_line(raw, group)
        if check:
            baseline[idx] = (render_line(raw, group, baseline=True)
                             if any(i.get('fresh') for i in group) else lines[idx])
    built = '\n'.join(lines)
    return built, audit_adv(source, '\n'.join(baseline), built, filename, items) if check else None


def record(state, key, audit):
    # An earlier failed attempt is never an accepted baseline. Keep historical
    # diagnostics separate from the official-vs-overlay comparison.
    prior = state.db.execute('SELECT issues FROM audits WHERE path=? AND blocked=0', (key,)).fetchone()
    old = Counter(issue['fingerprint'] for issue in json.loads(prior[0])
                  if issue['classification'] != 'resolved') if prior else Counter()
    for issue in audit['issues']:
        fingerprint = issue['fingerprint']
        issue['recurring'] = old[fingerprint] > 0
        if issue['recurring']:
            old[fingerprint] -= 1
    audit['summary']['historical_resolved'] = sum(old.values())
    state.db.execute('INSERT OR REPLACE INTO audits VALUES (?,?,?,?)',
                     (key, encode(audit['summary']), encode(audit['issues']), len(audit['blocking'])))


def failure(filename, blocking):
    details = '; '.join(f"{filename}:{i['line']} ({i['code']}) {i['message']}" for i in blocking[:5])
    return RuntimeError(f'Built ADV script failed validation ({len(blocking)} regression(s)): {details}')


def validated_resource(state: State, cfg, key, source, items, backend=None):
    """Only send attributable machine-written fields to the model, never official errors."""
    filename = Path(key).name
    attempts = int(cfg.get('validation', {}).get('repair_attempts', 1))
    if not 0 <= attempts <= 3:
        raise ValueError('validation.repair_attempts must be between 0 and 3')
    candidates = {it['uid']: it for it in items if it['origin'] in ('machine', 'memory')}
    for turn in range(attempts + 1):
        built, audit = render(source, filename, items)
        blocking = audit['blocking']
        record(state, key, audit)
        if not blocking:
            return built, turn
        failed = {}
        for issue in blocking:
            uid = issue.get('uid')
            if uid in candidates:
                failed[uid] = f"{issue['code']}: {issue['message']}"
                state.review(candidates[uid], failed[uid])
        state.commit()  # Preserve the diagnosis on API failure, not just on exhausted retries.
        if turn == attempts or not failed or any(i.get('uid') not in failed for i in blocking):
            break
        from stages.translate import repair_items
        fixed = repair_items(cfg, [candidates[uid] for uid in failed], failed, backend=backend)
        if not fixed:
            break
        for uid, cn in fixed.items():
            item = candidates[uid]
            state.accept(item, cn, 'machine')
            item.update(cn=cn, origin='machine')
    raise failure(filename, blocking)


def report(state: State) -> dict:
    """Keep CI output bounded even for a release containing thousands of official errors."""
    counts = Counter()
    samples = []
    for row in state.db.execute('SELECT summary FROM audits'):
        counts.update(json.loads(row[0]))
    for path, issues in state.db.execute('SELECT path,issues FROM audits WHERE blocked>0 LIMIT 50'):
        samples.extend(dict(issue, path=path) for issue in json.loads(issues) if issue['blocking'])
        if len(samples) >= 50:
            break
    reviews = state.db.execute('SELECT count(*) FROM segments WHERE review IS NOT NULL').fetchone()[0]
    result = {'summary': dict(counts), 'review_count': reviews, 'blocking_examples': samples[:50]}
    dest = state.root / 'reports' / 'quality.json'
    dest.parent.mkdir(exist_ok=True)
    dest.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'ADV: {dict(counts)}, review: {reviews}', flush=True)
    return result


def check_release(state, root, config):
    if not state.get('ready'):
        raise RuntimeError('Incomplete build: finish translation and build before packaging')
    state.require_coverage(config)
    if state.db.execute('SELECT 1 FROM audits WHERE blocked>0 LIMIT 1').fetchone():
        raise RuntimeError('Unresolved ADV regressions; see reports/quality.json')
    if (root / 'version.txt').read_text(encoding='utf-8') != state.get('version'):
        raise RuntimeError('Build version changed after validation')
    rules = rules_version()
    for row in state.db.execute('''SELECT path,stamp,digest,validation, audits.path IS NOT NULL AS checked
                                   FROM artifacts LEFT JOIN audits USING(path)'''):
        path = root / row['path']
        if not path.is_file() or (stamp(path) != row['stamp'] and file_hash(path) != row['digest']):
            raise RuntimeError(f'Missing or modified build artifact: {path}')
        if row['path'].startswith('local-files/resource/adv_') and path.suffix == '.txt':
            if not row['checked'] or row['validation'] != rules:
                raise RuntimeError(f'Missing or outdated validation: {path}; rerun build')


def run(config=None, paths=None):
    cfg = config if config is not None else load_config()
    paths = paths if paths is not None else resolve_paths(cfg)
    with State(get_cache_dir(paths)) as state:
        result = report(state)
        check_release(state, paths['output'] / 'GakumasTranslationData', cfg)
        return result


if __name__ == '__main__':
    run()
