"""Plays built from the trimmed board reads must equal Plays built from the whole board."""
import json
import sqlite3
from datetime import datetime, timezone

from core.board_payload import BoardChanged, build_plays
from sports_api.board import ReadSnapshot
from sports_api.store import TursoReader

import pytest

REFERENCE = datetime(2026, 12, 31, 20, 0, tzinfo=timezone.utc)
TIPOFF = '2027-01-01T03:00:00+00:00'
GAME = 'Boston Celtics vs New York Knicks'


class SqliteReader(TursoReader):
    def __init__(self):
        self.db = sqlite3.connect(':memory:')
        self.db.execute('CREATE TABLE sports_records (namespace TEXT, key TEXT, payload TEXT, updated TEXT,'
                        ' PRIMARY KEY(namespace,key))')
        self.full_board_reads = 0

    def put(self, namespace, key, value):
        self.db.execute('REPLACE INTO sports_records VALUES (?,?,?,?)',
                        (namespace, key, json.dumps(value), '2026-12-31T19:00:00+00:00'))

    def get(self, namespace, key):
        self.full_board_reads += namespace == 'board'
        return super().get(namespace, key)

    def _select(self, sql, args=(), timeout=5, **_):
        return [list(row) for row in self.db.execute(sql, args)]


class WholeBoard:
    """The same data read the old way: no trimmed board methods."""

    def __init__(self, reader):
        self.reader = reader

    def __getattr__(self, name):
        if name in ('board_slate', 'board_cards_at'):
            raise AttributeError(name)
        return getattr(self.reader, name)


def line(player, platform='prizepicks', stat='Points', tier='Standard', value=20.5, **extra):
    return {'Fixture ID': 'f1', 'Game': GAME, 'Start (UTC)': TIPOFF, 'Platform': platform,
            'Player': player, 'Stat': stat, 'Stat Key': stat.lower(), 'Period': 'result', 'Line': value,
            'Line Type': tier, 'Decoded': True, 'Odds checked (UTC)': '2026-12-31T19:55:00+00:00',
            'Unused by filtering': {'kept': player}, **extra}


def quotes(book, player, more, less, **extra):
    return [line(player, book, tier=None, Direction=side, Odds=price, **{'Market ID': 'm1'}, **extra)
            for side, price in (('MORE', more), ('LESS', less))]


def board():
    own_quotes = quotes('betmgm', 'Jayson Tatum', -140, 110)
    return [
        line('Jayson Tatum', **{'Sportsbook Quotes': own_quotes, 'Extra': None}),
        line('Jalen Brunson', stat='Assists', value=6.5, **{'Available Sides': ['LESS']}),
        line('Jaylen Brown', tier='Goblin', value=14.5),
        line('Josh Hart', stat='Rebounds', value=8.5),
        *quotes('pinnacle', 'Jayson Tatum', -130, 105),
        *quotes('fanduel', 'J. Tatum', -125, 100),
        *quotes('pinnacle', 'Jalen Brunson', 100, -125, **{'Stat': 'Assists', 'Line': 5.5, 'Provider fetched at': '2026-12-31T19:56:00+00:00'}),
        *quotes('fanduel', 'Jalen Brunson', 105, -130, **{'Stat': 'Assists', 'Line': 5.5, 'Provider fetched at': '2026-12-31T19:56:00+00:00'}),
        *quotes('pinnacle', 'Nobody Shown', -110, -110),
        line('Old Slate', **{'Start (UTC)': '2026-12-30T03:00:00+00:00'}),
        line('Next Slate', **{'Start (UTC)': '2027-01-02T03:00:00+00:00'}),
        line('No Tipoff', **{'Start (UTC)': None}),
    ]


def forecast(card, direction):
    return {'id': card['Player'], 'card': card, 'event_id': '401', 'created_at': '2026-12-31T18:00:00+00:00',
            'result': {'direction': direction, 'projection': 22.0, 'estimated_hit_probability': .56,
                       'standardized_gap': len(card['Player']) / 10, 'player_id': card['Player']}}


def seeded():
    store = SqliteReader()
    rows = board()
    store.put('board', 'board', {'v4_rows': rows, 'v4_scan_at': 'now'})
    for card, direction in zip(rows[:4], ('MORE', 'LESS', 'MORE', 'LESS')):
        store.put('forecast', card['Player'], forecast(card, direction))
    store.put('odds_refresh', 'f1', {'attempted_at': '2026-12-31T19:00:00+00:00'})
    return store


def params(**changes):
    return {'view': 'all', 'line_type': 'All', 'dir': 'All', 'group_alt': False, 'stat': (),
            'sharp': ('All',), 'q': '', **changes}


@pytest.mark.parametrize('changes', [
    {}, {'view': 'model'}, {'line_type': 'Standard'}, {'line_type': 'Goblin'}, {'dir': 'LESS'},
    {'stat': ('ast', 'reb')}, {'q': 'tatum'}, {'sharp': ('Sharp aligned',)}, {'sharp': ('Sharp 54%+',)},
    {'group_alt': True},
])
def test_trimmed_reads_give_the_same_plays_as_the_whole_board(changes):
    store = seeded()
    expected = build_plays(ReadSnapshot(WholeBoard(store)), REFERENCE, params(**changes))
    store.full_board_reads = 0
    actual = build_plays(ReadSnapshot(store), REFERENCE, params(**changes))
    assert json.dumps(actual, sort_keys=True, default=str) == json.dumps(expected, sort_keys=True, default=str)
    assert expected['cards'], 'the case must return cards to prove anything'
    assert store.full_board_reads == 0


def test_the_fixture_exercises_sportsbook_comparisons():
    cards = build_plays(ReadSnapshot(seeded()), REFERENCE, params())['cards']
    info = {card['player']: card['sharp_info'] for card in cards}
    assert info['Jayson Tatum']['book_count'] >= 2
    assert info['Jalen Brunson']['line_edge']
    assert cards[0]['card']['Unused by filtering']


def test_a_board_replaced_between_reads_is_not_mixed():
    store = seeded()
    read = store.board_cards_at

    def replaced(positions):
        store.put('board', 'board', {'v4_rows': list(reversed(board()))})
        return read(positions)

    store.board_cards_at = replaced
    with pytest.raises(BoardChanged):
        build_plays(ReadSnapshot(store), REFERENCE, params())


def test_build_logs_time_and_memory_per_step(caplog):
    with caplog.at_level('INFO', logger='uvicorn.error'):
        build_plays(ReadSnapshot(seeded()), REFERENCE, params(view='model'))
    lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith('plays_step')]
    names = [line.split('name=')[1].split()[0] for line in lines]
    assert {'board_read', 'forecasts_read', 'forecasts_index', 'sources', 'filter_picks', 'shown_rows',
            'saved_quotes', 'line_checks', 'ready', 'order', 'cards', 'consensus', 'total'} <= set(names)
    assert all(' duration_ms=' in line and ' cpu_ms=' in line and ' rss_mib=' in line for line in lines)
