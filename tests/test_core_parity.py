"""Frozen inputs and outputs from the pre-extraction Streamlit computations."""

import math

import pandas as pd
import pytest

from core.combos import combo_hit_rates, combo_pattern_rows, combo_research_summary, combo_results_rows
from core.goblin import single_summary
from core.results import results_summary, standard_results_frame


@pytest.fixture
def saved_results():
    base = {
        'Player': 'Example Player', 'Platform': 'prizepicks', 'Line type': 'Standard',
        'Stat columns': ['PTS'], 'Selectable': True, 'Grade status': 'FINAL',
        'Created (UTC)': '2026-12-18T18:00Z', 'Start (UTC)': '2026-12-18T23:00Z',
        'Pick': 'MORE', 'Outcome': 'WIN', 'Estimated hit probability': '.7',
    }

    def row(key, **changes):
        return dict(base, ID=key, Event=key) | changes

    return [
        row('later', Event='win', **{'Created (UTC)': '2026-12-18T19:00Z', 'Outcome': 'LOSS'}),
        row('win'),
        row('loss', Pick='LESS', Outcome='LOSS', **{'Estimated hit probability': .55, 'Line type': 'Regular'}),
        row('invalid', Outcome='LOSS', **{'Estimated hit probability': 1.2}),
        row('tie', Outcome='TIE'),
        row('pending', Outcome='PENDING', **{'Grade status': 'PENDING'}),
        row('special', **{'Line type': 'Goblin'}),
        row('book', Platform='draftkings'),
        row('late', **{'Created (UTC)': base['Start (UTC)']}),
        row('unfinal', **{'Grade status': 'PENDING'}),
        row('pass', Pick='PASS', Selectable=False),
    ]


def test_standard_results_match_frozen_overview(saved_results):
    visible = standard_results_frame(pd.DataFrame(saved_results), saved_results)
    assert visible['ID'].tolist() == ['win', 'loss', 'invalid', 'tie', 'pending']
    summary = results_summary(visible)
    assert (summary.wins, summary.losses, summary.brier_count) == (1, 2, 2)
    assert summary.hit_rate == pytest.approx(0.3333333333333333, abs=1e-12, rel=0)
    assert summary.brier == pytest.approx(0.19625000000000004, abs=1e-12, rel=0)


def test_results_empty_and_missing_probability_match_frozen_overview(saved_results):
    frame = pd.DataFrame(saved_results).drop(columns='Estimated hit probability')
    visible = standard_results_frame(frame, saved_results)
    summary = results_summary(visible)
    assert (summary.wins, summary.losses, summary.brier_count) == (1, 2, 0)
    assert math.isnan(summary.brier)
    empty = results_summary(visible.iloc[:0])
    assert (empty.wins, empty.losses, empty.hit_rate, empty.brier_count) == (0, 0, None, 0)
    assert math.isnan(empty.brier)


def test_compact_combo_hit_rates_match_frozen_size_and_tier_order():
    day = '2026-12-18'

    def combo(tier, size=2, direction='MORE'):
        return {'day': day, 'size': size, 'legs': [
            {'card': {'Line Type': tier}, 'direction': direction} for _ in range(size)
        ]}

    combos = {
        'hit': combo('Regular'), 'miss': combo('Standard'), 'review': combo('Standard'),
        'pending': combo('Goblin', 3), 'invalid': combo('Goblin', direction='LESS'),
        'demon': combo('Demon'),
    }
    grades = {key: {'state': state} for key, state in
              [('hit', 'ALL_HIT'), ('miss', 'MISSED'), ('review', 'VOID_REVIEW')]}
    assert combo_hit_rates(combos, grades, 'Standard + Goblin', day) == [
        ('Standard', {'Players': 2, 'Full combo hits': 1, 'Misses': 1, 'Settled combos': 2,
                      'Hit rate': '50.0%', 'Pending': 0, 'Tie / DNP review': 1, 'Days': 1}),
        ('Goblin', {'Players': 2, 'Full combo hits': 0, 'Misses': 0, 'Settled combos': 0,
                    'Hit rate': '—', 'Pending': 0, 'Tie / DNP review': 0, 'Days': 0}),
        ('Standard', {'Players': 3, 'Full combo hits': 0, 'Misses': 0, 'Settled combos': 0,
                      'Hit rate': '—', 'Pending': 0, 'Tie / DNP review': 0, 'Days': 0}),
        ('Goblin', {'Players': 3, 'Full combo hits': 0, 'Misses': 0, 'Settled combos': 0,
                    'Hit rate': '—', 'Pending': 1, 'Tie / DNP review': 0, 'Days': 1}),
    ]
    assert combo_hit_rates(combos, grades, 'Standard + Goblin', '2026-12-17') == []


def test_combo_research_matches_frozen_full_cohort():
    keys = [str(i) for i in range(102)]
    day = '2026-12-18'
    legs = [
        {'forecast_id': 'win', 'direction': 'MORE', 'stat_group': 'PTS',
         'card': {'Line Type': 'Standard'}, 'event_id': 'one'},
        {'forecast_id': 'loss', 'direction': 'LESS', 'stat_group': 'AST',
         'card': {'Line Type': 'Standard'}, 'event_id': 'two'},
    ]
    records = {
        'combo': {key: {'id': key, 'day': day, 'size': 2, 'legs': legs} for key in keys},
        'combo_grade': {key: {'state': 'ALL_HIT' if key == '100' else 'MISSED'} for key in keys[:101]},
        'combo_cohort': {day: {'policies': {'balanced-v1': keys[:101], 'diverse-v1': keys[101:]}}},
        'grade': {'win': {'outcome': 'WIN'}, 'loss': {'outcome': 'LOSS'}},
    }

    class ReadOnlyStore:
        def items(self, namespace):
            return records[namespace].items()

    store = ReadOnlyStore()
    rows = combo_results_rows(store)
    assert [row['Combo ID'] for row in rows] == keys
    summary, chart = combo_research_summary(pd.DataFrame(rows))
    rate = pytest.approx(0.009900990099009901, abs=1e-12, rel=0)
    assert summary == [
        {'Players': 2, 'Policy': 'balanced-v1', 'All hit': 1, 'Missed': 100,
         'Pending / void review': 0, 'All-hit rate': rate, 'Days': 1},
        {'Players': 2, 'Policy': 'diverse-v1', 'All hit': 0, 'Missed': 0,
         'Pending / void review': 1, 'All-hit rate': None, 'Days': 1},
    ]
    assert chart.to_dict('records') == [{'Size': 2, 'Policy': 'balanced-v1', 'hit': rate}]
    assert combo_pattern_rows(store, rows) == [
        {'Pattern': label, 'Unique records': count, 'Hit / all-hit rate': hit_rate}
        for label, count, hit_rate in [
            ('Combo exposure: Separate games', 101, rate),
            ('Direction: LESS', 1, 0.0), ('Direction: MORE', 1, 1.0),
            ('Stat: AST', 1, 0.0), ('Stat: PTS', 1, 1.0), ('Tier: Standard', 2, 0.5),
        ]
    ]
    assert combo_research_summary(pd.DataFrame(rows[-1:])) == (summary[1:], None)
    assert combo_research_summary(pd.DataFrame()) == ([], None)


def test_goblin_single_summary_matches_frozen_grades():
    rows = [
        {'Grade status': status, 'Outcome': outcome, 'Estimated hit probability': probability}
        for status, outcome, probability in [
            ('FINAL', 'WIN', '.8'), ('FINAL', 'LOSS', .6), ('FINAL', 'WIN', None),
            ('FINAL', 'LOSS', -1), ('FINAL', 'TIE', .9), ('DNP', 'DNP', .9),
            ('EXCLUDED', 'WIN', .9), ('PENDING', 'WIN', .9),
        ]
    ]
    wins, losses, pending, review, brier = single_summary(rows)
    assert (wins, losses, pending, review) == (2, 2, 1, 3)
    assert brier == pytest.approx(0.19999999999999998, abs=1e-12, rel=0)
    assert single_summary([])[:4] == (0, 0, 0, 0)
    assert math.isnan(single_summary([])[4])
