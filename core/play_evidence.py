"""Shared read-only pick evidence and saved forecast matching."""

import math

import pandas as pd

from core.forecast_rows import (
    fantasy_weights, identity, market_columns, market_signature, unique_forecasts, utc_timestamp,
)
from core.slate import SLATE_TIMEZONE, slate_day


def pick_offered_sides(card):
    if 'Available Sides' in card:
        raw = card.get('Available Sides')
        if not isinstance(raw, (list, tuple, set)):
            return None
        sides = {str(value).strip().upper() for value in raw}
        if sides - {'MORE','LESS'}:
            return None
        return tuple(sorted(sides))
    if str(card.get('Platform','')).strip().lower() != 'prizepicks':
        return ('MORE','LESS')
    # Do not infer two-sided availability for a special or unknown line.
    if str(card.get('Line Type','')).strip().lower() in ('standard','regular'):
        return ('MORE','LESS')
    return None


def pick_is_selectable(card, result):
    # selection_allowed in an old forecast describes its original metadata.
    # Re-check the unchanged model direction against the current exact line.
    if not result or result.get('tie'):
        return False
    sides = pick_offered_sides(card)
    return sides is not None and str(result.get('direction','')).upper() in sides


def pick_side_note(card, result):
    if pick_is_selectable(card, result):
        sides = pick_offered_sides(card)
        return sides[0] + ' only' if len(sides) == 1 else 'MORE and LESS offered'
    if result.get('tie'):
        return 'Projection equals the line. Pass.'
    sides = pick_offered_sides(card)
    if sides is None:
        return 'Offered sides are unverified. No selectable pick.'
    direction = str(result.get('direction','')).upper()
    if direction and direction not in sides:
        offered = ' and '.join(sides) + ' only' if sides else 'No offered side'
        return offered + ' · Model estimate: ' + direction + '. Pass; the direction is not flipped.'
    return 'Original forecast was not entry-eligible. Retained for the model audit only.'


def pick_display_label(card, result):
    if not pick_is_selectable(card, result):
        return 'VERIFY SIDES' if pick_offered_sides(card) is None else 'PASS'
    return '↑ MORE' if str(result.get('direction')).upper() == 'MORE' else '↓ LESS'


def model_direction_label(result):
    """The model output and platform eligibility are separate facts."""
    if not result:return 'Not calculated'
    if result.get('tie'):return 'PASS · equal to line'
    try:
        if not math.isfinite(float(result.get('projection'))):return 'Not calculated'
    except (ValueError,TypeError,OverflowError):return 'Not calculated'
    return {'MORE':'↑ MORE','LESS':'↓ LESS'}.get(str(result.get('direction','')).upper(),'Not calculated')


def combo_clock(reference=None):
    return pd.Timestamp.now(tz='UTC') if reference is None else pd.to_datetime(reference, utc=True)


def saved_forecast_records(store, reference=None, coverage=False):
    """Paged compact reads keep bulky evidence out of board preparation."""
    if reference is not None:
        metadata=getattr(store,'coverage_forecast_items',None)
        if coverage and callable(metadata):return metadata(slate_day(reference))
        scoped=getattr(store,'slate_forecast_items',None)
        if callable(scoped):return scoped(slate_day(reference))
    reader=getattr(store,'forecast_items',None)
    return reader() if callable(reader) else store.items('forecast')


def ui_number(value, default=None):
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def today_pregame(start_value, reference=None):
    """A future tipoff on the user's Pacific calendar date, never a UTC-date guess."""
    current = pd.Timestamp.now(tz="UTC") if reference is None else pd.to_datetime(reference, utc=True)
    start = utc_timestamp(start_value)
    return bool(pd.notna(start) and start > current
                and start.tz_convert(SLATE_TIMEZONE).date() == current.tz_convert(SLATE_TIMEZONE).date())


def line_freshness(card, reference=None, refresh_checks=None, allow_daily_capture=False):
    current=pd.Timestamp.now(tz='UTC') if reference is None else utc_timestamp(reference)
    if not today_pregame(card.get('Start (UTC)'),current):return not allow_daily_capture,'Saved pregame record; game started or outside today.'
    field='Tier Fetched At' if card.get('Tier Source')=='prizepicksapi.com' else 'Odds checked (UTC)'
    stamp=utc_timestamp(card.get(field))
    observed=utc_timestamp(card.get('Tier Observed At'))
    if card.get('Tier Source')=='prizepicksapi.com' and pd.notna(observed) and pd.notna(stamp):stamp=min(stamp,observed)
    check=(refresh_checks or {}).get(str(card.get('Fixture ID'))) or {}
    attempted=utc_timestamp(check.get('attempted_at'))
    if pd.notna(attempted) and (pd.isna(stamp) or attempted>stamp):
        if check.get('state')=='retained':
            return False,'Required game line check did not complete; review needed.'
        if card.get('Tier Source')=='prizepicksapi.com':
            return False,'Native tier line predates the latest game change/check; verify PrizePicks.'
    limit=1800 if (utc_timestamp(card.get('Start (UTC)'))-current).total_seconds()<=3600 else 7200
    if pd.isna(stamp):
        return False,'Quote capture time is missing; verify the exact offered line.'
    age=(current-stamp).total_seconds()
    captured=stamp.tz_convert('America/Los_Angeles')
    if (allow_daily_capture and age>=0 and captured.hour>=12
            and captured.date()==current.tz_convert('America/Los_Angeles').date()):
        return True,'Saved quote captured '+captured.strftime('%b %d, %I:%M %p PT')+'; daily board retained. Confirm the posted line before playing.'
    if not 0 <= age<=limit:
        captured=stamp.tz_convert('America/Los_Angeles').strftime('%b %d, %I:%M %p PT')
        return False,'Saved quote captured '+captured+'; current offer is unverified. Browsing keeps the daily cache and makes no paid refresh.'
    return True,'Line source checked '+stamp.tz_convert('America/Los_Angeles').strftime('%I:%M %p PT')+'.'


def forecast_index(records, *, signature_for=market_signature, deduplicate=unique_forecasts):
    # Retain original IDs, plus a narrowly bounded fixture lookup for providers
    # that reverse team order or report tipoff a few minutes apart.
    class ForecastLookup(dict):
        pass
    lookup = ForecastLookup(records)
    earliest = {}
    candidates = {}
    for key, frozen in deduplicate(records):
        signature=signature_for(frozen['card'])
        earliest.setdefault(signature,frozen)
        if signature[0][0]=='fixture' and frozen.get('event_id'):
            group=(('fixture_candidates',signature[0][1]),)+signature[1:]
            candidates.setdefault(group,[]).append(frozen)
    lookup.update(earliest)
    lookup.fixture_candidates=candidates
    return lookup


def saved_prediction(index, card, *, signature_for=market_signature):
    signature=signature_for(card)
    exact=index.get(signature)
    if exact:
        return exact
    direct=index.get(identity(card))
    if direct and market_signature(direct.get('card') or {})==signature:
        return direct
    if signature[0][0]!='fixture':
        return None
    start=utc_timestamp(card.get('Start (UTC)'))
    group=(('fixture_candidates',signature[0][1]),)+signature[1:]
    matches=[]
    for frozen in getattr(index,'fixture_candidates',{}).get(group,[]):
        original=utc_timestamp((frozen.get('card') or {}).get('Start (UTC)'))
        created=utc_timestamp(frozen.get('created_at'))
        if (pd.notna(start) and pd.notna(original) and pd.notna(created)
                and abs((original-start).total_seconds())<=900
                and created<min(start,original)):
            matches.append(frozen)
    # Never choose between ambiguous events, or use a post-tipoff prediction.
    if len({str(f.get('event_id')) for f in matches})!=1:
        return None
    return min(matches,key=lambda f:utc_timestamp(f['created_at']))


def engine_team_key(name):
    from team_normalization import normalize_team
    return normalize_team(name)


def normalize_player(name):
    from market_compare import normalize_player_name
    return normalize_player_name(name)


def player_health_key(card):
    # Names only group queries; Workflow.player still verifies the ESPN ID
    # against both current matchup rosters before any status is accepted.
    return str(card.get('Game')) + '|' + str(card.get('Player'))


def earliest_game_first(cards):
    """Stable display order: earliest tipoff first, existing rank within each game."""
    def key(card):
        start = utc_timestamp(card.get('Start (UTC)'))
        return start.value if pd.notna(start) else float('inf')
    return sorted(cards, key=key)


def ui_name(value):
    text = str(value)
    if ',' in text:
        last, first = text.split(',', 1)
        return first.strip() + ' ' + last.strip()
    return text


def ui_stat(card):
    if fantasy_weights(card):
        return 'Fantasy Score'
    labels = {'PTS': 'PTS', 'REB': 'REB', 'AST': 'AST', 'FG3M': '3PM',
              'TOV': 'TO', 'STL': 'STL', 'BLK': 'BLK'}
    columns = market_columns(card)
    return ' + '.join(labels.get(c, c) for c in columns) if columns else str(card.get('Stat', ''))


def ui_photo(frozen):
    result = (frozen or {}).get('result', {})
    athlete = result.get('roster', {}).get('athlete', {})
    if not athlete:
        athlete = (frozen or {}).get('snapshot', {}).get('roster', {})
    photo = athlete.get('headshot', {}) or (frozen or {}).get('portrait') or {}
    href = photo.get('href', '') if isinstance(photo, dict) else str(photo or '')
    # Only use source-provided HTTPS images; no name-based guesses or new requests.
    return href if href.startswith('https://') else ''


def fantasy_plays_index(store, rows, forecasts, reference):
    from live_mc_v1 import VERSION

    selected = {}
    pending = {}
    for card in rows:
        if (not card.get('Decoded') or str(card.get('Platform')).lower() != 'prizepicks'
                or not fantasy_weights(card) or not today_pregame(card.get('Start (UTC)'), reference)):
            continue
        key = identity(card)
        frozen = saved_prediction(forecasts, card)
        if (frozen and (frozen.get('result') or {}).get('forecast_model') == VERSION
                and str(frozen['card'].get('Line Type')).lower() == str(card.get('Line Type')).lower()):
            selected[key] = dict(frozen, card=card)
        else:
            pending[f'{VERSION}:{key}'] = (key, card)
    if not pending:
        return selected

    reader = getattr(store, 'mc_v1_fantasy_items', None)
    shadow = reader(pending) if callable(reader) else {
        key: store.get('monte_carlo_results', key) for key in pending
    }
    for shadow_key, (key, card) in pending.items():
        saved = shadow.get(shadow_key) or {}
        start = utc_timestamp(card['Start (UTC)'])
        generated = utc_timestamp(saved.get('generated_at'))
        if (saved.get('version') != VERSION or saved.get('forecast_id') != key
                or saved.get('player') != card.get('Player') or saved.get('game') != card.get('Game')
                or saved.get('stat') != str(card.get('Stat')).lower()
                or ui_number(saved.get('line')) != ui_number(card.get('Line'))
                or utc_timestamp(saved.get('start')) != start
                or pd.isna(generated) or generated > reference or generated >= start):
            continue

        # The shadow writer records the primary forecast's side in "direction".
        # Read MC V1's side from its two saved conditional simulation probabilities.
        more = ui_number(saved.get('conditional_more'))
        less = ui_number(saved.get('conditional_less'))
        if more is None or less is None or not (0 <= more <= 1 and 0 <= less <= 1) or more == less:
            continue
        side, probability = ('MORE', more) if more > less else ('LESS', less)
        selected[key] = dict(id=key, card=card, created_at=saved['generated_at'], mc_v1_shadow=True,
                             result=dict(direction=side, forecast_model=VERSION,
                                         estimated_hit_probability=probability))
    return selected


def board_live_injuries(rows, posts, reference):
    from injury_news import card_news_key, live_status_for

    statuses = {}
    if posts:
        players = {card_news_key(card) for card in rows if today_pregame(card.get('Start (UTC)'), reference)}
        for player in players:
            status = live_status_for(posts, *player, reference)
            if status in ('OUT', 'QUESTIONABLE', 'DOUBTFUL'):
                statuses[player] = status
    return statuses
