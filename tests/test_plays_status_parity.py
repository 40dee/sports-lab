"""Frozen board and status outputs from the pre-extraction Streamlit paths."""

import pandas as pd

from core.plays import board_market_records, board_pick_records, play_card_data
from core.slate import slate_day
from core.status import board_preparation_counts, board_status_label, grading_status_records


def timestamp(value):
    return pd.to_datetime(value, utc=True, errors='coerce')


class SavedRecords:
    def __init__(self, records):
        self.records = records

    def get(self, namespace, key):
        return self.records.get((namespace, key))


def test_saved_play_filter_and_card_match_frozen_outputs():
    start = '2026-12-21T03:00:00Z'
    base = {'Player': 'Example', 'Platform': 'prizepicks', 'Line Type': 'Regular',
            'Decoded': True, 'Fixture ID': 'one', 'Line': 20.5, 'Start (UTC)': start}
    duplicate = dict(base, Source='later')
    goblin = dict(base, **{'Line Type': 'Goblin', 'Line': 18.5})
    sportsbook = dict(base, Platform='draftkings')
    other_stat = dict(base, Player='Rebounds', Stat='REB')
    rows = [base, duplicate, goblin, sportsbook, other_stat]
    markets = lambda card: [card.get('Stat', 'PTS')]
    records = board_market_records(
        rows, set(), 'Plays', 'All', 'Points', 'PrizePicks', '', 'All upcoming',
        utc_timestamp=timestamp, market_columns=markets, today_pregame=lambda value: value == start,
        fantasy_weights=lambda _: None, ui_name=str,
        market_signature=lambda item: (item['Fixture ID'], item['Line']),
    )
    assert records == [base, goblin]
    result = {'direction': 'MORE', 'projection': 22.3, 'estimated_hit_probability': .57}
    forecast = {'result': result}
    forecasts = {20.5: forecast, 18.5: {'result': {'direction': 'LESS'}}}
    assert board_pick_records(
        records, forecasts, 'All', 'All', 'All',
        saved_prediction=lambda saved, card: saved[card['Line']],
        fantasy_weights=lambda _: None, market_columns=markets,
    ) == [base]
    assert play_card_data(
        base, forecast, {}, {}, SavedRecords({}), '',
        player_health_key=lambda _: 'example', ui_number=float, identity=lambda _: 'one',
        pick_display_label=lambda *_: '↑ MORE', model_direction_label=lambda _: '↑ MORE',
        pick_is_selectable=lambda *_: True, line_freshness=lambda *_, **__: (True, 'Verified'),
        fantasy_weights=lambda _: None, pick_side_note=lambda *_: '', consensus_edge_info=lambda *_: {},
    ) == {
        'result': result, 'direction': 'MORE', 'direction_class': 'more', 'direction_text': '↑ MORE',
        'projection': 22.3, 'probability': .513, 'line': 20.5, 'line_text': '20.5',
        'tier': 'Regular', 'tier_label': 'Regular', 'proj_text': '22.30', 'prob_text': '51%',
        'prob_label': 'Est. hit', 'footer': ['Verified · Estimates experimental'], 'sharp_info': {},
    }


def test_board_and_grading_status_match_frozen_worker_records():
    day = '2026-12-20'
    start = '2026-12-20T22:30:00Z'
    preparation = {'run_at': '2026-12-20T22:32:00Z', 'total': 42, 'ready': 30}
    run = {'stage': 'preparing', 'started_at': start}
    attempt = {'state': 'partial', 'grading': {'graded': 7, 'remaining': 5}}
    success = {'state': 'complete', 'finished_at': start}
    records = {
        ('board_run', day): run, ('preparation', 'last'): preparation,
        ('grade_run', 'worker_latest'): attempt, ('grade_run', 'worker_last_success'): success,
    }
    store = SavedRecords(records)
    assert slate_day('2026-12-21T03:00:00Z') == day
    assert board_status_label(store, slate_day=lambda: day, utc_timestamp=timestamp) == 'Preparing picks · 30/42'
    assert board_preparation_counts(preparation, run, utc_timestamp=timestamp) == (42, 30)
    assert board_preparation_counts(dict(preparation, run_at='2026-12-20T21:00:00Z'), run,
                                    utc_timestamp=timestamp) is None
    assert grading_status_records(store) == (attempt, success)
    records['board_run', day] = {'stage': 'finished', 'finished_at': start,
                                'board_scan_at': start, 'import_complete': False}
    records['coverage', day] = {'board_scan_at': start, 'ready': 30}
    assert board_status_label(store, slate_day=lambda: day, utc_timestamp=timestamp) == (
        'Saved board · 30 projections · Partial feed · 02:30 PM PT'
    )
