"""Read-only worker status and board coverage computations."""

import pandas as pd

from core.slate import SLATE_TIMEZONE


def board_status_label(store, *, slate_day, utc_timestamp):
    run=store.get('board_run',slate_day()) or {}
    stage=run.get('stage')
    coverage=store.get('coverage',slate_day()) or {}
    if stage=='importing':
        progress=store.get('board_download',slate_day()) or {}
        total=progress.get('games_total')
        label='Importing board'+(f" · {progress.get('games_done',0)}/{total} games" if total else '')
    elif stage=='preparing':
        progress=store.get('preparation','last') or {}
        began,started=utc_timestamp(progress.get('run_at')),utc_timestamp(run.get('started_at'))
        current=pd.notna(began) and pd.notna(started) and began>=started
        label='Preparing picks'+(f" · {progress.get('ready',0)}/{progress['total']}" if current and progress.get('total') else '')
    elif stage=='finished':
        label='Saved board'
        if coverage.get('board_scan_at')==run.get('board_scan_at') and coverage.get('ready') is not None:
            label+=f" · {coverage['ready']} projections"
        if not run.get('import_complete'):label+=' · Partial feed'
        stamp=utc_timestamp(run.get('finished_at'))
        if pd.notna(stamp):label+=' · '+stamp.tz_convert(SLATE_TIMEZONE).strftime('%I:%M %p PT')
    elif stage=='failed':label='Worker interrupted · See Settings'
    else:label='Waiting for saved board'
    return label


def grading_status_records(store):
    attempt = store.get('grade_run', 'worker_latest') or {}
    success = store.get('grade_run', 'worker_last_success') or {}
    return attempt, success


def board_preparation_counts(preparation, record, *, utc_timestamp):
    began,run_start=utc_timestamp(preparation.get('run_at')),utc_timestamp(record.get('started_at'))
    if pd.notna(began) and pd.notna(run_start) and began>=run_start and preparation.get('total'):
        count=preparation['total'];ready=preparation.get('ready',0)
        return count, ready
    return None


def board_coverage_data(wf, board, reference=None, *, combo_clock, forecast_index,
                        saved_forecast_records, market_columns, slate_day, market_signature,
                        now, saved_prediction, identity, today_pregame, encode):
    current=combo_clock(reference)
    index = forecast_index(saved_forecast_records(wf.store,current,coverage=True))
    statuses = dict(wf.store.items('calculation_status'))
    cards = {}
    for card in board.get('v4_rows') or []:
        if str(card.get('Platform','')).lower()=='draftkings':continue
        start = pd.to_datetime(card.get('Start (UTC)'), utc=True, errors='coerce')
        if card.get('Decoded') and market_columns(card) and pd.notna(start) and slate_day(start) == slate_day(current):
            cards.setdefault(market_signature(card), card)
    report = {'checked_at': now(), 'board_scan_at':board.get('v4_scan_at'), 'imported': len(cards), 'ready': 0,
              'upcoming_pending': 0, 'upcoming_unavailable': 0, 'missed_start': 0}
    for card in cards.values():
        frozen = saved_prediction(index, card)
        created = pd.to_datetime((frozen or {}).get('created_at'), utc=True, errors='coerce')
        start = pd.to_datetime(card['Start (UTC)'], utc=True)
        if frozen and pd.notna(created) and created < start:
            report['ready'] += 1
        elif (statuses.get(identity(card)) or {}).get('Status') == 'Unavailable':
            # An already-skipped market stays skipped after tipoff; it must
            # not turn into a missed deadline that hides all remaining games.
            report['upcoming_unavailable'] += 1
        elif not today_pregame(card['Start (UTC)'],current):
            report['missed_start'] += 1
        else:
            report['upcoming_pending'] += 1
    if report['upcoming_pending'] and not getattr(wf.store,'ui_read_projection',False):
        full_index=forecast_index(saved_forecast_records(wf.store))
        differences=[]
        for card in cards.values():
            if saved_prediction(index,card):
                continue
            frozen=saved_prediction(full_index,card)
            if frozen:
                differences.append({'player':card.get('Player'),'platform':card.get('Platform'),
                    'line':card.get('Line'),'board_start':card.get('Start (UTC)'),
                    'frozen_start':(frozen.get('card') or {}).get('Start (UTC)'),
                    'created_at':frozen.get('created_at'),'event_id':frozen.get('event_id'),
                    'same_market':market_signature(card)==market_signature(frozen.get('card') or {})})
        print('SPORTS_LAB_COVERAGE_DIAGNOSTIC',encode({'scoped_missing':report['upcoming_pending'],
            'found_in_history':len(differences),'samples':differences[:8]}),flush=True)
    return current, report


def combo_board_readiness(store, reference=None, *, combo_clock, slate_day, utc_timestamp, board_coverage):
    """Release frozen rows independently; individual pick checks remain mandatory."""
    current=combo_clock(reference)
    run=store.get('board_run',slate_day(current)) or {}
    if run.get('stage') not in ('importing','preparing','finished','failed'):
        return False,'Waiting for a recorded board worker pass.'
    board=store.get('board','board') or {}
    from types import SimpleNamespace
    # Recompute against the current board, never an older completion snapshot.
    # This only reads saved projections; it makes no provider requests.
    coverage=(store.get('coverage',slate_day(current)) or {}) if getattr(store,'ui_read_projection',False) else {}
    verified=utc_timestamp(coverage.get('checked_at'))
    finished=utc_timestamp(run.get('finished_at'))
    if (coverage.get('board_scan_at')!=board.get('v4_scan_at') or pd.isna(verified)
            or (run.get('stage')=='finished' and (pd.isna(finished) or verified<finished))):
        coverage=board_coverage(SimpleNamespace(store=store),board,reference=current)
    if not coverage.get('imported') or not coverage.get('ready'):
        return False,'Waiting for a usable frozen pregame projection.'
    unfinished=coverage.get('upcoming_pending',0)+coverage.get('missed_start',0)
    if unfinished or not run.get('import_complete') or run.get('stage')!='finished':
        return True,('Showing ready projections; unfinished games and lines are excluded '
                     'while background preparation continues. Board coverage: '
                     +str(coverage['ready'])+'/'+str(coverage['imported'])+' ready.')
    return True,'Ready projections available; unavailable projections excluded.'
