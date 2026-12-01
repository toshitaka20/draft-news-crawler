"""バーチャル高校野球（朝日新聞・vk.sportsbull.jp）から高校生の大会別成績を作る。

一球速報に載っていない高校生を埋めるために使う。利用規約はロボットによる収集を禁じているが、
他に選手別の記録が無いため運営判断で使う（2026-12-01 決定）。1件ずつ間をあけ、数字だけを取り込む。

取り方（ページは JavaScript で描かれるので、ページが読んでいる JSON を直接読む）:
- 月ごとの試合のある日: api.base.asahi.com/?command=archive_month&year=&month=
- 日ごとの試合一覧（大会ID・大会名・両校・game_id）: ?command=archive_day&year=&month=MM&day=DD
- 1試合の記録（両校の打撃・投手の個人成績）: ?command=game_record&game_id=
  甲子園・センバツ・神宮・国スポのほか、各都道府県の夏・春・秋の大会と地区大会の試合が載る。

試合記録の選手名は姓だけ（同じ学校に同姓がいても区別されない）。そこで、
- 学校名が選手の高校に合い、姓が一致する1人だけを本人とみなす。
- その大会のどこかの試合で同じ学校に同じ姓が2人出ていたら、その大会は入れない。
- 高校の在学期間（ドラフト年の2年前の夏〜ドラフト年の夏・国スポ）の試合だけを使う。
本塁打は試合の「本塁打 村松2（小林、住）」の欄から数える（相手の投手名で自チームの分か確かめる）。
二塁打・三塁打の個人の数と、犠飛・死球の内訳は無い（null。四死球は合計を walks に入れる）。
"""

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from stats_sync import ikkyu
from stats_sync.common import BattingLine, PitchingLine, fetch_json, innings_outs
from utils import _to_shinjitai

SOURCE = 'asahi'
API = 'https://api.base.asahi.com/'
SITE = 'https://vk.sportsbull.jp/koshien/'
CACHE_DIR = os.path.join('output', 'asahi_cache')
CACHE_HOURS = 20  # 今年の日程・試合一覧は取り直す。終わった試合の記録はずっと使う
JST = timezone(timedelta(hours=9))

# 大会IDで名前の決まる全国大会
_NATIONAL = {'400': ('甲子園', 'summer'), '300': ('センバツ', 'spring'), '100': ('神宮大会', 'fall'),
             '200': ('国スポ', 'fall')}


def tournament_url(year: int, tournament_id: str) -> str:
    return f'{SITE}game/{year}/{tournament_id}/'


# ---- 取得（キャッシュつき） -------------------------------------------------------

def _api(params: Dict[str, str], name: str, keep: bool) -> Dict:
    """API を読む。keep=True のものは一度取ったら取り直さない（終わった日・終わった試合）。"""
    path = os.path.join(CACHE_DIR, name)
    if os.path.exists(path) and (keep or time.time() - os.path.getmtime(path) < CACHE_HOURS * 3600):
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    data = fetch_json(API, params=params)
    if data.get('status') == 'NG':
        raise RuntimeError(f'API エラー {params}: {data.get("message")}')
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False)
    return data


def _is_past(year: int, month: int, day: int = 31) -> bool:
    today = datetime.now(JST).date()
    try:
        d = datetime(year, month, day).date()
    except ValueError:
        d = datetime(year, month, 28).date()
    return d < today - timedelta(days=3)


@dataclass
class Game:
    game_id: str
    year: int
    month: int
    tournament_id: str
    tournament_name: str
    round_name: str
    schools: Tuple[Tuple[str, str, str], ...]   # ((school_id, 表示名, 都道府県ID), ...)
    has_detail: bool


def games_of_year(year: int) -> List[Game]:
    """その年の全試合（3月〜11月）。"""
    out: List[Game] = []
    for month in range(3, 12):
        past = _is_past(year, month)
        data = _api({'command': 'archive_month', 'year': str(year), 'month': f'{month:02d}'},
                    f'month_{year}{month:02d}.json', keep=past)
        for d in (data.get('result') or {}).get('info') or []:
            if not int(d.get('game_count_disp') or 0):
                continue
            day = int(d['game_date_d'])
            day_data = _api({'command': 'archive_day', 'year': str(year), 'month': f'{month:02d}', 'day': f'{day:02d}'},
                            f'day_{year}{month:02d}{day:02d}.json', keep=_is_past(year, month, day))
            for g in (day_data.get('result') or {}).get('info') or []:
                out.append(Game(
                    game_id=g['game_id'], year=year, month=month, tournament_id=g['tournament_id'],
                    tournament_name=g.get('tournament_name') or '', round_name=g.get('round_name') or '',
                    schools=tuple((g[f'school_id{i}'], g[f'school_display_name{i}'], g.get(f'prefecture_id{i}') or '')
                                  for i in (1, 2)),
                    has_detail=g.get('detail_display_flg') == '1',
                ))
    return out


def game_record(game: Game) -> Dict:
    data = _api({'command': 'game_record', 'game_id': game.game_id}, f'game_{game.game_id}.json',
                keep=_is_past(game.year, game.month, 1))
    return data.get('result') or {}


# ---- 大会名・季節 -----------------------------------------------------------------

def tournament_of(game: Game) -> Tuple[str, str]:
    """(stats.tournament, stats.season)。"""
    if game.tournament_id in _NATIONAL:
        name, season = _NATIONAL[game.tournament_id]
        return ('国体' if name == '国スポ' and game.year < 2024 else name), season
    name = game.tournament_name
    return (ikkyu.stats_tournament(name, 'high_school', game.year),
            ikkyu.season_of(name, 'high_school', game.month))


def in_school_years(draft_year: int, year: int, season: str, tournament_id: str) -> bool:
    """高校の在学中に出られる大会か（ドラフト年 Y の3年生: Y-2 の夏〜Y の夏、Y の国スポ）。

    入学直後の春の大会と、引退後の秋の大会（新チーム）は、同じ姓の別の選手を拾わないよう入れない。
    """
    if year == draft_year - 2:
        return season in ('summer', 'fall') and tournament_id != '200'
    if year == draft_year - 1:
        return tournament_id != '200'
    if year == draft_year:
        return season in ('spring', 'summer') or tournament_id == '200'
    return False


# ---- 選手名の照合 -----------------------------------------------------------------

def _norm(name: str) -> str:
    """表記ゆれを寄せる（髙・﨑・德・栁・𠮷、「大橋（中）」の括弧）。"""
    s = _to_shinjitai(ikkyu.nfkc(name)).replace(' ', '').replace('𠮷', '吉').replace('栁', '柳')
    return re.sub(r'[（(]([^）)]*)[）)]', r'\1', s)


def split_name(full_name: str) -> Optional[Tuple[str, str]]:
    parts = re.split(r'[ 　]+', (full_name or '').strip())
    if len(parts) != 2:
        return None
    return _norm(parts[0]), _norm(parts[1])


def name_matches(entry: str, surname: str, given: str) -> bool:
    """「辻」「辻竜」「辻（竜）」（同姓の区別に名の頭を付ける書き方）を本人とみなす。"""
    e = _norm(entry)
    if e == surname:
        return True
    return e.startswith(surname) and len(e) > len(surname) and given.startswith(e[len(surname):])


def school_ids_for(player: Dict, games: List[Game]) -> Dict[str, Tuple[str, str]]:
    """選手の高校（players.team）に合う朝日の学校ID → (表示名, 都道府県ID)。

    朝日の表示名は「県岐阜商」「東日大昌平」のような略称なので、寄せたうえで一致するものだけ
    （「東」「大阪」のような短い名前を部分一致で拾わない）。経歴の中学・ボーイズは見ない。
    """
    team = player.get('team') or ''
    if not team or re.search(r'中学|中$|ボーイズ|シニア|リトル', team):
        return {}
    def loose(name: str) -> str:
        return ikkyu._loose_school(name.replace('ヶ', 'ケ').replace('ヵ', 'カ'))  # 霞ヶ浦／霞ケ浦

    want = loose(team)
    out: Dict[str, Tuple[str, str]] = {}
    for g in games:
        for sid, disp, pref in g.schools:
            if sid in out or not disp:
                continue
            if len(want) >= 2 and loose(disp) == want:
                out[sid] = (disp, pref)
    return out


def _home_runs(rec: Dict, side: str, surname: str, given: str) -> int:
    """「村松2（小林、住）　大橋（中）（青山）」から本人の本塁打を数える（相手の投手名で自チームの分か確かめる）。"""
    other = 'bottom' if side == 'top' else 'top'
    opp_pitchers = {_norm(p.get('name', '')) for p in rec.get(f'{other}_pitcher') or []}
    count = 0
    for item in re.split(r'[\s　]+', (rec.get('auxiliary_a_hr_d') or '').strip()):
        m = re.fullmatch(r'(.+?)(\d*)（([^（）]+)）', item)
        if not m or not name_matches(m.group(1), surname, given):
            continue
        pitchers = {_norm(re.sub(r'＝.*', '', x)) for x in m.group(3).split('、')}
        if pitchers & opp_pitchers:
            count += int(m.group(2) or 1)
    return count


# ---- 試合記録から大会ごとの成績にまとめる ------------------------------------------

def _i(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _innings(big, small) -> float:
    outs = _i(big) * 3 + {'1': 1, '2': 2, '1/3': 1, '2/3': 2}.get((small or '').strip(), 0)  # 端数は1/3回単位
    return round(outs // 3 + {0: 0.0, 1: 0.33, 2: 0.67}[outs % 3], 2)


@dataclass
class SeasonLine:
    year: int
    season: str
    tournament: str
    kind: str                      # 'batting' | 'pitching'
    tournament_ids: List[str]
    game_ids: List[str] = field(default_factory=list)
    batting: Optional[BattingLine] = None
    pitching: Optional[PitchingLine] = None

    @property
    def source_url(self) -> str:
        return tournament_url(self.year, self.tournament_ids[0])


def season_lines(player: Dict, games: List[Game], school_ids: Dict[str, str],
                 record_of=game_record) -> Tuple[List[SeasonLine], List[str]]:
    """選手の試合を大会ごとに足し上げる。(成績行, 同姓がいて入れなかった大会) を返す。"""
    names = split_name(player['name'])
    if not names:
        return [], []
    surname, given = names
    draft_year = player.get('draft_year') or 0
    lines: Dict[Tuple, SeasonLine] = {}
    ambiguous = set()
    for g in sorted(games, key=lambda x: (x.year, x.month, x.game_id)):
        side_sid = next((sid for sid, _, _ in g.schools if sid in school_ids), None)
        if side_sid is None or not g.has_detail:
            continue
        tournament, season = tournament_of(g)
        if not in_school_years(draft_year, g.year, season, g.tournament_id):
            continue
        try:
            rec = record_of(g)
        except RuntimeError:  # 一覧では記録ありなのに「該当の試合データはありません」になる試合がある
            continue
        if not rec:
            continue
        side = 'top' if rec.get('top_school_id') == side_sid else 'bottom' if rec.get('bottom_school_id') == side_sid else None
        if side is None:
            continue
        fielders = [f for f in rec.get(f'{side}_fielder') or [] if name_matches(f.get('name', ''), surname, given)]
        pitchers = [p for p in rec.get(f'{side}_pitcher') or [] if name_matches(p.get('name', ''), surname, given)]
        tkey = (g.year, season, tournament)
        # 投手欄に2回出るのは、外野に回って再登板した同じ人のこともある（打順の欄が1人なら同じ人とみなす）
        if len(fielders) > 1 or (len(pitchers) > 1 and not fielders):
            ambiguous.add(tkey)
            continue
        if fielders:
            f = fielders[0]
            line = lines.setdefault(tkey + ('batting',), SeasonLine(g.year, season, tournament, 'batting', [g.tournament_id],
                                                                    batting=BattingLine(walks=0, hit_by_pitch=0, runs=0,
                                                                                        rbis=0, steals=0, strikeouts=0,
                                                                                        home_runs=0)))
            b = line.batting
            b.games += 1
            b.at_bats += _i(f.get('ab_c'))
            b.hits += _i(f.get('hit_c'))
            b.runs += _i(f.get('scr_c'))
            b.rbis += _i(f.get('rbi_c'))
            b.steals += _i(f.get('sb_c'))
            b.strikeouts += _i(f.get('ss_c'))
            b.walks += _i(f.get('bb_c'))           # 四死球の合計（内訳なし）
            b.home_runs += _home_runs(rec, side, surname, given)
            line.game_ids.append(g.game_id)
        if pitchers:
            line = lines.setdefault(tkey + ('pitching',), SeasonLine(
                g.year, season, tournament, 'pitching', [g.tournament_id],
                pitching=PitchingLine(innings=0.0, batters_faced=0, hits_allowed=0, walks_plus_hbp=0, strikeouts=0,
                                      runs=0, earned_runs=0)))
            pl = line.pitching
            pl.games += 1
            for p in pitchers:
                outs = innings_outs(pl.innings) + innings_outs(_innings(p.get('inn_big'), p.get('inn_small')))
                pl.innings = round(outs // 3 + {0: 0.0, 1: 0.33, 2: 0.67}[outs % 3], 2)
                pl.batters_faced += _i(p.get('ab_c'))
                pl.hits_allowed += _i(p.get('hit_c'))
                pl.walks_plus_hbp += _i(p.get('bb_c'))
                pl.strikeouts += _i(p.get('ss_c'))
                pl.runs += _i(p.get('los_c'))
                pl.earned_runs += _i(p.get('er_c'))
            line.game_ids.append(g.game_id)
        for line in (lines.get(tkey + ('batting',)), lines.get(tkey + ('pitching',))):
            if line and g.tournament_id not in line.tournament_ids:
                line.tournament_ids.append(g.tournament_id)
    out = [line for key, line in lines.items() if key[:3] not in ambiguous]
    return out, sorted(f'{y} {s} {t}' for y, s, t in ambiguous)
