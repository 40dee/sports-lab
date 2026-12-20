"""Shared saved-board and card assembly."""

from functools import partial

from injury_news import card_news_key
from line_edges import saved_quotes

from core.forecast_rows import fantasy_weights, identity, market_columns, market_signature, utc_timestamp
from core.play_evidence import (
    board_live_injuries, earliest_game_first, engine_team_key, fantasy_plays_index,
    forecast_index, line_freshness, model_direction_label, pick_display_label,
    pick_is_selectable, pick_side_note, player_health_key, saved_forecast_records,
    saved_prediction, today_pregame, ui_name, ui_number, ui_photo, ui_stat,
)
from core.play_markets import consensus_edge_info, consensus_matches_filter, consensus_sort_records
from core.plays import (
    board_market_records, board_ordered_records, board_pick_records, board_ready_records,
    board_sharp_records, board_sources, play_card_data,
)
from core.slate import slate_day


STAT_LABELS = {
    'pts': 'Points', 'reb': 'Rebounds', 'ast': 'Assists',
    '3pm': '3PM', 'pra': 'PRA', 'fantasy': 'Fantasy Score',
}


CARD_FIELDS = (
    'forecast_id', 'card', 'player', 'stat', 'portrait', 'direction', 'projection',
    'probability', 'line', 'tier', 'footer', 'sharp_info', 'result',
)
DETAIL_RESULT_FIELDS = {'roster', 'game_context', 'history', 'windows'}


def list_card(card, frozen, health, checks, store, warning, *, freshness, consensus):
    data = play_card_data(
        card, frozen, health, checks, store, warning,
        player_health_key=player_health_key, ui_number=ui_number, identity=identity,
        pick_display_label=pick_display_label, model_direction_label=model_direction_label,
        pick_is_selectable=pick_is_selectable, line_freshness=freshness,
        fantasy_weights=fantasy_weights, pick_side_note=pick_side_note, consensus_edge_info=consensus,
    )
    data.update(forecast_id=(frozen or {}).get('id'), card=card, player=ui_name(card['Player']),
                stat=ui_stat(card), portrait=ui_photo(frozen) or None)
    data['result'] = {key: value for key, value in data['result'].items()
                      if key not in DETAIL_RESULT_FIELDS}
    return {key: data[key] for key in CARD_FIELDS}


def build_plays(store, reference, params):
    day = slate_day(reference)
    rows = (store.get('board', 'board') or {}).get('v4_rows') or []
    is_fantasy = params['stat'] == ('fantasy',)
    view = 'Top plays' if params['view'] == 'model' else 'All props'
    forecasts, health, coverage, blocked, warnings = board_sources(
        rows, store, reference, lambda: is_fantasy, forecast_index=forecast_index,
        saved_forecast_records=saved_forecast_records, fantasy_plays_index=fantasy_plays_index,
        slate_day=lambda: day, board_live_injuries=board_live_injuries,
        saved_prediction=saved_prediction, identity=identity,
    )
    if not is_fantasy and 'fantasy' in params['stat']:
        forecasts.update(fantasy_plays_index(store, rows, forecasts, reference))
    stat = STAT_LABELS[params['stat'][0]] if len(params['stat']) == 1 else 'All'
    records = board_market_records(
        rows, blocked, 'Plays', 'Fantasy' if is_fantasy else 'All', stat,
        'PrizePicks', params['q'], 'All upcoming', utc_timestamp=utc_timestamp,
        market_columns=market_columns, today_pregame=partial(today_pregame, reference=reference),
        fantasy_weights=fantasy_weights, ui_name=ui_name, market_signature=market_signature,
    )
    if len(params['stat']) > 1:
        def selected(card):
            if fantasy_weights(card):
                return 'fantasy' in params['stat']
            stat_key = {'PTS': 'pts', 'REB': 'reb', 'AST': 'ast', '3PM': '3pm'}
            rendered = ui_stat(card)
            return (stat_key.get(rendered) in params['stat']
                    or ('pra' in params['stat'] and set(rendered.split(' + ')) == {'PTS', 'REB', 'AST'}))
        records = [card for card in records if selected(card)]
    records = board_pick_records(
        records, forecasts, params['line_type'], params['dir'], 'All',
        saved_prediction=saved_prediction, fantasy_weights=fantasy_weights, market_columns=market_columns,
    )
    quotes = saved_quotes(store, day)[0] if records else []
    sharp = {'Sharp aligned': '✓ Sharp aligned (53.5%+)', 'Sharp 54%+': '🔥 Sharp +EV (54%+)'}
    sharp_infos = {}
    if params['sharp'] != ('All',):
        records, sharp_infos = board_sharp_records(
            rows, quotes, records, forecasts, params['sharp'], engine_team_key=engine_team_key,
            identity=identity, consensus_edge_info=consensus_edge_info, saved_prediction=saved_prediction,
            consensus_matches_filter=lambda info, modes: any(consensus_matches_filter(info, sharp[mode])
                                                             for mode in modes),
        )
    checks = dict(store.items('odds_refresh'))
    freshness = partial(line_freshness, reference=reference)
    verified = []
    if view == 'Top plays':
        records, verified = board_ready_records(
            records, forecasts, health, checks, identity=identity, player_health_key=player_health_key,
            line_freshness=freshness, pick_is_selectable=pick_is_selectable,
        )
    else:
        records.sort(key=lambda card: (str(card['Player']), ui_stat(card), float(card['Line'])))
    records, hidden = board_ordered_records(
        records, forecasts, 'Plays', view, params['group_alt'], sharp_infos, 'Model score',
        identity=identity, pick_is_selectable=pick_is_selectable, utc_timestamp=utc_timestamp,
        ui_stat=ui_stat, earliest_game_first=earliest_game_first, consensus_sort_records=consensus_sort_records,
    )
    consensus = partial(consensus_edge_info, board_rows=rows, saved_quote_rows=quotes)
    cards = [list_card(card, saved_prediction(forecasts, card), health, checks, store,
                       warnings.get(card_news_key(card), ''), freshness=freshness, consensus=consensus)
             for card in records]
    return {'board': {'day': day, 'coverage': coverage, 'hidden_alternates': hidden,
                      'needs_verification': len(records) - len(verified) if view == 'Top plays' else None},
            'cards': cards}
