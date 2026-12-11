"""スカウトコメントの言い回し違い重複・球団名そろえのテスト（DBは使わない）。

  PYTHONPATH=. venv/bin/python3 -m pytest test/test_scout_comment_dedup.py -q
"""
from utils import comment_covered_by, loose_comment_key, normalize_scout_team


def test_full_width_digits_match():
    assert loose_comment_key('来年は１００マイル') == loose_comment_key('来年は100マイル')


def test_part_of_full_quote_is_covered():
    full = ('私はメジャーリーグに行ける可能性がある選手しか（球団に）推薦しない。一目見て、かなりのポテンシャルの高さを感じました。'
            '来年は１００マイル（約１６１キロ）に到達すると思う。')
    assert comment_covered_by('来年は100マイル（約161キロ）に到達すると思う', full)
    assert comment_covered_by('私はメジャーリーグに行ける可能性がある選手しか推薦しない', full)
    # 長い方は短い方に含まれない
    assert not comment_covered_by(full, '来年は100マイル（約161キロ）に到達すると思う')


def test_reworded_same_quote_is_covered():
    assert comment_covered_by(
        'リーグ戦から継続して全国の舞台でもいいピッチングだった。いつも通りストレートが走っていて、それを軸にいい投球をしていた',
        'リーグ戦から継続して、全国の舞台でも素晴らしい投球をしてくれた。いいピッチングだったと思います。'
        'いつも通り、ストレートが走っていて、それを軸にいいピッチングをしてくれたと思っています',
    )


def test_different_quotes_are_not_covered():
    assert not comment_covered_by('変化球のキレが素晴らしい投手', '直球の伸びは高校生離れしている。将来のエース候補')
    # 短いコメントは言い回し判定をしない
    assert not comment_covered_by('いい投手', 'いい打者だ')


def test_normalize_scout_team():
    assert normalize_scout_team('giants') == 'giants'
    assert normalize_scout_team('ソフトバンク') == 'hawks'
    assert normalize_scout_team('softbank hawks') == 'hawks'
    assert normalize_scout_team('seibu') == 'lions'
    assert normalize_scout_team('パドレス') == 'padres'
    assert normalize_scout_team('ＭＬＢロイヤルズ') == 'royals'
    assert normalize_scout_team('米ロイヤルズ') == 'royals'
    assert normalize_scout_team('diamondbacks') == 'dbacks'
    assert normalize_scout_team('タイガース') == 'tigers_mlb'
    assert normalize_scout_team('mlb') == 'MLB'
    assert normalize_scout_team('メジャー') == 'MLB'
    assert normalize_scout_team('セ・リーグ球団') == 'other'
    assert normalize_scout_team('不明') == 'other'
    assert normalize_scout_team('') == 'other'
