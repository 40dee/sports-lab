"""Saved quote matching shared by the board views."""

from core.forecast_rows import fantasy_weights, identity, market_columns
from core.play_evidence import engine_team_key, normalize_player, pick_offered_sides, ui_number


def engine_no_vig(card, rows):
    from market_compare import compare_no_vig
    return compare_no_vig(card,rows + (card.get("Sportsbook Quotes") or []),
                          normalize_player,engine_team_key,market_columns,fantasy_weights)


def consensus_edge_info(card, result, board_rows, saved_quote_rows=(), *, compare=engine_no_vig, moved_line=None):
    """Display-only saved quote screen. Never changes the frozen model side."""
    def valid(market):
        if not isinstance(market,dict):return False
        values=[ui_number(market.get(side)) for side in ('more','less')]
        return all(v is not None and 0<=v<=1 for v in values) and abs(sum(values)-1)<.001
    market=result.get('market') or {}
    source='saved forecast'
    if not valid(market):
        market=compare(card, board_rows) or {}
        source='matching saved board'
    if not valid(market):return {'line_edge':(moved_line(card, result, board_rows) if moved_line else line_edge_info(card,result,board_rows,saved_quote_rows)),'model_probability':None,'best_side':None,'best_probability':None,'book_count':0,'aligned':False,'sharp_ev':False}
    from market_compare import sharp_weighted_market
    market=sharp_weighted_market(market)
    direction=str(result.get('direction') or '').upper()
    offered=(pick_offered_sides(card) or ()) if str(card.get('Platform','')).lower()=='prizepicks' else ()
    probability=market.get(direction.lower()) if direction in ('MORE','LESS') else None
    best=max(offered,key=lambda side:float(market[side.lower()])) if offered else None
    best_probability=float(market[best.lower()]) if best else None
    count=ui_number(market.get('book_count'))
    count=int(count) if count is not None and count>=1 else len(market.get('books') or []) or (1 if market.get('book') else 0)
    return {'model_probability':float(probability) if probability is not None else None,
            'best_side':best,'best_probability':best_probability,'book_count':count,'source':source,'market':market,
            'aligned':direction in offered and probability is not None and float(probability)>=.535,
            'sharp_ev':best_probability is not None and best_probability>=.54}


def line_edge_info(card, result, board_rows, saved_quote_rows=(), *, compare=engine_no_vig,
                   team_key=engine_team_key, columns_for=market_columns, weights_for=fantasy_weights):
    from line_edges import detect
    from market_compare import fuzzy_name_match, matchup_key

    rows=list(board_rows)
    rows+=card.get('Sportsbook Quotes') or []
    rows+=saved_quote_rows
    game = matchup_key(card.get('Game'), team_key)
    if not game:
        return None
    rows = [row for row in rows if matchup_key(row.get('Game'), team_key) == game]
    candidates = [row for row in rows if fuzzy_name_match(card.get('Player'), row.get('Player'))]
    # The line search can use only candidate prices, while the comparison
    # still needs the other PrizePicks names to recognize ambiguous aliases.
    edge = detect(card, result, candidates, lambda candidate, _: compare(candidate, rows),
                  pick_offered_sides(card) or (), columns_for(card), bool(weights_for(card)))
    # Keep the display guard here too: a warm Streamlit process may retain
    # an older imported detector while rerunning this entrypoint after deploy.
    if edge:
        pp=float(card['Line'])
        if abs(pp-round(pp))<1e-6 and abs(float(edge['book_line'])-pp)<1.0:
            return None
    return edge


def consensus_by_game(board_rows, saved_quote_rows=(), *, team_key=engine_team_key):
    """`consensus_edge_info` for many cards, scanning only each card's own game.

    The comparison already discards rows from every other game, so grouping once
    up front gives the same answer without re-reading the whole slate per card.
    """
    from market_compare import matchup_key

    def by_game(rows):
        games = {}
        for row in rows:
            game = matchup_key(row.get('Game'), team_key)
            if game:
                games.setdefault(game, []).append(row)
        return games

    board, saved = by_game(board_rows), by_game(saved_quote_rows)

    def info(card, result):
        game = matchup_key(card.get('Game'), team_key)
        return consensus_edge_info(card, result, board.get(game, []), saved.get(game, []))
    return info


def consensus_matches_filter(info, mode):
    return info.get('aligned',False) if mode=='✓ Sharp aligned (53.5%+)' else bool(info.get('sharp_ev') or info.get('line_edge')) if mode=='🔥 Sharp +EV (54%+)' else True


def consensus_sort_records(records, infos, scores, sort_by, *, identify=identity):
    if sort_by=='Game time':return list(records)
    field='best_probability' if sort_by=='Highest sharp %' else None
    def rank(card):
        key=identify(card)
        info=infos.get(key) or {}
        value=max(info.get(field) or -1,(info.get('line_edge') or {}).get('probability',-1)) if field else scores.get(key)
        return ui_number(value,-1)
    return sorted(records,key=rank,reverse=True)
