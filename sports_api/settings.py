"""Settings panels backed exclusively by saved records."""

from dataclasses import dataclass
import os

from api_credit_dashboard import prizepicks_remaining
from injury_news import card_news_key, read_live_posts
from line_edges import saved_quotes
from model_comparison import collect, summarize
import pandas as pd

from core.forecast_rows import research_rows, utc_timestamp
from core.play_evidence import board_live_injuries, player_health_key, today_pregame
from core.results import standard_results_frame
from core.settings_reports import (
    audit_pending_detail, calculate_moved_line_picks, moved_line_quote_reference, moved_line_results,
)
from core.slate import slate_day
from sports_api.combo_research import build_combo_research


@dataclass(frozen=True)
class Panel:
    id: str
    title: str
    kind: str
    namespaces: tuple[str, ...]


PANELS = (
    Panel('board-status', 'Board status', 'kv',
          ('board', 'board_run', 'board_run_history', 'coverage', 'automation', 'preparation', 'input_health')),
    Panel('api-credits', 'API credits', 'kv', ('request_budget', 'automation', 'board_run')),
    Panel('backups', 'Backups', 'kv', ('board',)),
    Panel('moved-line-ev', 'Moved-Line +EV', 'table', ('board', 'source', 'health', 'injury_news')),
    Panel('moved-line-performance', 'Moved-Line Performance', 'kv', ('moved_line_tracker', 'grade', 'forecast')),
    Panel('model-comparison', 'Model comparison', 'kv',
          ('forecast', 'grade', 'monte_carlo_results', 'shadow_hybrid', 'shadow_mc_v2_forecasts')),
    Panel('builder-tools', 'Builder tools & exclusions', 'table', ('combo_suggestions',)),
    Panel('combo-research-history', 'Combo research history', 'kv', ('combo', 'combo_grade', 'grade', 'combo_cohort')),
    Panel('grading-audits', 'Grading audits', 'table', ('forecast', 'grade', 'audit_error', 'grade_run')),
    Panel('workflow-diagnostics', 'Workflow diagnostics', 'kv', ('maintenance', 'grade_run', 'audit_error')),
)
PANEL_BY_ID = {panel.id: panel for panel in PANELS}
TOOLS = {'moved-line-ev', 'model-comparison', 'grading-audits', 'combo-research-history'}


def public_config():
    try:
        cap = int(os.getenv('PRIZEPICKS_DAILY_REQUEST_CAP', '10'))
        if not 1 <= cap <= 100:
            cap = 10
    except ValueError:
        cap = 10
    return {'slate_timezone': 'America/Los_Angeles', 'board_interval_minutes': 75,
            'combo_leg_sizes': [2, 3, 4, 5, 6], 'prizepicks_daily_request_cap': cap,
            'results_page_size': 25, 'verified_quote_seconds': {'final_hour': 1800, 'earlier': 7200}}


def settings_shell(status):
    return {'config': public_config(), 'versions': status['versions'],
            'last_worker_run': status['last_worker_run'], 'last_error': status['last_error'],
            'read_only': True}


def board_status(store, day):
    run = store.get('board_run', day) or {}
    history = [record for _, record in store.items('board_run_history')
               if record.get('day') == day and record.get('started_at') != run.get('started_at')]
    board = store.get('board', 'board') or {}
    return {'board_scan_at': board.get('v4_scan_at'), 'run': run or None,
            'coverage': store.get('coverage', day), 'preparation': store.get('preparation', 'last'),
            'input_health': store.get('input_health', 'latest'),
            'history': sorted(history, key=lambda record: record.get('started_at', ''), reverse=True)[:5]}


def api_credits(store, day):
    cap = public_config()['prizepicks_daily_request_cap']
    available = prizepicks_remaining(store, day, cap)
    stamps = [utc_timestamp(record.get('import_finished_at')) for _, record in store.items('board_run')
              if record.get('import_complete') is True and record.get('stage') in ('preparing', 'finished')]
    stamps = [stamp for stamp in stamps if pd.notna(stamp)]
    return {'prizepicks_daily_cap': cap, 'prizepicks_remaining': available,
            'last_successful_pull': max(stamps).isoformat() if stamps else None}


def moved_line_ev(store, reference):
    day = slate_day(reference)
    rows = (store.get('board', 'board') or {}).get('v4_rows') or []
    health = (store.get('health', day) or {}).get('players') or {}
    injuries = board_live_injuries(rows, read_live_posts(store), reference)
    cards = [card for card in rows if card.get('Decoded')
             and today_pregame(card.get('Start (UTC)'), reference)
             and injuries.get(card_news_key(card)) != 'OUT'
             and not (health.get(player_health_key(card)) or {}).get('blocked')]
    cached_quotes = saved_quotes(store, day)[0] if cards else []
    quote_reference = moved_line_quote_reference(cards, rows, cached_quotes, reference)
    picks = calculate_moved_line_picks(cards, rows, cached_quotes, quote_reference)
    return [{'card': card, **values} for _, (card, values) in picks]


def moved_line_performance(store, reference):
    frame = moved_line_results(store, reference)
    return {'overall': summarize(frame),
            'direction': {side: summarize(frame[frame.Direction.eq(side)]) for side in ('MORE', 'LESS')},
            'stat': {stat: summarize(frame[frame.Stat.eq(stat)]) for stat in ('PTS', 'PRA')}}


def model_comparison(store):
    frame, invalid, historical = collect(
        research_rows(store), dict(store.items('grade')), dict(store.items('monte_carlo_results')),
        dict(store.items('shadow_hybrid')), dict(store.items('shadow_mc_v2_forecasts')),
    )
    return {'rows': frame.to_dict('records'), 'invalid': invalid, 'historical': historical,
            'summary': {model: summarize(group) for model, group in frame.groupby('Model')}}


def grading_audits(store, reference, filters):
    rows = research_rows(store)
    if not rows:
        return []
    frame = pd.DataFrame(rows)
    if filters.get('scope') == 'standard':
        frame = standard_results_frame(frame, rows)
    if filters.get('date'):
        frame = frame[frame['Game date'].eq(filters['date'])]
    errors, checks = dict(store.items('audit_error')), dict(store.items('grade_run'))
    output = []
    for row in frame.to_dict('records'):
        reason, retry = audit_pending_detail(row, errors, checks, reference)
        output.append({**row, 'Pending reason': reason, 'Retry after (UTC)': retry})
    return output


def panel_data(store, panel_id, reference, filters):
    from collections import Counter

    day = slate_day(reference)
    if panel_id == 'board-status':
        return board_status(store, day)
    if panel_id == 'api-credits':
        return api_credits(store, day)
    if panel_id == 'backups':
        return {'board': store.get('board', 'board')}
    if panel_id == 'moved-line-ev':
        return moved_line_ev(store, reference)
    if panel_id == 'moved-line-performance':
        return moved_line_performance(store, reference)
    if panel_id == 'model-comparison':
        return model_comparison(store)
    if panel_id == 'builder-tools':
        basis = filters.get('basis', 'research')
        suffix = ':research' if basis == 'research' else ''
        saved = store.get('combo_suggestions', day + ':standard' + suffix) or {}
        reasons = Counter(saved.get('excluded') or {})
        return [{'Reason': key, 'Lines excluded': count} for key, count in reasons.most_common()]
    if panel_id == 'combo-research-history':
        return build_combo_research(store, ('summary', 'frozen', 'suggestions'))
    if panel_id == 'grading-audits':
        return grading_audits(store, reference, filters)
    if panel_id == 'workflow-diagnostics':
        return {'maintenance': store.get('maintenance', 'last'),
                'grading': store.get('grade_run', 'worker_latest'),
                'grading_success': store.get('grade_run', 'worker_last_success'),
                'unresolved': [{'Forecast ID': key, **record} for key, record in store.items('audit_error')
                               if not record.get('resolved') and not record.get('legacy_retired')]}
    raise KeyError(panel_id)
