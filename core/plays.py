"""Read-only board and card data assembled from existing saved projections."""

import pandas as pd



def board_sources(rows, store, reference, fantasy, *, forecast_index,
                  saved_forecast_records, fantasy_plays_index, slate_day,
                  board_live_injuries, saved_prediction, identity):
    forecasts = forecast_index(saved_forecast_records(store, reference))
    if fantasy():
        forecasts = fantasy_plays_index(store, rows, forecasts, reference)
    health = store.get('health', slate_day()) or {}
    coverage = store.get('coverage', slate_day()) or {}
    from injury_news import news_warning, read_live_posts

    injuries = board_live_injuries(rows, read_live_posts(store), reference)
    blocked_news = {key for key, status in injuries.items() if status == 'OUT'}
    warnings = {key: news_warning(status) for key, status in injuries.items() if status != 'OUT'}
    for card in rows:
        frozen = saved_prediction(forecasts, card)
        if frozen:
            forecasts[identity(card)] = frozen
    return forecasts, health, coverage, blocked_news, warnings


def board_market_records(rows, blocked_news, page, kind, stat, platform, search, game_window,
                         *, utc_timestamp, market_columns, today_pregame, fantasy_weights,
                         ui_name, market_signature):
    from injury_news import card_news_key

    records = [card for card in rows if str(card.get('Platform','')).lower() not in ('draftkings','kalshi')]
    # Keep every not-yet-started game visible, including late tipoffs.
    if game_window == 'Later games':
        cutoff = pd.Timestamp.now(tz='UTC') + pd.Timedelta(minutes=60)
        records = [c for c in records if pd.notna(utc_timestamp(c.get('Start (UTC)')))
                   and utc_timestamp(c.get('Start (UTC)')) > cutoff]
    unique = {}
    for card in records:
        if card_news_key(card) in blocked_news:
            continue
        if not card.get('Decoded') or not market_columns(card):
            continue
        if page != 'Saved':
            if not today_pregame(card.get('Start (UTC)')):
                continue
        if platform != 'All' and str(card.get('Platform')).lower() != platform.lower():
            continue
        stat_columns=set(market_columns(card))
        required={'Points':{'PTS'},'Rebounds':{'REB'},'Assists':{'AST'},'PRA':{'PTS','REB','AST'},'3PM':{'FG3M'}}
        if stat=='Fantasy Score' and not fantasy_weights(card):continue
        if stat in required and (fantasy_weights(card) or stat_columns!=required[stat]):continue
        if search.strip() and search.strip().lower() not in ui_name(card['Player']).lower():
            continue
        signature = market_signature(card)
        if page == 'Plays' and kind == 'Fantasy':
            signature = (signature, str(card.get('Line Type')).strip().lower())
        unique.setdefault(signature, card)
    records = list(unique.values())
    return records


def board_pick_records(records, forecasts, tier, direction_filter, confidence_filter, *,
                       saved_prediction, fantasy_weights, market_columns):
    records = [c for c in records if tier=='All' or (str(c.get('Platform','')).lower()=='prizepicks' and
               (str(c.get('Line Type','')).lower() in ('standard','regular') if tier=='Standard' else
                str(c.get('Line Type','')).lower() not in ('standard','regular','goblin','demon') if tier=='Unverified' else
                str(c.get('Line Type','')).lower()==tier.lower()))]
    # Filter frozen model directions before market ranking, grouping and pagination.
    def matches_direction(card):
        result = (saved_prediction(forecasts, card) or {}).get('result') or {}
        direction = str(result.get('direction') or '').upper()
        return direction in ('MORE', 'LESS') and (str(card.get('Line Type','')).lower() != 'goblin' or direction == 'MORE') and (direction_filter == 'All' or direction == direction_filter)
    records = [card for card in records if matches_direction(card)]
    if confidence_filter == 'Proven Edges':
        from probability_calibration import display_probability
        def matches_proven_edges(card):
            result = (saved_prediction(forecasts, card) or {}).get('result') or {}
            direction = str(result.get('direction') or '').upper()
            if direction not in ('MORE', 'LESS'):
                return False
            is_fantasy = bool(fantasy_weights(card))
            probability = display_probability(result)
            return ((not is_fantasy and set(market_columns(card)) == {'FG3M'})
                    or (is_fantasy and direction == 'MORE')
                    or (probability is not None and 0 <= probability < 0.50))
        records = [card for card in records if matches_proven_edges(card)]
    return records


def board_ready_records(records, forecasts, health, line_checks, *, identity,
                        player_health_key, line_freshness, pick_is_selectable):
    calculated = [c for c in records if identity(c) in forecasts
               and not (health.get('players', {}).get(player_health_key(c)) or {}).get('blocked', False)]
    verified = [c for c in calculated
               if line_freshness(c,refresh_checks=line_checks,allow_daily_capture=True)[0]
               and pick_is_selectable(c, forecasts[identity(c)]['result'])
               and not forecasts[identity(c)]['result'].get('tie', False)]
    return calculated, verified


def board_ordered_records(records, forecasts, page, view, compact_lines, sharp_infos, sharp_sort,
                          *, identity, pick_is_selectable, utc_timestamp, ui_stat,
                          earliest_game_first, consensus_sort_records):
    hidden = 0
    # Display-only grouping: alternate thresholds are still retained as
    # separate immutable forecast identities for audit and grading.
    if page != 'Saved' and records:
        if compact_lines:
            groups = {}
            for candidate in records:
                group_key = (
                    str(candidate.get('Fixture ID', '')),
                    str(candidate.get('Platform', '')).lower(),
                    str(candidate.get('Player', '')).casefold().strip(),
                    str(candidate.get('Stat Key', '')),
                    str(candidate.get('Period', '')),
                    str(candidate.get('Line Type', '')),
                )
                groups.setdefault(group_key, []).append(candidate)
            grouped = []
            hidden = 0
            for alternatives in groups.values():
                if len(alternatives) == 1:
                    grouped.append(alternatives[0])
                    continue
                # Frozen, eligible forecasts rank ahead of uncalculated lines.
                # Do not infer confidence from unvalidated probability fields.
                def display_priority(candidate):
                    frozen = forecasts.get(identity(candidate))
                    if not frozen:
                        return (0, -1.0, -1.0)
                    result = frozen.get('result', {})
                    if not pick_is_selectable(candidate, result):
                        return (1, -1.0, -1.0)
                    captured=utc_timestamp(candidate.get('Tier Fetched At') if candidate.get('Tier Source')=='prizepicksapi.com' else candidate.get('Odds checked (UTC)'))
                    return (2, captured.value if pd.notna(captured) else 0, 0)
                grouped.append(max(alternatives, key=display_priority))
                hidden += len(alternatives) - 1
            records = grouped
            if view != 'Top plays':
                records.sort(key=lambda c: (str(c['Player']), ui_stat(c), float(c['Line'])))
    if page != 'Saved':
        records = earliest_game_first(records)
    if page=='Plays':
        scores={key:((value or {}).get('result') or {}).get('standardized_gap') for key,value in forecasts.items()}
        records=consensus_sort_records(records,sharp_infos,scores,sharp_sort)
    return records, hidden


def play_card_data(card, frozen, health, line_checks, store, injury_warning, *,
                   player_health_key, ui_number, identity, pick_display_label,
                   model_direction_label, pick_is_selectable, line_freshness,
                   fantasy_weights, pick_side_note, consensus_edge_info):
    result = (frozen or {}).get('result') or {}
    health = (health.get('players') or {}).get(player_health_key(card)) or {}
    direction = str(result.get('direction') or '').upper()
    projection = ui_number(result.get('projection'))
    probability = ui_number(__import__('probability_calibration').display_probability(result))
    line = ui_number(card.get('Line'))
    line_text = f'{line:g}' if line is not None else '—'
    is_more = direction == 'MORE'
    direction_class = 'more' if is_more else 'less' if direction == 'LESS' else 'pending'
    direction_text = ('↑ MORE' if is_more else '↓ LESS' if direction == 'LESS' else (store.get('calculation_status', identity(card)) or {}).get('Status', 'Queued'))
    if result:
        direction_text = pick_display_label(card, result) if (frozen or {}).get('mc_v1_shadow') else model_direction_label(result)
        if result.get('tie'):direction_class='pending'
        if not pick_is_selectable(card,result):
            direction_text=pick_display_label(card,result)
            direction_class='pending'
            probability=None
    fresh, freshness_note = line_freshness(card, refresh_checks=line_checks, allow_daily_capture=True)
    if result and not fresh and not fantasy_weights(card):
        probability = None
    platform = str(card.get('Platform', '')).upper()
    tier = str(card.get('Line Type', '')).strip() if platform == 'PRIZEPICKS' else ''
    tier_note = 'Line type unverified' if platform == 'PRIZEPICKS' and tier.lower() not in ('standard', 'regular', 'goblin', 'demon') else ''
    proj_text = f'{projection:.2f}' if projection is not None else '—'
    prob_text = f'{probability:.0%}' if probability is not None else '—'
    prob_label='Saved est. hit' if fantasy_weights(card) and not fresh else 'Est. hit'
    footer=[]
    if injury_warning:footer.append(injury_warning)
    if health.get('blocked'):footer.append('Unavailable · '+str(health.get('note') or 'Player status requires review'))
    elif health.get('statuses'):footer.append('Injury: '+', '.join(health['statuses']))
    if result and not pick_is_selectable(card,result):footer.append(pick_side_note(card,result))
    elif not fresh:footer.append(freshness_note+' · Verify line')
    elif not result:footer.append((store.get('calculation_status',identity(card)) or {}).get('reason') or 'Projection pending')
    else:footer.append(freshness_note+' · Estimates experimental')
    tier_label=tier_note or tier or platform
    sharp_info=consensus_edge_info(card,result)
    return {
        'result': result, 'direction': direction, 'direction_class': direction_class,
        'direction_text': direction_text, 'projection': projection, 'probability': probability,
        'line': line, 'line_text': line_text, 'tier': tier, 'tier_label': tier_label,
        'proj_text': proj_text, 'prob_text': prob_text, 'prob_label': prob_label,
        'footer': footer, 'sharp_info': sharp_info,
    }

def board_sharp_records(rows, saved_quote_rows, records, forecasts, market_filter, *,
                        engine_team_key, identity, consensus_edge_info, saved_prediction,
                        consensus_matches_filter):
    from market_compare import matchup_key

    # Keep provider aliases and other PrizePicks players in the matchup for identity checks.
    board_by_game = {}
    for row in rows + saved_quote_rows:
        game = matchup_key(row.get('Game'), engine_team_key)
        board_by_game.setdefault(game, []).append(row)
    sharp_infos={identity(c):consensus_edge_info(c,(saved_prediction(forecasts,c) or {}).get('result') or {},
        board_by_game.get(matchup_key(c.get('Game'), engine_team_key),[])) for c in records}
    records=[c for c in records if consensus_matches_filter(sharp_infos[identity(c)],market_filter)]
    return records, sharp_infos
