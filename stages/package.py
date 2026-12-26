"""Publish only validated, indexed files; an unchanged payload needs no recompression."""
from __future__ import annotations

import os
import sys
import zipfile
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.config import get_cache_dir, load_config, resolve_paths
from lib.state import State, digest, file_hash, stamp
from stages.download import save_completed_manifest
from stages.validate import check_release


def create_package(source: Path, destination: Path, files: list[str] | None = None) -> int:
    if files is None:
        files = sorted(p.relative_to(source).as_posix() for p in source.rglob('*') if p.is_file())
    # The plugin detects translation archives by the explicit local-files/ directory entry.
    directories = {'local-files', 'local-files/resource'}
    for name in files:
        directories.update(p.as_posix() for p in Path(name).parents if p != Path('.'))
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_name(destination.name + '.tmp')
    try:
        with zipfile.ZipFile(tmp, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for directory in sorted(directories):
                archive.writestr(directory + '/', b'')
            for name in files:
                archive.write(source / name, name)
        os.replace(tmp, destination)
    finally:
        tmp.unlink(missing_ok=True)
    return len(files)


def run(config: dict | None = None, paths: dict[str, Path] | None = None) -> Path:
    cfg = config if config is not None else load_config()
    paths = paths if paths is not None else resolve_paths(cfg)
    cache = get_cache_dir(paths)
    root = paths['output'] / 'GakumasTranslationData'
    destination = paths['output'] / 'GakumasTranslationData.zip'
    with State(cache) as state:
        check_release(state, root, cfg)
        key = digest(state.get('content'), file_hash(root / 'version.txt'))
        reuse = (state.get('package') == key and destination.is_file() and
                 (stamp(destination) == state.get('archive_stamp') or file_hash(destination) == state.get('archive_hash')))
        if not reuse:
            files = [r[0] for r in state.db.execute('SELECT path FROM artifacts ORDER BY path')]
            create_package(root, destination, files + ['version.txt'])
            state.set('archive_hash', file_hash(destination))
            state.set('package', key)
        state.set('archive_stamp', stamp(destination))
        state.set('packaged', not reuse)
    save_completed_manifest(cache)
    print(f"{'Reused' if reuse else 'Created'} {destination}", flush=True)
    return destination


if __name__ == '__main__':
    run()
