"""Export pending decisions and review diagnostics; import source-bound manual corrections."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.config import get_cache_dir, load_config, resolve_paths
from lib.quality import validate_translation
from lib.state import State, encode


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--status', choices=('new', 'changed', 'review', 'issues', 'terms'))
    mode.add_argument('--apply', type=Path, help='Apply reviewed JSON containing segment_id, source_hash and cn')
    return parser.parse_args()


def export_items(items, status: str, output: Path) -> int:
    output.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with output.open('w', encoding='utf-8') as stream:
        stream.write('[\n')
        for item in items:
            if status in ('new', 'changed') and item['status'] != status:
                continue
            if count:
                stream.write(',\n')
            stream.write(encode(item))
            count += 1
        stream.write('\n]\n')
    return count


def selected(state, status):
    if status == 'issues':
        for row in state.db.execute('SELECT path,issues FROM audits ORDER BY path'):
            for issue in json.loads(row['issues']):
                yield dict(issue, path=row['path'])
    elif status == 'terms':
        # Repeated short names and labels are candidates, not automatic rules.
        for row in state.db.execute('''SELECT jp,cn,count(*) AS occurrences FROM segments
                WHERE origin IN ('upstream','reviewed') AND cn<>jp AND cn<>'' AND length(jp) BETWEEN 2 AND 20
                AND json_extract(payload,'$.field') IN ('name','label','title','content')
                GROUP BY jp,cn ORDER BY jp,occurrences DESC'''):
            yield dict(row)
    elif status == 'review':
        for row in state.db.execute('SELECT * FROM segments WHERE review IS NOT NULL'):
            yield state.unpack(row)
    else:
        for row in state.db.execute('SELECT * FROM segments WHERE status=? AND cn IS NULL', (status,)):
            yield state.unpack(row)


def apply_reviews(state: State, changes: list[dict]) -> int:
    seen = set()
    for entry in changes:
        sid, source_hash, cn = entry['segment_id'], entry['source_hash'], entry['cn']
        row = state.db.execute('SELECT * FROM segments WHERE id=? AND source_hash=?', (sid, source_hash)).fetchone()
        if row is None or sid in seen:
            raise ValueError(f'Stale or duplicate review: {sid}')
        seen.add(sid)
        item = state.unpack(row)
        reason = validate_translation(item, cn) if isinstance(cn, str) else 'Expected a string'
        if reason:
            raise ValueError(f"{item['uid']}: {reason}")
        state.accept(item, cn, 'reviewed')
    return len(seen)


def main():
    args = _parse_args()
    cache = get_cache_dir(resolve_paths(load_config()))
    with State(cache) as state:
        if args.apply:
            count = apply_reviews(state, json.loads(args.apply.read_text(encoding='utf-8')))
            print(f'Applied {count} reviewed translations. Rebuild and package to publish.')
            return
        for status in ((args.status,) if args.status else ('new', 'changed', 'review')):
            output = cache / f'{status}.json'
            count = export_items(selected(state, status), status, output)
            print(f'Exported {count} {status} items to {output}')


if __name__ == '__main__':
    main()
