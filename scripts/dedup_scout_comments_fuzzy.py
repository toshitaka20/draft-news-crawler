"""
scout_comments の既存データを整える一回限りの移行（2026-12-11）。

1. 球団名をサイトのキーへそろえる（パドレス→padres、ソフトバンク→hawks、セ・リーグ球団→other など）
2. AIが「コメントなし」を行として返した記者の選手紹介文を消す
3. 同じ選手の、言い回し違いの同じ発言（別の新聞・全文と一部）を1件にまとめる
   - 判定: utils.comment_covered_by（短い方の2文字組の8割以上が長い方に含まれる）
   - 残すのは長い方（同じ長さなら先に入った方）。球団がはっきり違う発言は別物として残す

既定は dry-run。--apply で実行し、変更前の行を --backup のJSONに保存する。
  PYTHONPATH=. venv/bin/python3 scripts/dedup_scout_comments_fuzzy.py
  PYTHONPATH=. venv/bin/python3 scripts/dedup_scout_comments_fuzzy.py --apply --backup backups/scout_comments_20261211.json
"""
import argparse
import json
import os
from collections import defaultdict

from database.supabase_client import _init_supabase_client
from utils import comment_covered_by, loose_comment_key, normalize_scout_team

PAGE = 1000
COLUMNS = 'id,player_id,player_candidate_id,player_name,team_name,scout_name,comment,published_at,source_url,created_at'


def fetch_all(sb):
    rows, start = [], 0
    while True:
        chunk = sb.table('scout_comments').select(COLUMNS).order('id').range(start, start + PAGE - 1).execute().data or []
        rows.extend(chunk)
        if len(chunk) < PAGE:
            return rows
        start += PAGE


def teams_compatible(a, b):
    ta, tb = normalize_scout_team(a.get('team_name')), normalize_scout_team(b.get('team_name'))
    return ta == tb or ta in ('other', 'MLB') or tb in ('other', 'MLB')


def plan(rows):
    garbage = [r for r in rows if 'コメントなし' in ((r.get('scout_name') or '').strip(), (r.get('team_name') or '').strip())]
    garbage_ids = {r['id'] for r in garbage}

    by_player = defaultdict(list)
    for r in rows:
        if r['id'] in garbage_ids:
            continue
        ref = r.get('player_id') or (r.get('player_candidate_id') and 'cand:' + r['player_candidate_id'])
        if ref:
            by_player[ref].append(r)

    dupes = []  # (消す行, 残す行)
    for group in by_player.values():
        group.sort(key=lambda r: (-len(loose_comment_key(r.get('comment'))), r.get('created_at') or ''))
        dropped = set()
        for i, short in enumerate(group):
            for keep in group[:i]:
                if keep['id'] in dropped:
                    continue
                if teams_compatible(short, keep) and comment_covered_by(short.get('comment'), keep.get('comment')):
                    dupes.append((short, keep))
                    dropped.add(short['id'])
                    break
    removed = garbage_ids | {d['id'] for d, _ in dupes}

    team_updates = []
    for r in rows:
        if r['id'] in removed:
            continue
        new_team = normalize_scout_team(r.get('team_name'))
        if new_team != (r.get('team_name') or ''):
            team_updates.append((r, new_team))
    return garbage, dupes, team_updates


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true', help='実際に更新・削除する（既定は dry-run）')
    ap.add_argument('--backup', help='--apply のとき、変更前の行を保存するJSONのパス')
    ap.add_argument('--show', type=int, default=10, help='dry-run で表示する重複の例の数')
    args = ap.parse_args()
    if args.apply and not args.backup:
        ap.error('--apply には --backup が必要です')

    ok, sb = _init_supabase_client()
    if sb is None:
        print('Supabase未接続')
        return

    rows = fetch_all(sb)
    garbage, dupes, team_updates = plan(rows)
    print(f"=== scout_comments の整理 [{'APPLY' if args.apply else 'DRY-RUN'}] ===")
    print(f'総数 {len(rows)} 件')
    print(f'1. 球団名をそろえる: {len(team_updates)} 件')
    print(f'2. コメントなしの行を消す: {len(garbage)} 件')
    print(f'3. 言い回し違いの重複を消す: {len(dupes)} 件')
    for short, keep in dupes[: args.show]:
        print('  消す :', (short.get('comment') or '')[:60])
        print('  残す :', (keep.get('comment') or '')[:60])

    if not args.apply:
        print('\n（dry-run。--apply --backup <path> で実行）')
        return

    os.makedirs(os.path.dirname(args.backup) or '.', exist_ok=True)
    with open(args.backup, 'w', encoding='utf-8') as f:
        json.dump({
            'deleted': garbage + [d for d, _ in dupes],
            'team_updated': [r for r, _ in team_updates],
        }, f, ensure_ascii=False, indent=1)
    print(f'変更前の行を保存: {args.backup}')

    delete_ids = [r['id'] for r in garbage] + [d['id'] for d, _ in dupes]
    for i in range(0, len(delete_ids), 100):
        sb.table('scout_comments').delete().in_('id', delete_ids[i:i + 100]).execute()
    by_team = defaultdict(list)
    for r, new_team in team_updates:
        by_team[new_team].append(r['id'])
    for new_team, ids in by_team.items():
        for i in range(0, len(ids), 100):
            sb.table('scout_comments').update({'team_name': new_team}).in_('id', ids[i:i + 100]).execute()
    print(f'削除 {len(delete_ids)} 件・球団名更新 {len(team_updates)} 件')


if __name__ == '__main__':
    main()
