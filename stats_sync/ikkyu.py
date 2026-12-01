"""一球速報（baseball.omyutech.com）から、選手ごとの大会別成績を取り込む（main_stats_ikkyu.py から使う）。

方針（2026-12-01 決定）:
- 連盟の公式サイトで取れない大会（全国大会・高校・社会人・公式成績の無いリーグ）を一球速報で埋める。
  一球速報の利用規約はスクレイピングを禁じているが、運営判断で使う。1件ずつ間をあけて取得し、
  数字（事実）だけを stats に入れて出典URLを残す。ページの文章・画像は持ち出さない。
- 連盟公式（big6 / tohto / shuto / kansai）の行がある大会は上書きしない（公式が正）。
- 選手ページ（playerTop.action）の「試合別」に、年度・所属チームごとの大会合計行がある。
  打撃の二塁打・三塁打は合計行に無い（「長打(本)」だけ）ので、試合行の打撃結果（「中２」「右３」）から数える。
- 同じ選手でも高校・大学・社会人で別の playerId になる。DB の所属・経歴（career）に合うものを全部つなぐ。
"""

import hashlib
import json
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from database.achievement_labels import _league, short_tournament_name
from database.player_matcher import _school_compatible, kana_key, name_key, school_key
from utils import _to_shinjitai
from stats_sync.common import (
    BattingLine, PitchingLine, cell_text, fetch_html, fetch_json, parse_innings, soup_of, to_int,
)

SOURCE = 'ikkyu'
BASE = 'https://baseball.omyutech.com/'

# 連盟公式から取り込む大会（一球速報では上書きしない）
OFFICIAL_SOURCES = ('big6', 'tohto', 'shuto', 'kansai')

# 練習試合・招待試合・新人戦・ウィンターリーグなど、成績として載せないもの
_EXHIBITION = re.compile(r'招待|対抗戦|オールスター|交流|親善|記念試合|練習|オープン戦|壮行|強化試合|定期戦|チャリティ|'
                         r'新人戦|ウィンターリーグ|おいどん|教育リーグ|フレッシュ|'
                         # 入替戦・順位決定戦・プレーオフ（リーグ戦の成績に足さない）
                         r'入替|入れ替え|順位決定|優勝決定|首位決定|位決定|プレ[イー]オフ|ファイナルラウンド|'
                         r'チャンピオンシップ|セカンドラウンド|CS$|王座決定|三連盟|エキシビ|'
                         # 1年生大会・新人トーナメント・地方の小さな大会・夏の大学リーグ・準硬式/軟式
                         r'一年生|1年生|新人|チャレンジ|オータムカップ|七大|大館トーナメント|全三河|会長杯|'
                         r'(?i:summer ?league|サマーリーグ|liga)|フェニックス|ホークス戦|準硬式|軟式|社会人・大学')
# 社会人で取り込む大会（それ以外の府県大会・市長杯などは入れない）
_COMPANY_KEEP = re.compile(r'JABA|都市対抗|日本選手権|クラブ選手権|クラブ野球選手権|代表決定')
# 独立リーグ（年・前後期・「公式戦」を落としてリーグ名にまとめる）
_INDEPENDENT_LEAGUES = (
    (r'日本海リーグ', '日本海リーグ'), (r'BCリーグ', 'BCリーグ'), (r'四国(IL|アイランド)', '四国IL'),
    (r'九州アジア', '九州アジアリーグ'), (r'関西独立', '関西独立リーグ'), (r'北海道フロンティア', '北海道フロンティアリーグ'),
    (r'北海道ベースボール|HBL', '北海道ベースボールリーグ'), (r'^KD', 'KD'),
)
# 公式成績の無いリーグ（大学）：大会名の頭 → stats.tournament の連盟名
_MINOR_LEAGUES = (
    (r'関甲新', '関甲新学生'), (r'近畿学生', '近畿学生'), (r'愛知大学', '愛知'), (r'阪神大学', '阪神大学'),
    (r'千葉県大学', '千葉県大学'), (r'(東海地区)?(大学)?(春季|秋季)?岐阜', '岐阜学生'),
    (r'(東海地区)?(大学)?(野球連盟)?(春季|秋季)?静岡', '静岡'), (r'(東海地区)?(大学)?(春季|秋季)?三重', '三重学生'),
    (r'広島六大学', '広島六大学'), (r'中国六大学', '中国六大学'), (r'中国地区大学', '中国地区'),
    (r'四国地区', '四国地区'), (r'西都六大学', '西都六大学'), (r'南東北', '南東北'), (r'北東北', '北東北'),
    (r'九州六大学', '九州六大学'), (r'福岡六大学', '福岡六大学'), (r'札幌学生', '札幌学生'), (r'北海道学生', '北海道学生'),
    (r'神奈川大学', '神奈川'), (r'京滋', '京滋'), (r'北陸', '北陸'), (r'東京新大学', '東京新大学'),
)

_PREFS = ('青森', '岩手', '宮城', '秋田', '山形', '福島', '茨城', '栃木', '群馬', '埼玉', '千葉', '神奈川', '新潟',
          '富山', '石川', '福井', '山梨', '長野', '岐阜', '静岡', '愛知', '三重', '滋賀', '兵庫', '奈良', '和歌山',
          '鳥取', '島根', '岡山', '広島', '山口', '徳島', '香川', '愛媛', '高知', '福岡', '佐賀', '長崎', '熊本',
          '大分', '宮崎', '鹿児島', '沖縄')
_HS_REGIONS = ('北海道', '東北', '関東', '北信越', '東海', '近畿', '中国', '四国', '九州')
_CITY_REGIONS = ('北海道', '東北', '北信越', '北関東', '南関東', '西関東', '東京都', '東京', '東海', '近畿', '中国',
                 '四国', '九州', '関東', '中国地区', '四国地区')
_UNIV_REGIONS = ('北海道', '東北', '関東', '北陸', '東海', '関西', '中国', '四国', '九州')

# 連盟公式の取り込みが持つ大会（stats.tournament の先頭語）
OFFICIAL_TOURNAMENTS = ('東京六大学', '東都', '首都', '関西学生')


# NFKC で直らない部首の字（一球速報の大会名に混ざる「関⻄」「市⻑杯」など）
_RADICALS = str.maketrans({'⻄': '西', '⻑': '長', '⻘': '青', '⻤': '鬼', '⻝': '食', '⻩': '黄', '⻣': '骨', '⻭': '歯',
                           '⻲': '亀', '⻯': '竜', '⻨': '麦', '⻬': '斉', '⻫': '斉', '⺠': '民', '⻁': '虎',
                           '﨑': '崎', '髙': '高', 'Ⅰ': 'I', 'Ⅱ': 'II', 'Ⅲ': 'III'})


def nfkc(text: str) -> str:
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFKC', text or '').translate(_RADICALS)).strip()


# ---- 大会名・季節 ---------------------------------------------------------------

def _pref_name(x: str) -> str:
    """「神奈川」→「神奈川県」、「大阪」→「大阪府」。地区名（東東京・南北海道など）はそのまま。"""
    if x in _PREFS:
        return x + '県'
    if x in ('大阪', '京都'):
        return x + '府'
    if x == '東京':
        return '東京都'
    return x


def is_exhibition(cup_name: str) -> bool:
    return bool(_EXHIBITION.search(nfkc(cup_name)))


def keep_cup(cup_name: str, period: Optional[str]) -> bool:
    """成績に入れる大会か（練習試合・入替戦・社会人の府県大会などは入れない）。"""
    if is_exhibition(cup_name):
        return False
    if period == 'company' and not _COMPANY_KEEP.search(nfkc(cup_name)):
        return False
    return True


def _jaba_name(s: str) -> str:
    """「わかさ生活第74回JABA京都大会」「JABA富山大会(富山市長旗争奪)大会」→「JABA京都大会」「JABA富山大会」。"""
    s = re.sub(r'[~〜].*?[~〜]|\(.*?\)|（.*?）', '', s.replace(' ', ''))
    if '兼' in s:
        s = next((part for part in s.split('兼') if 'JABA' in part), s)
    s = s[s.index('JABA'):] if 'JABA' in s else s
    s = re.sub(r'第\d+回', '', s)
    s = re.sub(r'(県)?知事旗争奪|市長杯(選抜野球)?|supportedby.*', '', s, flags=re.I)
    s = s.replace('大阪府・和歌山県', '大阪・和歌山')
    if '杯' in s and ('大会' not in s or s.index('杯') < s.index('大会')):
        return s[:s.index('杯') + 1]  # 「JABAびわこ杯社会人野球大会」「JABAベーブルース杯争奪…」
    if '大会' in s:
        s = s[:s.index('大会') + 2]
    elif not s.endswith(('選手権', 'リーグ戦', 'リーグ')):
        s += '大会'
    return 'JABA東京スポニチ大会' if s == 'JABAスポニチ大会' else s


def _minor_league(body: str) -> Optional[str]:
    """公式成績の無い大学リーグの大会名を「連盟名＋部」にする（例：関甲新秋季(1部) → 関甲新学生1部）。"""
    s = re.sub(r'\d{1,2}/\d{1,2}|[()（）・\s]', '', body)
    s = re.sub(r'III部|3部|三部', '3部', s)
    s = re.sub(r'II部|2部|二部', '2部', s)
    s = re.sub(r'I部|1部|一部', '1部', s)
    name = next((n for pat, n in _MINOR_LEAGUES if re.match(pat, s)), None)
    if not name:
        return None
    m = re.search(r'([1-4])部', s)
    return name + (m.group(1) + '部' if m else '')


def stats_tournament(cup_name: str, period: Optional[str], year: Optional[int] = None) -> str:
    """大会名を stats.tournament の短い表記にする（季節は season 列に入るので名前に入れない）。

    例：第五十七回 明治神宮野球大会（大学の部）→ 神宮大会 / 2026年選手権 神奈川大会 → 神奈川県大会（夏）
        2025年秋季関東地区大会 → 秋季関東大会 / 2026関西六大学秋季 → 関西六大学 / 第61回 JABA北海道 → JABA北海道大会
    """
    s = re.sub(r'[(（]20\d\d[)）]', '', nfkc(cup_name)).strip()
    body = re.sub(r'^(令和\d+年度?|平成\d+年度?|20\d\d年?度?|第\d+回)\s*', '', s)
    body = re.sub(r'^(20\d\d年?\s*度?|第\d+回|度)\s*', '', body).strip()
    compact = re.sub(r'\s+|第\d+回|20\d\d年?', '', s)

    def region_of(text: str) -> str:
        r = next((r for r in _CITY_REGIONS if r in text), '')
        if r:
            return r
        p = next((p for p in _PREFS + ('大阪', '京都') if p in text), '')
        return _pref_name(p) if p else ''

    # 社会人：都市対抗・日本選手権・クラブ選手権（本大会と予選を分ける。1次・2次予選は同じ行にまとめる）
    if '都市対抗' in s:
        if re.fullmatch(r'都市対抗(野球)?(大会)?', compact):
            return '都市対抗'
        return f'都市対抗{region_of(s)}予選'
    if '日本選手権' in s and '全日本' not in s and period != 'university':
        if re.fullmatch(r'(社会人野球)?日本選手権(大会)?', compact):
            return '日本選手権'
        return f'日本選手権{region_of(s)}予選'
    if 'クラブ' in s and '選手権' in s and 'JABA' not in s:
        if re.search(r'予選|二次|一次|代表決定', s):
            return f'クラブ選手権{region_of(s)}予選'
        return '全日本クラブ選手権'
    if 'JABA' in s:
        return _jaba_name(s)
    if period == 'independent':
        league = next((n for pat, n in _INDEPENDENT_LEAGUES if re.search(pat, body)), None)
        if league:
            return league
    if period == 'university' and re.search(r'関西(地区)?(大学)?(野球)?選手権', s):
        return '関西地区代表決定戦'  # 関西地区大学選手権＝神宮大会の関西代表決定戦

    # 大学：地区の代表決定戦（「兼 明治神宮野球大会…代表決定戦」も神宮大会にしない）
    if '代表決定' in s:
        region = next((r for r in _UNIV_REGIONS if r in s), '')
        return f'{region}地区代表決定戦' if region else '代表決定戦'

    # 高校：県大会・地区大会（春季・秋季・夏季・選手権の地方大会）
    if period == 'high_school':
        # 「九州地区高校野球福岡大会」「秋季東北地区高等学校野球青森県大会」（地区大会の県予選）
        # 「宮崎県高等学校野球大会」→ 県大会
        m = (re.search(r'地区高(校|等学校)野球\s*(\S+?)(県|府|都)?大会', body)
             or re.fullmatch(r'()(\S+?)(県|府|都)?高(校|等学校)野球大会', body))
        if m and m.group(2) in _PREFS + ('大阪', '京都', '東京'):
            return _pref_name(m.group(2)) + '大会'
    m = re.search(r'(春季|秋季|夏季)\s*(\S+?)(地区|県|府|都)?(高校野球)?大会', body)
    if m and period == 'high_school' and m.group(1) == '夏季':
        return _pref_name(m.group(2)) + '大会'
    if m and period == 'high_school':
        x = m.group(2)
        if x.endswith('地') and x[:-1] in _HS_REGIONS:  # 「秋季近畿地大会」
            x = x[:-1]
        if x in _HS_REGIONS and x != '北海道':
            return f'{m.group(1)}{x}大会'
        if x == '北海道':
            return f'{m.group(1)}北海道大会'
        return _pref_name(x) + '大会'
    m = re.search(r'選手権\s*(\S+?)大会', body)
    if m and period == 'high_school' and m.group(1) not in ('', '野球'):
        return _pref_name(m.group(1)) + '大会'
    if period == 'high_school':
        # 「秋季大阪府予選」「秋季広島県予選会」「山形県地区予選」→ 県大会
        m = re.fullmatch(r'(春季|秋季|夏季)?\s*(\S+?)(県|府|都)?(地区)?予選(会)?', body)
        if m and m.group(2) in _PREFS + ('大阪', '京都', '東京'):
            return _pref_name(m.group(2)) + '大会'

    if re.fullmatch(r'選手権(大会)?', body) and period == 'high_school':
        return '甲子園'
    if 'センバツ' in s or re.search(r'選抜高(校|等学校)野球', s) or (
            re.fullmatch(r'選抜(大会)?', body) and period == 'high_school'):
        return 'センバツ'
    if re.search(r'国体|国民体育|国スポ|国民スポーツ', s):
        return '国スポ' if (year or 0) >= 2024 else '国体'
    if re.search(r'全日本大学(野球)?選手権|大学野球選手権', s):
        return '全日本選手権'
    if '明治神宮' in s or '神宮大会' in s:
        return '神宮大会'

    short = short_tournament_name(s, year=year)
    if short and short != s:
        return short
    league = _league(body) or _league(s)
    if league:
        return re.sub(r'(春季|秋季)$', '', league)
    if period == 'university':
        league = _minor_league(body)
        if league:
            return league
        if re.search(r'東海地区大学(野球)?(春季)?選手権', body):
            return '東海地区大学選手権'
    out = body.replace(' ', '') or s
    m = re.fullmatch(r'(春季|秋季)?(\S+?)大会', out)
    if period == 'high_school' and m and m.group(2) in _PREFS + ('大阪', '京都', '東京'):
        return _pref_name(m.group(2)) + '大会'  # 手入力の「大阪大会」「東京大会」も府県名にそろえる
    return out


def season_of(cup_name: str, period: Optional[str], first_month: Optional[int]) -> str:
    """stats.season（spring / summer / fall）。名前で決まるものは名前、それ以外は最初の試合の月で決める。"""
    s = nfkc(cup_name)
    if re.search(r'秋季|秋期|明治神宮|神宮大会|国体|国民体育|国スポ|国民スポーツ', s) or (
            '日本選手権' in s and '全日本' not in s):
        return 'fall'
    if re.search(r'春季|春期|センバツ|選抜高', s):
        return 'spring'
    if period == 'high_school' and ('選手権' in s or '夏季' in s):
        return 'summer'
    if re.search(r'全日本大学|大学野球選手権', s):
        return 'spring'
    if first_month:
        if 7 <= first_month <= 8:
            return 'summer'
        if first_month >= 9:
            return 'fall'
    return 'spring'


def is_official_tournament(tournament: Optional[str]) -> bool:
    return (tournament or '').replace(' ', '').startswith(OFFICIAL_TOURNAMENTS)


# ---- 選手の検索・照合 -------------------------------------------------------------

def player_url(player_id: str) -> str:
    return f'{BASE}playerTop.action?playerId={player_id}'


def search_players(name: str) -> List[Dict]:
    q = name.replace(' ', '').replace('　', '')
    path = os.path.join(CACHE_DIR, f'search_{hashlib.md5(q.encode()).hexdigest()}.json')
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < CACHE_HOURS * 3600:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    data = fetch_json(f'{BASE}json/contentsearch.action', params={'q': q, 't': ''})
    players = (data.get('data') or {}).get('players') or []
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(players, f, ensure_ascii=False)
    return players


_SCHOOL_WORDS = (
    (r'辯', '弁'), (r'舍', '舎'), (r'国学院(大学?)?', 'コクガクイン'), (r'^(\S{2,3})市立(工業|商業)', r'\1市\2'),
    (r'^\S{0,4}?(県立|市立|都立|府立|道立|町立|村立|私立)', ''), (r'日本大学', '日大'),
    (r'関西大学', '関大'), (r'大阪商業大学', '大商大'), (r'高崎健康福祉大学高崎', '健大高崎'),
    (r'専修大学', '専大'), (r'法政大学', '法政'), (r'商業', '商'), (r'工業', '工'), (r'農業', '農'),
    (r'大学?(付属|附属|付|附)', '大'), (r'大学', '大'), (r'第([一二三四五六七八九])', r'\1'),
    (r'高等学校|高校|学園|学院', ''), (r'高$', ''),
)


def _loose_school(name: str) -> str:
    """略し方の違う学校名を寄せる（仙台育英学園高等学校／仙台育英高、日本大学第三高等学校／日大三、
    智辯学園和歌山高等学校／智弁和歌山高、東海大学付属相模高等学校／東海大相模高）。"""
    s = _to_shinjitai(nfkc(name)).replace(' ', '')
    for pat, rep in _SCHOOL_WORDS:
        s = re.sub(pat, rep, s)
    return s


def _same_school(ext_team: str, school: str) -> bool:
    if _school_compatible(school_key(ext_team), school_key(school)):
        return True
    a, b = _loose_school(ext_team), _loose_school(school)
    return len(a) >= 2 and a == b  # 寄せたあとは一致だけ（智弁学園と智弁和歌山を混ぜない）


def _schools_of(player: Dict) -> List[str]:
    out = [player.get('team') or '']
    out.extend(player.get('career') or [])
    return [s for s in out if s]


def pick_candidates(player: Dict, results: List[Dict]) -> Tuple[List[Dict], List[Dict]]:
    """検索結果から同じ人のページを選ぶ。(採用, 決めきれない) を返す。

    氏名が一致（異体字は寄せる）し、ふりがなが食い違わず、所属チームが DB の所属か経歴のどれかに合うもの。
    同じチームに同名が2人以上いたら、そのチームの分は決めきれないとして人の確認に回す。
    """
    want = name_key(player['name'])
    kana = kana_key(player.get('name_kana'))
    schools = _schools_of(player)
    hits: Dict[str, Dict] = {}
    for r in results:
        if name_key(r.get('playerName')) != want:
            continue
        if not any(_same_school(r.get('teamName') or '', s) for s in schools):
            continue
        hits.setdefault(str(r['playerId']), r)
    by_team: Dict[str, List[Dict]] = {}
    for r in hits.values():
        by_team.setdefault(school_key(r.get('teamName')), []).append(r)
    ok, unsure = [], []
    for rs in by_team.values():
        if len(rs) > 1 and kana:  # 同じチームに同名が複数：ふりがなで絞る（DB のふりがなは誤りもあるので1人の時は見ない）
            rs = [r for r in rs if kana_key(r.get('nameKana')) == kana] or rs
        (ok if len(rs) == 1 else unsure).extend(rs)
    return ok, unsure


# ---- 選手ページの読み取り ----------------------------------------------------------

@dataclass
class CupLine:
    """選手ページの「試合別」の1大会分（年度・チーム・打撃/投手ごと）。"""
    year: int
    team: str
    team_id: Optional[str]
    kind: str                     # 'batting' | 'pitching'
    cup_id: Optional[str]
    cup_name: str
    first_month: Optional[int]
    batting: Optional[BattingLine] = None
    pitching: Optional[PitchingLine] = None


@dataclass
class PlayerPage:
    player_id: str
    name: str
    kana: str
    team: str
    period: Optional[str]         # 'high_school' | 'university' | 'company' | 'independent' | None（中学など）
    region: str
    cups: List[CupLine] = field(default_factory=list)


def _period_of(region: str) -> Optional[str]:
    if re.search(r'準硬式|軟式', region):
        return None  # 硬式の成績だけ入れる
    if '大学' in region:
        return 'university'
    if '高校' in region:
        return 'high_school'
    if re.search(r'JABA|社会人|クラブ|企業', region):
        return 'company'
    if '独立' in region:
        return 'independent'
    return None


def _count_extra_bases(results: str) -> Tuple[int, int]:
    """試合行の打撃結果（「中安 、 左２ 、 右３」）から二塁打・三塁打を数える。"""
    tokens = [t.strip() for t in nfkc(results).split('、')]
    doubles = sum(1 for t in tokens if re.fullmatch(r'[投捕一二三遊左中右]2', t))
    triples = sum(1 for t in tokens if re.fullmatch(r'[投捕一二三遊左中右]3', t))
    return doubles, triples


def _month(text: str) -> Optional[int]:
    m = re.match(r'(\d{1,2})/\d{1,2}', nfkc(text))
    return int(m.group(1)) if m else None


def parse_player_page(html: str, player_id: str) -> PlayerPage:
    soup = soup_of(html)
    tname = soup.find('p', class_='t-name')
    region_el = tname.find('span', class_='region') if tname else None
    region = nfkc(region_el.get_text()) if region_el else ''
    if region_el:
        region_el.extract()
    team = nfkc(tname.get_text()) if tname else ''
    name_el = soup.find('p', class_='p-name')
    kana_el = soup.find('span', class_='p-kana')
    kana = nfkc(kana_el.get_text()).strip('()（）') if kana_el else ''
    if kana_el:
        kana_el.extract()
    name = nfkc(name_el.get_text()) if name_el else ''
    page = PlayerPage(player_id, name, kana, team, _period_of(region), region)

    for title in soup.find_all('p', class_='p-title2'):
        year_el = title.find('span', class_='p-year')
        if not year_el:
            continue
        ym = re.match(r'(\d{4})', nfkc(year_el.get_text()))
        if not ym:
            continue
        year = int(ym.group(1))
        team_el = title.find('a')
        block_team = nfkc(team_el.get_text()) if team_el else ''
        tm = re.search(r'teamId=(\d+)', team_el.get('href', '')) if team_el else None
        block_team_id = tm.group(1) if tm else None
        kind = 'pitching' if '投手成績' in title.get_text() else 'batting'
        table = title.find_next('table')
        if not table:
            continue
        header = [cell_text(th) for th in table.find('tr').find_all('th')]
        cur: Optional[CupLine] = None
        game_cells: List[List[str]] = []

        def finish():
            if cur is None:
                return
            if kind == 'batting' and cur.batting:
                d = t = 0
                for g in game_cells:
                    gd, gt = _count_extra_bases(g[-1] if g else '')
                    d, t = d + gd, t + gt
                xbh = cur.batting.doubles  # 一時的に「長打」を入れてある
                hr = cur.batting.home_runs or 0
                if xbh is not None and d + t == xbh - hr:
                    cur.batting.doubles, cur.batting.triples = d, t
                else:
                    cur.batting.doubles = cur.batting.triples = None  # 数え合わないときは出さない
            if kind == 'pitching' and cur.pitching:
                cur.pitching.wins = sum(1 for g in game_cells if len(g) > 4 and g[4] == '○')
                cur.pitching.losses = sum(1 for g in game_cells if len(g) > 4 and g[4] == '●')
            page.cups.append(cur)

        for tr in table.find_all('tr')[1:]:
            classes = tr.get('class') or []
            cells = [cell_text(td) for td in tr.find_all('td')]
            if 'tr-cup' in classes:
                finish()
                game_cells = []
                link = tr.find('a')
                cm = re.search(r"jumpToTeamHP\('\d+','(\d*)'", link.get('href', '')) if link else None
                # 合計行は先頭が colspan=3 の大会名なので、列は見出しより2つ少ない
                vals = dict(zip(header[3:], cells[1:]))
                vals['試合'] = cells[1] if len(cells) > 1 else ''
                cur = CupLine(year, block_team, block_team_id, kind, cm.group(1) if cm and cm.group(1) else None,
                              nfkc(cells[0]) if cells else '', None)
                if kind == 'batting':
                    cur.batting = _batting_from(vals)
                else:
                    cur.pitching = _pitching_from(vals)
            elif 'tr-game' in classes and cur is not None:
                game_cells.append(cells)
                if cur.first_month is None and len(cells) > 1:
                    cur.first_month = _month(cells[1])
        finish()
    return page


def _xbh(value: Optional[str]) -> Tuple[Optional[int], Optional[int]]:
    """「5(2)」→ 長打5・本塁打2。"""
    m = re.match(r'(\d+)\s*\((\d+)\)', nfkc(value or ''))
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


def _batting_from(v: Dict[str, str]) -> BattingLine:
    xbh, hr = _xbh(v.get('長打 (本)') or v.get('長打(本)'))
    ab = to_int(v.get('打数')) or 0
    bb, hbp, sh, sf = (to_int(v.get(k)) for k in ('四球', '死球', '犠打', '犠飛'))
    return BattingLine(
        games=to_int(v.get('試合')) or 0,
        plate_appearances=ab + (bb or 0) + (hbp or 0) + (sh or 0) + (sf or 0),
        at_bats=ab, runs=to_int(v.get('得点')), hits=to_int(v.get('安打')) or 0,
        doubles=xbh, triples=None, home_runs=hr, rbis=to_int(v.get('打点')), steals=to_int(v.get('盗塁')),
        walks=bb, hit_by_pitch=hbp, sacrifice_flies=sf, strikeouts=to_int(v.get('三振')),
    )


def _pitching_from(v: Dict[str, str]) -> PitchingLine:
    bb, hbp = to_int(v.get('与 四球')), to_int(v.get('与 死球'))
    return PitchingLine(
        games=to_int(v.get('試合')) or 0, batters_faced=to_int(v.get('打者')),
        innings=parse_innings(v.get('投球回')), hits_allowed=to_int(v.get('被安打')),
        home_runs_allowed=to_int(v.get('被本 塁打')), walks=bb, hit_by_pitch=hbp,
        walks_plus_hbp=(bb or 0) + (hbp or 0) if bb is not None or hbp is not None else None,
        strikeouts=to_int(v.get('奪 三振')), runs=to_int(v.get('失点')), earned_runs=to_int(v.get('自責点')),
    )


CACHE_DIR = os.path.join('output', 'ikkyu_cache')
CACHE_HOURS = 20  # 試し実行のあとに本番を流すとき、同じページを取り直さない


def _cached_html(url: str, name: str) -> str:
    path = os.path.join(CACHE_DIR, name)
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < CACHE_HOURS * 3600:
        with open(path, encoding='utf-8') as f:
            return f.read()
    html = fetch_html(url)
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(html)
    return html


def fetch_player_page(player_id: str) -> PlayerPage:
    return parse_player_page(_cached_html(player_url(player_id), f'player_{player_id}.html'), player_id)


_team_periods: Dict[str, Optional[str]] = {}


def team_period(team_id: Optional[str]) -> Optional[str]:
    """チームページの「(高校硬式・神奈川)」から段階を決める（1つの選手ページに高校時代と大学時代が並ぶことがある）。"""
    if not team_id:
        return None
    if team_id not in _team_periods:
        try:
            soup = soup_of(_cached_html(f'{BASE}teamTop.action?teamId={team_id}', f'team_{team_id}.html'))
            el = soup.find('span', class_='region')
            _team_periods[team_id] = _period_of(nfkc(el.get_text())) if el else None
        except Exception:
            _team_periods[team_id] = None
    return _team_periods[team_id]


# ---- 大会ごとの成績行にまとめる ------------------------------------------------------

def _sum_batting(a: BattingLine, b: BattingLine) -> BattingLine:
    def add(x, y):
        return None if x is None or y is None else x + y
    return BattingLine(
        games=a.games + b.games, plate_appearances=add(a.plate_appearances, b.plate_appearances),
        at_bats=a.at_bats + b.at_bats, runs=add(a.runs, b.runs), hits=a.hits + b.hits,
        doubles=add(a.doubles, b.doubles), triples=add(a.triples, b.triples), home_runs=add(a.home_runs, b.home_runs),
        rbis=add(a.rbis, b.rbis), steals=add(a.steals, b.steals), walks=add(a.walks, b.walks),
        hit_by_pitch=add(a.hit_by_pitch, b.hit_by_pitch), sacrifice_flies=add(a.sacrifice_flies, b.sacrifice_flies),
        strikeouts=add(a.strikeouts, b.strikeouts),
    )


def _sum_pitching(a: PitchingLine, b: PitchingLine) -> PitchingLine:
    from stats_sync.common import innings_outs

    def add(x, y):
        return None if x is None or y is None else x + y
    outs = innings_outs(a.innings) + innings_outs(b.innings)
    innings = round(outs // 3 + {0: 0.0, 1: 0.33, 2: 0.67}[outs % 3], 2)
    return PitchingLine(
        games=a.games + b.games, wins=add(a.wins, b.wins), losses=add(a.losses, b.losses),
        batters_faced=add(a.batters_faced, b.batters_faced), innings=innings,
        hits_allowed=add(a.hits_allowed, b.hits_allowed), home_runs_allowed=add(a.home_runs_allowed, b.home_runs_allowed),
        walks_plus_hbp=add(a.walks_plus_hbp, b.walks_plus_hbp), walks=add(a.walks, b.walks),
        hit_by_pitch=add(a.hit_by_pitch, b.hit_by_pitch), strikeouts=add(a.strikeouts, b.strikeouts),
        runs=add(a.runs, b.runs), earned_runs=add(a.earned_runs, b.earned_runs),
    )


@dataclass
class SeasonLine:
    """stats の1行になる単位（年・季節・大会・打撃/投手）。"""
    year: int
    season: str
    tournament: str
    kind: str
    period: str
    cup_names: List[str]
    player_id: str                # 一球速報の playerId（出典URL用）
    batting: Optional[BattingLine] = None
    pitching: Optional[PitchingLine] = None


def season_lines(page: PlayerPage, period_of_team=team_period) -> List[SeasonLine]:
    """選手ページの大会合計を、stats の行の単位（同じ短い大会名は足し合わせる）にまとめる。

    段階（高校・大学・社会人）はチームごとに決める。中学・ボーイズなど対象外のチームの分は入れない。
    """
    out: Dict[Tuple[int, str, str, str], SeasonLine] = {}
    for cup in page.cups:
        if is_exhibition(cup.cup_name) or re.search(r'選抜|代表|ジャパン', cup.team):
            continue
        period = period_of_team(cup.team_id) or (page.period if cup.team == page.team else None)
        if period is None and cup.team and school_key(cup.team) and school_key(page.team).startswith(school_key(cup.team)):
            period = page.period
        if period is None or not keep_cup(cup.cup_name, period):
            continue
        tournament = stats_tournament(cup.cup_name, period, cup.year)
        season = season_of(cup.cup_name, period, cup.first_month)
        key = (cup.year, season, tournament, cup.kind)
        line = out.get(key)
        if line is None:
            out[key] = SeasonLine(cup.year, season, tournament, cup.kind, period, [cup.cup_name],
                                  page.player_id, cup.batting, cup.pitching)
            continue
        line.cup_names.append(cup.cup_name)
        if cup.batting and line.batting:
            line.batting = _sum_batting(line.batting, cup.batting)
        if cup.pitching and line.pitching:
            line.pitching = _sum_pitching(line.pitching, cup.pitching)
    return list(out.values())
