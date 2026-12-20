"""Status data from the existing worker records for the Pacific slate."""

import os

import pandas as pd

from core.forecast_rows import utc_timestamp


STAT_LABELS = {
    'pts': 'Points', 'reb': 'Rebounds', 'ast': 'Assists',
    '3pm': '3PM', 'pra': 'PRA', 'fantasy': 'Fantasy Score',
}
FILTERS = {
    'views': ['model', 'all'],
    'stats': list(STAT_LABELS),
    'line_types': ['Standard', 'Goblin'],
    'directions': ['MORE', 'LESS'],
    'sharp': ['All', 'Sharp aligned', 'Sharp 54%+'],
}
STALE_THRESHOLD = 4500


def status_keys(day):
    return (
        ('board_run', day), ('automation', day), ('coverage', day),
        ('preparation', 'last'), ('grade_run', 'worker_latest'),
        ('grade_run', 'worker_last_success'), ('nba_schedule_status', day),
    )


def worker_status(records, day, digest):
    run = records.get(('board_run', day)) or {}
    automation = records.get(('automation', day)) or {}
    preparation = records.get(('preparation', 'last')) or {}
    attempt = records.get(('grade_run', 'worker_latest'))
    success = records.get(('grade_run', 'worker_last_success')) or {}
    schedule = records.get(('nba_schedule_status', day)) or {}
    schedule_count = schedule.get('games_total')
    verified = (schedule.get('day') == day and schedule.get('verified') is True
                and type(schedule_count) is int and schedule_count >= 0)

    run_start = utc_timestamp(run.get('started_at'))
    prep_start = utc_timestamp(preparation.get('run_at'))
    prepared = (run.get('stage') == 'finished' and preparation.get('state') == 'complete'
                and pd.notna(run_start) and pd.notna(prep_start) and prep_start >= run_start)
    markers = {
        'board': run.get('finished_at'),
        'grade': success.get('finished_at'),
        'automation': automation.get('last_run'),
    }
    return {
        'snap': digest(list(markers.values())),
        **{f'{key}_snap': value for key, value in markers.items()},
        'stale_threshold_seconds': STALE_THRESHOLD,
        'import_complete': run.get('import_complete') is True,
        'preparation_complete': bool(prepared),
        'coverage': records.get(('coverage', day)),
        'empty_slate': schedule_count == 0 if verified else None,
        'last_worker_run': {'board': run or None, 'grading': attempt, 'automation': automation or None},
        'last_error': {'grading': attempt} if attempt and attempt.get('state') == 'error'
                      else automation.get('errors') or None,
        'read_only': True,
        'versions': {'code': os.getenv('HF_COMMIT_SHA'), 'config': digest(FILTERS)},
        'filters': FILTERS,
    }


def with_ages(status, reference):
    ages = {}
    for key in ('board', 'grade', 'automation'):
        stamp = utc_timestamp(status[f'{key}_snap'])
        ages[key] = max(0, int((reference - stamp).total_seconds())) if pd.notna(stamp) else None
    age = ages['board']
    return {**status, 'ages': ages, 'snap_age_seconds': age,
            'is_stale': age is not None and age > STALE_THRESHOLD}
