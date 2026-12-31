"""Dashboard values come from the same calculations the Streamlit page uses."""

import json

import pandas as pd

from core.forecast_rows import RESEARCH_COLUMNS
from core.results_dashboard import brier_rating, direction_confidence, fantasy_summary, standard_prop_records
from sports_api.results_cache import DAY_VIEW_LIMIT, ResultsSnapshot, day_view
from sports_api.results_view import build_dashboard, log_key, newest_first, newest_revision


def row(i, stat='Points', pick='MORE', outcome='WIN', day='2026-12-30', probability=.6):
    values = dict.fromkeys(RESEARCH_COLUMNS)
    values.update({'ID': f'k{i}', 'Player': 'A, Player', 'Stat': stat, 'Pick': pick, 'Outcome': outcome,
                   'Grade status': 'FINAL', 'Game date': day, 'Platform': 'prizepicks', 'Line': 10.5,
                   'Actual': 12.0, 'Created (UTC)': f'{day}T10:00:00Z', 'Start (UTC)': f'{day}T2{i % 4}:00:00Z',
                   'Estimated hit probability': probability, 'Line type': 'Standard',
                   'Available sides': ['MORE', 'LESS'],
                   'Market': json.dumps({'match_method': 'teams-time-player-stat-period-line',
                                         'more': .6, 'less': .4, 'book': 'pinnacle'})})
    return values


def frame():
    return pd.DataFrame([row(0), row(1, pick='LESS', outcome='LOSS', probability=.7),
                         row(2, stat='Fantasy Score', day='2026-12-29'),
                         row(3, stat='Points + Assists + Rebounds', outcome='TIE')])


def test_dashboard_matches_shared_calculations():
    data = frame()
    body, rev = build_dashboard(data, lambda: None)
    assert (body['wins'], body['losses']) == (2, 1)
    cards = direction_confidence(data.to_dict('records'))
    assert [(r['label'], r['wins'], r['losses']) for r in body['direction']] == cards['direction']
    assert [(r['label'], r['wins'], r['losses']) for r in body['confidence']] == cards['confidence']
    assert [(r['label'], r['wins'], r['losses']) for r in body['props']] == standard_prop_records(
        data.to_dict('records'))
    assert body['fantasy']['wins'] == fantasy_summary(data[data['Stat'] == 'Fantasy Score'])['wins'] == 1
    assert [d['date'] for d in body['daily']] == ['2026-12-29', '2026-12-30']
    assert body['sharp'] and body['players'] == {'A, Player': sorted(body['players']['A, Player'])}
    assert len(rev) == 12
    json.dumps(body, allow_nan=False)


def test_empty_selection_has_no_rates():
    body, _ = build_dashboard(frame().iloc[0:0], lambda: None)
    assert (body['wins'], body['hit_rate'], body['brier'], body['fantasy'], body['daily']) == (0, None, None, None, [])
    assert body['brier_label'] == brier_rating(float('nan'))[0]


def test_newest_first_is_latest_start_with_saved_order_for_ties():
    data = pd.DataFrame({'ID': ['a', 'b', 'c', 'd'],
                         'Start (UTC)': ['2026-12-01T00:00:00Z', '2026-12-03T00:00:00+00:00', None,
                                         '2026-12-03T00:00:00Z']})
    assert list(newest_first(data)['ID']) == ['b', 'd', 'a', 'c']
    assert newest_revision('x') != 'x'
    assert log_key({'date': 'd', 'sort': 'newest', 'fmt': 'obj'}) == log_key({'date': 'd'})


def test_day_views_are_filtered_reused_and_bounded():
    snapshot = ResultsSnapshot('r', frame())
    view = day_view(snapshot, '2026-12-29')
    assert list(view.frame['ID']) == ['k2'] and view.revision == 'r'
    assert day_view(snapshot, '2026-12-29') is view
    for day in range(1, DAY_VIEW_LIMIT + 3):
        day_view(snapshot, f'2026-11-{day:02d}')
    assert len(snapshot.days) == DAY_VIEW_LIMIT
