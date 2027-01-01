"""Combos reads only the fields it needs, in pages, with unchanged numbers.

The Turso reader's real SQL runs against an in-memory SQLite table.
"""

import json
import sqlite3
import tracemalloc
import unittest

from core.combo_payload import build_combos, goblin_combos
from sports_api.store import TursoReader


class SqliteTurso(TursoReader):
    def __init__(self, records):
        self.db = sqlite3.connect(':memory:')
        self.db.execute('CREATE TABLE sports_records(namespace,key,payload,updated,'
                        'PRIMARY KEY(namespace,key))')
        self.db.executemany('INSERT INTO sports_records VALUES (?,?,?,?)',
                            ((ns, key, json.dumps(value), 't') for ns, key, value in records))
        self.largest = 0

    def _select(self, sql, args=(), timeout=5, **_):
        rows = self.db.execute(sql, args).fetchall()
        self.largest = max(self.largest, len(rows))
        # Turso's transport returns integers as strings.
        return [[str(cell) if isinstance(cell, int) else cell for cell in row] for row in rows]


class FullReads:
    """The previous path: the same store with the compact readers hidden."""

    def __init__(self, store):
        self.store = store

    def __getattr__(self, name):
        if name in ('combo_summaries', 'combo_grade_states', 'goblin_forecasts'):
            raise AttributeError(name)
        return getattr(self.store, name)


def combo(index, bulk):
    size = 2 + index % 5
    tiers = (['Standard'] * size, ['Goblin'] * size, ['Standard', 'Goblin'] * size,
             ['Demon'] * size, ['regular'] * size)[index % 7 % 5]
    legs = [{'forecast_id': f'f{index}-{n}', 'direction': 'MORE' if (index + n) % 3 else 'LESS',
             'card': {'Player': f'Player {n}', 'Line Type': tiers[n], 'Game': 'A vs B'},
             'ranking_model': {'version': 'v', 'evidence': [bulk] * 4}} for n in range(size)]
    return {'id': f'c{index}', 'day': f'2026-12-{1 + index % 28:02d}', 'size': size, 'legs': legs}


def records(count, bulk='x' * 40):
    for index in range(count):
        yield 'combo', f'c{index:06d}', combo(index, bulk)
        if index % 4:
            state = ('ALL_HIT', 'MISSED', 'VOID_REVIEW')[index % 3]
            yield 'combo_grade', f'c{index:06d}', {'state': state, 'legs': [{'note': bulk}] * 3}


ODD = [('combo', 'dashboard:goblin-suggestions', {'ids': ['c1']}),
       ('combo', 'no-legs', {'day': '2026-12-01', 'size': 2}),
       ('combo', 'bare-leg', {'day': '2026-12-01', 'size': 2, 'legs': [{}, {}]}),
       ('combo', 'stateless', {'day': '2026-12-02', 'size': 2, 'legs': [
           {'direction': 'more', 'card': {'Line Type': 'standard'}}] * 2}),
       ('combo_grade', 'stateless', {'wins': 1})]


class CombosMemoryTests(unittest.TestCase):
    sections = ('hit_rates', 'hit_rates_by_size')

    def test_hit_rates_match_the_full_read(self):
        store = SqliteTurso([*records(900), *ODD])
        compact = build_combos(store, None, self.sections)
        self.assertEqual(compact, build_combos(FullReads(store), None, self.sections))
        self.assertGreater(sum(row['Settled combos'] for row in compact['hit_rates']), 0)
        self.assertLessEqual(store.largest, 2000)

    def test_goblin_pairs_match_the_full_read(self):
        card = {'Player': 'A', 'Stat': 'Fantasy Score', 'Line': 20.5, 'Line Type': 'Goblin'}
        pair = {'id': 'p', 'day': '2026-12-01', 'created_at': '2026-12-01T00:00:00+00:00',
                'legs': [{'forecast_id': key, 'player': key, 'line': 20.5}
                         for key in ('full', 'bare', 'missing')]}
        store = SqliteTurso([
            ('goblin_combo', 'p', pair),
            ('forecast', 'full', {'card': card, 'result': {'projection': 25.5, 'roster': ['x']},
                                  'snapshot': {'big': 'x' * 1000}}),
            ('forecast', 'bare', {}),
        ])
        reference = __import__('datetime').datetime(2026, 12, 1, tzinfo=__import__('datetime').timezone.utc)
        self.assertEqual(goblin_combos(store, reference), goblin_combos(FullReads(store), reference))

    def test_peak_memory_at_ten_thousand_combos(self):
        # Five times the 2,010 combos counted on 2026-12-03, with bulky legs.
        store = SqliteTurso(records(10_000, 'x' * 500))
        tracemalloc.start()
        try:
            build_combos(store, None, self.sections)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 60 * 2**20, f'{peak / 2**20:.0f} MiB')


if __name__ == '__main__':
    unittest.main()
