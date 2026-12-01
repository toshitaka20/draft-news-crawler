"""一球速報から、登録選手の大会別成績（全国大会・高校・社会人・リーグ戦）を取り込む。

    PYTHONPATH=. venv/bin/python3 main_stats_ikkyu.py --dry-run --player 織田翔希
    PYTHONPATH=. venv/bin/python3 main_stats_ikkyu.py --dry-run --limit 30
    PYTHONPATH=. venv/bin/python3 main_stats_ikkyu.py                       # ドラフト今年以降の全選手を書き込み

- 選手と一球速報のページの対応は player_stat_links（source='ikkyu'）に保存し、次回からは検索しない。
  --relink で保存済みの対応を無視して検索し直す（rejected にした対応は使わない）。
- 同じ年・季節・大会（短い表記にそろえて比べる）の既存行は置き換える（置き換え前の行は
  output/stats_backup/ に保存）。locked の行と、連盟公式（big6 / tohto / shuto / kansai）の行は触らない。
- 1件ずつ1.5秒あけて取得するので、全選手（約1,200人）で1時間ほどかかる。
"""

import argparse
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Dict, List, Optional, Tuple

from database.player_matcher import kana_key, name_key
from database.supabase_client import _init_supabase_client
from stats_sync import ikkyu
from stats_sync.common import batting_row, pitching_row
from stats_sync.store import Change, StatsStore, _all_rows, apply_changes, is_noop, is_pitching_row, wants_batting

JST = timezone(timedelta(hours=9))
VALID_PERIODS = ('high_school', 'university', 'company', 'independent')


def load_players(store: StatsStore, min_draft_year: int, name: Optional[str]) -> List[Dict]:
    rows = _all_rows(lambda: store.sb.table('players')
                     .select('id,name,name_kana,team,category,position,career,draft_year').order('id'))
    out = []
    for p in rows:
        if name:
            if name_key(name) not in name_key(p['name']):
                continue
        elif (p.get('draft_year') or 0) < min_draft_year:
            continue
        out.append(p)
    return out


def link_players(store: StatsStore, players: List[Dict], relink: bool, dry_run: bool) -> Dict[str, List[str]]:
    """選手ID → 一球速報の playerId の一覧。保存済みの対応が無い選手は検索してつなぐ。"""
    links = store.load_links(ikkyu.SOURCE)
    by_player: Dict[str, List[str]] = {}
    rejected = set()
    for ext_key, row in links.items():
        if row['status'] == 'rejected':
            rejected.add((row['player_id'], ext_key))
        elif row['status'] == 'confirmed' and not relink:
            by_player.setdefault(row['player_id'], []).append(ext_key)

    new_rows = []
    now = datetime.now(timezone.utc).isoformat()
    searched = 0
    for p in players:
        if p['id'] in by_player:
            continue
        searched += 1
        try:
            results = ikkyu.search_players(p['name'])
        except Exception as e:  # 1人の失敗で止めない
            print(f'  ! 検索失敗 {p["name"]}: {e}')
            continue
        ok, unsure = ikkyu.pick_candidates(p, results)
        ok = [r for r in ok if (p['id'], str(r['playerId'])) not in rejected]
        if unsure:
            print(f'  ? 決めきれない: {p["name"]}（{p.get("team")}） 候補='
                  + '、'.join(f'{r["playerName"]}/{r["teamName"]}/{r["playerId"]}' for r in unsure))
        if not ok:
            continue
        by_player[p['id']] = [str(r['playerId']) for r in ok]
        for r in ok:
            new_rows.append({
                'player_id': p['id'], 'source': ikkyu.SOURCE, 'ext_key': str(r['playerId']),
                'ext_name': r.get('playerName'), 'team': r.get('teamName'), 'high_school': None,
                'status': 'confirmed', 'note': None, 'updated_at': now,
            })
    print(f'検索した選手: {searched}人 / 新しくつないだページ: {len(new_rows)}件')
    if new_rows and not dry_run and store.links_available:
        for i in range(0, len(new_rows), 200):
            store.sb.table('player_stat_links').upsert(new_rows[i:i + 200], on_conflict='source,ext_key').execute()
    return by_player


def old_key(row: Dict, player: Dict) -> Tuple[int, str, str, str]:
    period = row.get('period') if row.get('period') in VALID_PERIODS else player.get('category')
    tournament = ikkyu.stats_tournament(row.get('tournament') or '', period, row.get('year'))
    return (row.get('year'), row.get('season'), tournament,
            'pitching' if is_pitching_row(row) else 'batting')


def plan(store: StatsStore, players: List[Dict], pages: Dict[str, List[ikkyu.PlayerPage]]) -> Tuple[List[Change], Dict[str, int]]:
    ids = [p['id'] for p in players if pages.get(p['id'])]
    existing: Dict[str, List[Dict]] = {}
    for i in range(0, len(ids), 100):
        for row in store.sb.table('stats').select('*').in_('player_id', ids[i:i + 100]).execute().data or []:
            existing.setdefault(row['player_id'], []).append(row)
    now = datetime.now(timezone.utc).isoformat()
    changes: List[Change] = []
    skipped = {'official': 0, 'no_play': 0, 'fewer': 0}
    for p in players:
        olds_by_key: Dict[Tuple, List[Dict]] = {}
        for row in existing.get(p['id'], []):
            olds_by_key.setdefault(old_key(row, p), []).append(row)
        for page in pages.get(p['id'], []):
            for line in ikkyu.season_lines(page):
                key = (line.year, line.season, line.tournament, line.kind)
                olds = olds_by_key.get(key, [])
                if not olds and re.search(r'[1-4]部$', line.tournament):
                    # 手入力の行は「神奈川大学」「東都大学」のように部が無いことがある
                    olds = olds_by_key.get((line.year, line.season, line.tournament[:-2], line.kind), [])
                if any(o.get('source') in ikkyu.OFFICIAL_SOURCES for o in olds):
                    skipped['official'] += 1
                    continue
                if line.kind == 'batting':
                    if not wants_batting(p, SimpleNamespace(batting=line.batting)):
                        skipped['no_play'] += 1
                        continue
                    body = batting_row(line.batting)
                else:
                    if not line.pitching or not line.pitching.innings:  # 投球回0の行は画面で打撃の行に見えるので入れない
                        skipped['no_play'] += 1
                        continue
                    body = pitching_row(line.pitching)
                old_games = max((o.get('games') or 0 for o in olds if is_pitching_row(o) == (line.kind == 'pitching')),
                                default=0)
                if old_games > (body.get('games') or 0):
                    # 一球速報に載っていない試合がある（県大会の一部など）。減らさないよう手入力の行を残す
                    skipped['fewer'] += 1
                    continue
                new_row = {
                    'player_id': p['id'], 'year': line.year, 'season': line.season, 'period': line.period,
                    'tournament': line.tournament, **body,
                    'source': ikkyu.SOURCE, 'source_url': ikkyu.player_url(line.player_id),
                    'fetched_at': now, 'update_at': now,
                }
                changes.append(Change(p, line.kind, new_row, olds,
                                      skipped_locked=any(o.get('locked') for o in olds)))
    return changes, skipped


def fmt(row: Dict) -> str:
    if (row.get('innings') or 0) > 0 and not (row.get('at_bats') or 0):
        return f"{row.get('games')}試合 {row.get('innings')}回 責{row.get('earned_runs')} 振{row.get('strikeouts')}"
    return f"{row.get('games')}試合 {row.get('at_bats')}-{row.get('hits')} {row.get('home_runs')}本 {row.get('rbis')}点"


def main() -> int:
    parser = argparse.ArgumentParser(description='一球速報から登録選手の大会別成績を取り込む')
    parser.add_argument('--dry-run', action='store_true', help='DBを変えず、照合結果と変更予定だけ表示する')
    parser.add_argument('--player', help='この名前を含む選手だけ（ドラフト年は問わない）')
    parser.add_argument('--min-draft-year', type=int, default=datetime.now(JST).year)
    parser.add_argument('--limit', type=int, help='先頭から何人だけ処理するか（試し用）')
    parser.add_argument('--relink', action='store_true', help='保存済みの対応を使わず検索し直す')
    parser.add_argument('--verbose', action='store_true', help='変更のない行も表示する')
    args = parser.parse_args()

    is_dummy, client = _init_supabase_client()
    if is_dummy:
        print('Supabase に接続できません（SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY を確認）')
        return 1
    store = StatsStore(client)
    if not args.dry_run and not (store.links_available and store.source_column_available):
        print('stats.source 列または player_stat_links がありません。'
              'draft-watch の database_stats_sources.sql を先に実行してください。')
        return 1

    players = load_players(store, args.min_draft_year, args.player)
    if args.limit:
        players = players[:args.limit]
    print(f'== 一球速報（{"試し実行" if args.dry_run else "書き込み"}） 対象選手: {len(players)}人')

    links = link_players(store, players, args.relink, args.dry_run)
    pages: Dict[str, List[ikkyu.PlayerPage]] = {}
    for p in players:
        for pid in dict.fromkeys(links.get(p['id'], [])):
            try:
                page = ikkyu.fetch_player_page(pid)
            except Exception as e:
                print(f'  ! ページ取得失敗 {p["name"]} {pid}: {e}')
                continue
            if name_key(page.name) != name_key(p['name']):
                print(f'  ! 名前が合わないので使わない: {p["name"]} ≠ {page.name} {pid}')
                continue
            if page.kana and p.get('name_kana') and kana_key(page.kana) != kana_key(p['name_kana']):
                # 氏名と学校は合っている。DB のふりがなが誤っていることが多いので、知らせるだけにする
                print(f'  ⚠ ふりがな違い: {p["name"]}（DB={p["name_kana"]} 一球速報={page.kana}） {pid}')
            pages.setdefault(p['id'], []).append(page)
    print(f'成績ページが見つかった選手: {len(pages)}人 / 見つからない選手: {len(players) - len(pages)}人')

    changes, skipped = plan(store, players, pages)
    current = None
    for c in changes:
        noop = is_noop(c)
        if noop and not args.verbose:
            continue
        if current != c.player['id']:
            current = c.player['id']
            print(f'■ {c.player["name"]}（{c.player.get("team")}）')
        mark = '＝' if noop else ('🔒' if c.skipped_locked else ('更新' if c.old_rows else '追加'))
        old = ' / '.join(f'{r.get("tournament")} {fmt(r)}' for r in c.old_rows) or '-'
        r = c.new_row
        print(f'  {mark} {r["year"]} {r["season"]} {r["tournament"]} {"投" if c.kind == "pitching" else "打"}'
              f' {fmt(r)}  ← {old}')

    todo = [c for c in changes if not is_noop(c) and not c.skipped_locked]
    print(f'変更予定: 追加{sum(1 for c in todo if not c.old_rows)}行・置き換え{sum(1 for c in todo if c.old_rows)}行'
          f'（変更なし{sum(1 for c in changes if is_noop(c))}行・手直し済み{sum(1 for c in changes if c.skipped_locked)}行'
          f'・連盟公式があるので触らず{skipped["official"]}行・手入力のほうが試合が多いので残す{skipped["fewer"]}行）')
    if args.dry_run:
        print('試し実行のため書き込みません')
        return 0
    result = apply_changes(store, changes, os.path.join('output', 'stats_backup'), f'ikkyu_{datetime.now(JST):%Y%m%d}')
    print(f'成績: 追加{result["inserted"]}行・置き換えで削除{result["deleted"]}行・変更なし{result["unchanged"]}行'
          f'・手直し済みで触らず{result["locked"]}行')
    return 0


if __name__ == '__main__':
    sys.exit(main())
