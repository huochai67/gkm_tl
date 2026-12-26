"""Incremental pipeline. A translation no-op does not imply a build no-op."""
from __future__ import annotations

import argparse
import json
import sys
from time import perf_counter

from lib.config import get_cache_dir, load_config, resolve_paths
from lib.state import State, encode
from stages import build, download, extract, package, translate


def run_pipeline(config: dict | None = None, *, offline: bool = False, backend=None) -> int:
    cfg = config if config is not None else load_config()
    paths = resolve_paths(cfg)
    cache = get_cache_dir(paths)
    reports = cache / 'reports'
    reports.mkdir(parents=True, exist_ok=True)
    metrics = {'seconds': {}}
    outcome = 'failed'
    for filename in ('run.json', 'translation_failures.json', 'quality.json'):
        (reports / filename).unlink(missing_ok=True)

    def stage(name, action, **options):
        print(f'\nStage: {name}', flush=True)
        start = perf_counter()
        try:
            return action(cfg, paths, **options)
        finally:
            metrics['seconds'][name] = round(perf_counter() - start, 3)

    if offline and not (paths['server_cache'] / 'res_raw').is_dir():
        raise FileNotFoundError('Offline mode requires synchronized server inputs')
    with State(cache) as state:
        state.set('ready', False)
        state.set('translation_metrics', {})
        run_id = state.db.execute("INSERT INTO runs(outcome,metrics) VALUES ('running','{}')").lastrowid
    try:
        if not offline:
            stage('sync', download.run, require_assets=True)
        metrics['files'] = stage('extract', extract.run).counts()
        metrics['translation'] = stage('translate', translate.run, backend=backend)
        stage('build', build.run, backend=backend)
        stage('validate_package', package.run)
        with State(cache) as state:
            metrics['build'] = state.get('build')
            metrics['packaged'] = state.get('packaged')
            metrics['archive_sha256'] = state.get('archive_hash')
        outcome = 'success'
    finally:
        metrics['outcome'] = outcome
        with State(cache) as state:
            metrics.setdefault('translation', state.get('translation_metrics'))
            metrics['review_count'] = state.db.execute(
                'SELECT count(*) FROM segments WHERE review IS NOT NULL').fetchone()[0]
            state.db.execute('UPDATE runs SET outcome=?, metrics=? WHERE id=?', (outcome, encode(metrics), run_id))
        (reports / 'run.json').write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding='utf-8')
        print(encode(metrics), flush=True)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cached-sources', action='store_true', help='Skip synchronization (LLM calls still enabled)')
    args = parser.parse_args()
    try:
        run_pipeline(offline=args.cached_sources)
    except Exception as exc:
        print(f'Pipeline aborted: {exc}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
