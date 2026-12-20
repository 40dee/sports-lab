"""Shared validation and grading of saved combo evidence."""

import pandas as pd

from core.forecast_rows import fantasy_weights, identity, market_columns, utc_timestamp
from core.play_evidence import combo_clock, line_freshness, pick_is_selectable, player_health_key, ui_number
from core.slate import slate_day


def combo_stat_key(card):
    return ('FANTASY',) if fantasy_weights(card) else tuple(sorted(set(market_columns(card) or ())))


def combo_spread_allowed(value):
    spread = ui_number(value)
    return spread is not None and abs(spread) < 10


def combo_leg_eligible(card, probability):
    tier = str(card.get('Line Type', '')).strip().lower()
    p = ui_number(probability)
    return bool(tier in ('standard', 'regular') and p is not None and .50 <= p <= .60
                and combo_stat_key(card))


def combo_event_id(leg):
    value = str(leg.get('event_id') or '').strip()
    return value if value.lower() not in ('none', 'null', 'nan', 'unknown') else ''


def combo_edge_pair_allowed(a, b):
    key_a = str(a['card'].get('Stat Key') or '').strip().lower()
    key_b = str(b['card'].get('Stat Key') or '').strip().lower()
    return (combo_event_id(a) != combo_event_id(b)
            and not (key_a and key_a == key_b)
            and combo_stat_key(a['card']) != combo_stat_key(b['card']))


def combo_rules_version():
    return 'proven-edges-v3'


def combo_selection_revision():
    return 'cross-game-unique-stat-50-to-60-spread-under-10'


def combo_selection_valid(legs):
    return (all(combo_event_id(leg) and leg.get('team_id')
                and combo_leg_eligible(leg['card'], leg.get('model_probability'))
                and combo_spread_allowed(leg.get('home_spread')) for leg in legs)
            and len({str(leg['team_id']) for leg in legs}) == len(legs)
            and all(combo_edge_pair_allowed(a, b) for i, a in enumerate(legs) for b in legs[i+1:]))


def combo_directional_grade(combo, grades, reference=None):
    outcomes = []
    for leg in combo['legs']:
        grade = grades.get(leg['forecast_id']) or {}
        outcome = grade.get('outcome','PENDING')
        # Never turn unresolved data into a loss or guess a platform reboot.
        if outcome not in ('WIN','LOSS','TIE','DNP'): outcome = 'PENDING'
        outcomes.append({'forecast_id':leg['forecast_id'],'outcome':outcome,
            'actual':grade.get('actual') if outcome in ('WIN','LOSS','TIE') else None})
    pending = sum(x['outcome']=='PENDING' for x in outcomes)
    voids = sum(x['outcome'] in ('DNP','TIE') for x in outcomes)
    losses = sum(x['outcome']=='LOSS' for x in outcomes)
    state = 'PENDING' if pending else 'VOID_REVIEW' if voids else 'ALL_HIT' if not losses else 'MISSED'
    return {'state':state,'wins':sum(x['outcome']=='WIN' for x in outcomes),
        'losses':losses,'pending':pending,'voids':voids,'legs':outcomes,
        'graded_at':combo_clock(reference).isoformat(),
        'note':'Model direction results; PrizePicks DNP, reboot and payout settlement can differ.'}


def combo_live_check(store, combo, reference=None, *, board_ready):
    from injury_news import card_news_key, live_status_for, read_live_posts

    if (combo.get('rules_version') != combo_rules_version()
            or combo.get('selection_revision') != combo_selection_revision()
            or not combo_selection_valid(combo['legs'])):
        return False, 'Rebuild needed under the current Proven Edges combo rules.'
    allowed,note=board_ready(store,reference)
    if not allowed:return False,note
    current = combo_clock(reference)
    news_posts = read_live_posts(store)
    if any(live_status_for(news_posts, *card_news_key(leg['card']), current) == 'OUT'
           for leg in combo['legs']):
        return False, 'A player was ruled out by Bluesky injury news.'
    board = store.get('board','board') or {}
    if len({str(leg['team_id']) for leg in combo['legs']}) != len(combo['legs']):
        return False,'Rebuild needed: each player must be from a different team.'
    cards = {identity(c):c for c in board.get('v4_rows') or []}
    health = (store.get('health',slate_day(current)) or {}).get('players') or {}
    line_checks=dict(store.items('odds_refresh'))
    for leg in combo['legs']:
        old = leg['card']
        start = utc_timestamp(old.get('Start (UTC)'))
        if pd.isna(start) or (start-current).total_seconds() < 300:
            return False, 'Locked: a recorded game has started or is within five minutes.'
        card = cards.get(identity(old))
        if card is None or card.get('Start (UTC)') != old.get('Start (UTC)'):
            return False, 'Review needed: line, tier, schedule or board presence changed.'
        if not line_freshness(card,current,line_checks)[0]:return False,'Review needed: line source is missing or stale.'
        if not pick_is_selectable(card, {'direction':leg['direction']}):
            return False, 'Review needed: the selected direction is no longer verified.'
        h = health.get(player_health_key(card)) or {}
        checked = utc_timestamp(h.get('checked_at'))
        if (pd.isna(checked) or not 0 <= (current-checked).total_seconds()<=3600
                or not h.get('injuries_available') or h.get('blocked')
                or str(h.get('player_id')) != leg['player_id']
                or str(h.get('team_id')) != leg['team_id']
                or any(str(s).lower() in ('out','suspended','doubtful','questionable','day-to-day','day to day') for s in h.get('statuses') or [])):
            return False, 'Review needed: player availability check changed or expired.'
    return True, 'Saved board and recent roster/injury checks match. Confirm the live entry in PrizePicks.'


def combo_money_result(entry,grade):
    if entry.get('platform_confirmed_at'):
        amount=float(entry['platform_return'])
        return {'Status':'Platform-confirmed','Stake':entry['stake'],'Return':amount,'Profit':round(amount-entry['stake'],2)}
    if grade['state'] in ('PENDING','VOID_REVIEW'):
        return {'Status':'Pending games' if grade['state']=='PENDING' else 'Platform settlement required: tie / DNP',
                'Return':None,'Profit':None}
    multiplier=entry['terms'][str(grade['wins'])]
    amount=round(entry['stake']*multiplier,2)
    return {'Status':'Calculated from recorded terms; confirm any platform reboots or adjustments',
            'Stake':entry['stake'],'Return':amount,'Profit':round(amount-entry['stake'],2)}
