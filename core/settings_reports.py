"""Saved read-only diagnostics shared by Streamlit and the API."""

import pandas as pd

from core.forecast_rows import market_columns, market_signature, utc_timestamp
from core.play_evidence import combo_clock, forecast_index, pick_offered_sides, saved_prediction, ui_number
from core.play_markets import engine_no_vig
from core.slate import slate_day


def audit_pending_detail(row, errors, checks, current=None):
    """Describe saved evidence only; never fetch a boxscore while browsing."""
    if row.get('Outcome') != 'PENDING':
        return '', ''
    current = pd.Timestamp.now(tz='UTC') if current is None else current
    start = pd.to_datetime(row.get('Start (UTC)'), utc=True, errors='coerce')
    if pd.isna(start):
        return 'Missing or invalid game start — needs review', ''
    if start > current:
        return 'Game has not started', ''
    key = str(row.get('ID', ''))
    error = errors.get(key) or {}
    if error and not error.get('resolved'):
        reason = str(error.get('reason') or 'Statistics could not be retrieved')
        label = reason if reason.startswith('Final game: ') else 'Data unavailable: ' + reason
        return label, str(error.get('retry_after') or '')
    check = checks.get('pending:' + key) or {}
    if check.get('reason') == 'not_final':
        return 'Game not final at last check', ''
    return 'Awaiting a recorded game-status check', ''


def moved_line_results(store, reference=None):
    records = list(store.items('moved_line_tracker'))
    grades = dict(store.items('grade')) if records else {}
    forecast_indexes = {}
    reference = combo_clock(reference)
    rows = []
    for _, pick in records:
        card = pick['card']
        start = utc_timestamp(card.get('Start (UTC)'))
        direction = pick['direction']
        probability = pick['probability']
        grade = grades.get(pick['forecast_id']) or {}
        event_id = pick.get('event_id')
        if not grade and not event_id and pd.notna(start) and start <= reference:
            # Forecast preparation may have happened after the filter was opened.
            day = slate_day(start)
            if day not in forecast_indexes:
                reader = getattr(store, 'coverage_forecast_items', None)
                forecasts = reader(day) if callable(reader) else store.items('forecast')
                forecast_indexes[day] = forecast_index(forecasts)
            frozen = saved_prediction(forecast_indexes[day], card) or {}
            event_id = frozen.get('event_id')
            grade = grades.get(frozen.get('id')) or {}

        outcome, exclusion = 'Pending', ''
        if event_id and grade.get('event_id') and str(grade['event_id']) != str(event_id):
            grade = {}
        if grade.get('status') == 'FINAL':
            actual = ui_number(grade.get('actual'))
            if actual is not None:
                line = pick['prizepicks_line']
                if abs(actual - line) < 1e-9:
                    outcome, exclusion = 'Excluded', 'Tie'
                else:
                    outcome = 'Win' if (actual > line) == (direction == 'MORE') else 'Loss'
        elif grade.get('status') == 'DNP':
            outcome, exclusion = 'Excluded', 'DNP'
        elif grade.get('status') == 'EXCLUDED' and grade.get('outcome') == 'EXCLUDED_INSUFFICIENT_EVIDENCE':
            outcome, exclusion = 'Excluded', 'Insufficient evidence'
        rows.append({'Stat': pick['stat'], 'Direction': direction, 'Probability': probability,
                     'Raw': probability, 'Outcome': outcome, 'Exclusion': exclusion})
    return pd.DataFrame(rows, columns=['Stat', 'Direction', 'Probability', 'Raw', 'Outcome', 'Exclusion'])


def moved_line_quote_reference(cards, rows, saved_rows, reference):
    from itertools import chain
    from line_edges import stamp

    # The cache key stays stable until a quote becomes eligible. Keep future
    # timestamps out and use the real clock separately to exclude live games.
    latest = pd.Timestamp(reference).floor('D')
    embedded = chain.from_iterable(card.get('Sportsbook Quotes') or [] for card in cards)
    for quote in chain(rows, saved_rows, embedded):
        if str(quote.get('Platform', '')).lower() != 'pinnacle':
            continue
        observed = stamp(quote.get('Odds checked (UTC)'))
        captured = stamp(quote.get('Provider fetched at'))
        if observed and captured:
            available = max(observed, captured)
            if latest < available <= reference:
                latest = available
    return latest


def calculate_moved_line_picks(cards, rows, saved_rows, quote_reference, *, compare=engine_no_vig,
                               columns_for=market_columns, signature_for=market_signature,
                               sides_for=pick_offered_sides):
    from line_edges import experimental_moved_line
    from market_compare import matchup_key
    from team_normalization import normalize_team

    games = {}
    for quote in rows + saved_rows:
        games.setdefault(matchup_key(quote.get('Game'), normalize_team), []).append(quote)
    picks = {}
    for card in cards:
        game = matchup_key(card.get('Game'), normalize_team)
        estimate = experimental_moved_line(
            card, games.get(game, []), quote_reference, compare,
            columns_for(card), sides_for(card),
        )
        if estimate:
            picks[signature_for(card)] = (card, {
                'Side': estimate['side'],
                'PrizePicks line': float(card['Line']), 'Pinnacle line': estimate['book_line'],
                'Hit if no push': estimate['probability'], 'Push': estimate['push'],
            })
    return sorted(picks.items(), key=lambda item: item[1][1]['Hit if no push'], reverse=True)
