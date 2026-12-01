"""バーチャル高校野球（朝日）から、一球速報で成績の取れない高校生の大会別成績を取り込む。

    PYTHONPATH=. venv/bin/python3 main_stats_asahi.py --dry-run --player 梅野蒼大
    PYTHONPATH=. venv/bin/python3 main_stats_asahi.py --dry-run
    PYTHONPATH=. venv/bin/python3 main_stats_asahi.py           # 書き込み

- 対象はドラフト今年以降の高校生のうち、一球速報の成績行が1つも無い選手（--player で1人だけ）。
- 一球速報・連盟公式の行がある大会は触らない。手入力の行は、朝日の試合数が同じか多いときだけ置き換える
  （置き換え前の行は output/stats_backup/ に保存）。locked の行は触らない。
- 初回は3年分の日程（約700日）と対象校の試合記録を1件ずつ1.5秒あけて取るので1時間ほどかかる。
  取ったものは output/asahi_cache/ に残し、終わった日・試合は次から取り直さない。
"""

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Dict, List

from database.player_matcher import name_key
from database.supabase_client import _init_supabase_client
from main_stats_ikkyu import fmt, old_key
from stats_sync import asahi, ikkyu
from stats_sync.common import batting_row, pitching_row
from stats_sync.store import Change, StatsStore, _all_rows, apply_changes, is_noop, is_pitching_row, wants_batting

JST = timezone(timedelta(hours=9))
KEEP_SOURCES = ikkyu.OFFICIAL_SOURCES + (ikkyu.SOURCE,)


def load_players(store: StatsStore, min_draft_year: int, name: str) -> List[Dict]:
    rows = _all_rows(lambda: store.sb.table('players')
                     .select('id,name,name_kana,team,category,position,career,draft_year').order('id'))
    if name:
        return [p for p in rows if name_key(name) in name_key(p['name']) and p.get('category') == 'high_school']
    have_ikkyu = {r['player_id'] for r in _all_rows(
        lambda: store.sb.table('stats').select('player_id').eq('source', ikkyu.SOURCE).order('id'))}
    return [p for p in rows if p.get('category') == 'high_school' and (p.get('draft_year') or 0) >= min_draft_year
            and p['id'] not in have_ikkyu]


def main() -> int:
    parser = argparse.ArgumentParser(description='バーチャル高校野球から高校生の大会別成績を取り込む')
    parser.add_argument('--dry-run', action='store_true', help='DBを変えず、照合結果と変更予定だけ表示する')
    parser.add_argument('--player', help='この名前を含む高校生だけ（ドラフト年・一球速報の有無は問わない）')
    parser.add_argument('--min-draft-year', type=int, default=datetime.now(JST).year)
    parser.add_argument('--verbose', action='store_true', help='変更のない行も表示する')
    args = parser.parse_args()

    is_dummy, client = _init_supabase_client()
    if is_dummy:
        print('Supabase に接続できません（SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY を確認）')
        return 1
    store = StatsStore(client)
    if not args.dry_run and not store.source_column_available:
        print('stats.source 列がありません。draft-watch の database_stats_sources.sql を先に実行してください。')
        return 1

    players = [p for p in load_players(store, args.min_draft_year, args.player) if p.get('draft_year')]
    print(f'== バーチャル高校野球（{"試し実行" if args.dry_run else "書き込み"}） 対象選手: {len(players)}人')
    if not players:
        return 0
    this_year = datetime.now(JST).year
    years = range(min(p['draft_year'] for p in players) - 2, min(max(p['draft_year'] for p in players), this_year) + 1)
    games: List[asahi.Game] = []
    for y in years:
        got = asahi.games_of_year(y)
        print(f'  {y}年の試合: {len(got)}')
        games.extend(got)

    lines_of: Dict[str, List[asahi.SeasonLine]] = {}
    for p in players:
        sids = asahi.school_ids_for(p, games)
        if not sids:
            print(f'  - 学校が見つからない: {p["name"]}（{p.get("team")}）')
            continue
        if len({pref for _, pref in sids.values()}) > 1:  # 「新宮」（福岡・和歌山）のように別の県に同じ名前の学校がある
            print(f'  ? 同じ名前の学校が別の県にある: {p["name"]}（{p.get("team")}） 都道府県ID='
                  + '、'.join(sorted({pref for _, pref in sids.values()})))
            continue
        try:
            lines, ambiguous = asahi.season_lines(p, games, sids)
        except Exception as e:  # 1人の失敗で止めない
            print(f'  ! 取得失敗 {p["name"]}: {e}')
            continue
        for a in ambiguous:
            print(f'  ? 同じ学校に同じ姓がいるので入れない: {p["name"]}（{p.get("team")}） {a}')
        if lines:
            lines_of[p['id']] = lines
        else:
            print(f'  - 出場記録なし: {p["name"]}（{p.get("team")}）')
    print(f'成績が見つかった選手: {len(lines_of)}人 / 見つからない選手: {len(players) - len(lines_of)}人')

    ids = list(lines_of)
    existing: Dict[str, List[Dict]] = {}
    for i in range(0, len(ids), 100):
        for row in store.sb.table('stats').select('*').in_('player_id', ids[i:i + 100]).execute().data or []:
            existing.setdefault(row['player_id'], []).append(row)
    now = datetime.now(timezone.utc).isoformat()
    changes: List[Change] = []
    skipped = {'kept': 0, 'no_play': 0, 'fewer': 0}
    for p in players:
        olds_by_key: Dict = {}
        for row in existing.get(p['id'], []):
            olds_by_key.setdefault(old_key(row, p), []).append(row)
        for line in lines_of.get(p['id'], []):
            olds = olds_by_key.get((line.year, line.season, line.tournament, line.kind), [])
            if any(o.get('source') in KEEP_SOURCES for o in olds):
                skipped['kept'] += 1
                continue
            if line.kind == 'batting':
                if not wants_batting(p, SimpleNamespace(batting=line.batting)):
                    skipped['no_play'] += 1
                    continue
                body = batting_row(line.batting)
            else:
                if not line.pitching.innings:  # 投球回0の行は画面で打撃の行に見えるので入れない
                    skipped['no_play'] += 1
                    continue
                body = pitching_row(line.pitching)
            old_games = max((o.get('games') or 0 for o in olds if is_pitching_row(o) == (line.kind == 'pitching')),
                            default=0)
            if old_games > (body.get('games') or 0):
                skipped['fewer'] += 1
                continue
            new_row = {
                'player_id': p['id'], 'year': line.year, 'season': line.season, 'period': 'high_school',
                'tournament': line.tournament, **body,
                'source': asahi.SOURCE, 'source_url': line.source_url, 'fetched_at': now, 'update_at': now,
            }
            changes.append(Change(p, line.kind, new_row, olds, skipped_locked=any(o.get('locked') for o in olds)))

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
          f'・一球速報/連盟公式があるので触らず{skipped["kept"]}行・手入力のほうが試合が多いので残す{skipped["fewer"]}行）')
    if args.dry_run:
        print('試し実行のため書き込みません')
        return 0
    result = apply_changes(store, changes, os.path.join('output', 'stats_backup'), f'asahi_{datetime.now(JST):%Y%m%d}')
    print(f'成績: 追加{result["inserted"]}行・置き換えで削除{result["deleted"]}行・変更なし{result["unchanged"]}行'
          f'・手直し済みで触らず{result["locked"]}行')
    return 0


if __name__ == '__main__':
    sys.exit(main())
