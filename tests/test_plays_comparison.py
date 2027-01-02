"""Comparing each card against its own game's rows must equal comparing against every row."""
import random

from core.play_markets import consensus_by_game, consensus_edge_info
from team_normalization import normalize_team

START = '2027-01-02T03:00:00+00:00'
GAMES = ['Boston Celtics vs New York Knicks', 'Orlando Magic vs Detroit Pistons',
         'Houston Rockets vs Dallas Mavericks', 'Utah Jazz vs Miami Heat']
# The same matchup spelled and ordered differently still has to be found.
ALIASES = {GAMES[0]: 'NY vs BOS', GAMES[1]: 'Pistons vs Magic'}


def row(game, player, platform, stat, line, **extra):
    return {'Fixture ID': game, 'Game': game, 'Start (UTC)': START, 'Platform': platform,
            'Player': player, 'Stat': stat, 'Stat Key': stat.lower(), 'Period': 'result', 'Line': line,
            'Decoded': True, 'Odds checked (UTC)': '2027-01-01T20:00:00+00:00', **extra}


def two_way(game, player, book, stat, line, more, less):
    return [row(game, player, book, stat, line, Direction=side, Odds=price,
                **{'Market ID': 'm', 'Provider fetched at': '2027-01-01T20:01:00+00:00'})
            for side, price in (('MORE', more), ('LESS', less))]


def slate():
    random.seed(7)
    cards, board, saved = [], [], []
    for number, game in enumerate(GAMES):
        for player in (f'Alex Number{number}', f'Jordan Number{number}', 'Chris Shared'):
            for stat in ('Points', 'Rebounds', '3PM'):
                card = row(game, player, 'prizepicks', stat, random.choice([2.5, 6.0, 20.5]),
                           **{'Line Type': 'Standard'})
                cards.append(card)
                board.append(card)
                for book in ('pinnacle', 'fanduel', 'betmgm'):
                    line = card['Line'] + random.choice([0, 0, -1, 1, 2])
                    spelled = random.choice([game, ALIASES.get(game, game)])
                    name = random.choice([player, f'{player[0]}. {player.split()[-1]}'])
                    quotes = two_way(spelled, name, book, stat, line, random.choice([-150, -115, 120]), -110)
                    target = random.choice([board, saved, card.setdefault('Sportsbook Quotes', [])])
                    target.extend(quotes)
    cards.append(row('Unknown vs Nobody', 'Alex Number0', 'prizepicks', 'Points', 20.5))
    cards.append(row(None, 'Alex Number0', 'prizepicks', 'Points', 20.5))
    board.extend(two_way('Unknown vs Nobody', 'Alex Number0', 'pinnacle', 'Points', 20.5, -120, -110))
    return cards, board, saved


def test_grouping_by_game_gives_identical_comparisons():
    cards, board, saved = slate()
    grouped = consensus_by_game(board, saved)
    results = []
    for card in cards:
        for direction in ('MORE', 'LESS'):
            result = {'direction': direction}
            expected = consensus_edge_info(card, result, board, saved)
            assert grouped(card, result) == expected
            results.append(expected)
    # The slate really exercises both the direct comparison and the moved-line search.
    assert any(info['book_count'] for info in results)
    assert any(info.get('line_edge') for info in results)


def test_cached_team_names_match_uncached_lookups():
    for name in ['Boston Celtics', 'NY', 'Trail Blazers', 'Unknown', '', None, 'Boston Celtics']:
        assert normalize_team(name) == {'Boston Celtics': 'BOS', 'NY': 'NYK',
                                        'Trail Blazers': 'POR'}.get(name, '')
