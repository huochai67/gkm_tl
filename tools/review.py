"""Review queued translations from the terminal without rewriting source or overlay files."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib.config import get_cache_dir, load_config, resolve_paths
from lib.state import State
from tools.export_pending import apply_reviews


def display(value: str) -> str:
    # Keep each source, diagnostic or proposed translation on one terminal line.
    return json.dumps(value, ensure_ascii=False)[1:-1]


def main():
    cache = get_cache_dir(resolve_paths(load_config()))
    with State(cache) as state:
        last = state.db.execute('SELECT * FROM runs ORDER BY id DESC LIMIT 1').fetchone()
        if last:
            print(f"上次运行 {last['started']} UTC · {last['outcome']}")
            print(json.dumps(json.loads(last['metrics']), ensure_ascii=False, indent=2))
        queue = [r[0] for r in state.db.execute(
            'SELECT id FROM segments WHERE review IS NOT NULL ORDER BY path,rowid')]
        print(f'待审 {len(queue)} 条。输入译文并回车保存，留空跳过，:q 退出。')
        for index, sid in enumerate(queue, 1):
            row = state.db.execute('SELECT * FROM segments WHERE id=?', (sid,)).fetchone()
            item = state.unpack(row)
            print(f"\n[{index}/{len(queue)}] {display(item['uid'])} · {display(item.get('speaker', ''))}")
            print('原因:', display(item['review']))
            if item.get('old_jp'):
                print('旧文:', display(item['old_jp']))
            print('原文:', display(item['jp']))
            print('译文:', display(item['cn'] or item.get('existing_cn', '')))
            while True:
                try:
                    proposed = input('修订> ')
                except EOFError:
                    return
                if proposed == ':q':
                    return
                if not proposed:
                    break
                try:
                    apply_reviews(state, [dict(item, cn=proposed)])
                except ValueError as exc:
                    print('未保存:', display(str(exc)))
                    continue
                state.commit()
                print('已保存。请重新构建并验收。')
                break


if __name__ == '__main__':
    main()
