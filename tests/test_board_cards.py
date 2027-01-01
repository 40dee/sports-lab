import json
import sqlite3
from datetime import datetime, timezone

from core.forecast_rows import identity
from core.play_evidence import line_freshness, pick_offered_sides, player_health_key
from sports_api.board import ReadSnapshot
from sports_api.store import TursoReader


class SqliteReader(TursoReader):
    def __init__(self):
        self.db = sqlite3.connect(':memory:')
        self.db.execute('CREATE TABLE sports_records (namespace TEXT, key TEXT, payload TEXT, updated TEXT,'
                        ' PRIMARY KEY(namespace,key))')

    def put(self, namespace, key, value, updated='2026-12-31T00:00:00+00:00'):
        self.db.execute('REPLACE INTO sports_records VALUES (?,?,?,?)',
                        (namespace, key, json.dumps(value), updated))

    def _select(self, sql, args=(), timeout=5, **_):
        return [list(row) for row in self.db.execute(sql, args)]


def test_board_cards_match_the_full_board_filtered_to_prizepicks():
    cards = [
        {'Platform': 'prizepicks', 'Player': 'A', 'Line': 10.5, 'Available Sides': ['MORE'], 'Decoded': True,
         'Fixture ID': 7, 'Extra': 'x' * 100, 'Start (UTC)': '2026-12-31T03:00:00+00:00'},
        {'Platform': 'pinnacle', 'Player': 'A', 'Line': 11.5},
        {'Platform': 'PrizePicks', 'Player': 'B', 'Line': None, 'Decoded': False},
    ]
    store = SqliteReader()
    store.put('board', 'board', {'v4_rows': cards, 'v4_scan_at': 'now'})
    trimmed = ReadSnapshot(store).prizepicks_board_cards()
    assert [card['Player'] for card in trimmed] == ['A', 'B']
    for full, card in zip((cards[0], cards[2]), trimmed):
        for check in (identity, player_health_key, pick_offered_sides, line_freshness):
            args = (datetime(2026, 12, 31, tzinfo=timezone.utc),) if check is line_freshness else ()
            assert check(card, *args) == check(full, *args)
        assert ('Available Sides' in card) == ('Available Sides' in full)
        assert 'Extra' not in card
    assert ReadSnapshot(SqliteReader()).prizepicks_board_cards() == []


def test_change_stamp_sees_adds_and_deletes_everywhere_and_rewrites_outside_large_namespaces():
    store = SqliteReader()
    stamp = lambda: store.change_stamp('combo', 'board_run', 'source')
    later = '2026-12-31T00:00:01+00:00'
    store.put('combo', 'a', {})
    store.put('board_run', 'day', {})
    first = stamp()
    store.put('source', 'unrelated', {})
    store.put('combo', 'a', {}, later)
    assert stamp() == first
    store.put('combo', 'b', {})
    added = stamp()
    store.put('board_run', 'day', {}, later)
    rewritten = stamp()
    store.db.execute("DELETE FROM sports_records WHERE key='b'")
    assert len({first, added, rewritten, stamp()}) == 4


def test_counting_large_namespaces_uses_only_the_index():
    store = SqliteReader()
    plan = store.db.execute('EXPLAIN QUERY PLAN SELECT namespace, COUNT(*) FROM sports_records '
                            "WHERE namespace IN ('combo','forecast') GROUP BY namespace").fetchall()
    assert 'COVERING INDEX' in str(plan)
