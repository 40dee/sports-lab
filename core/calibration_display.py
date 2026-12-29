"""Read the frozen audit cross-tab for display and offline comparisons."""

import json
from functools import lru_cache
from pathlib import Path

from core.results import compact_result_stat

CROSSTAB_PATH = Path(__file__).resolve().parents[1] / 'research_outputs' / 'calibration_crosstab.json'
MIN_SAMPLE = 100
THRESHOLDS = {'Standard': .53, 'Goblin': .65}


@lru_cache(maxsize=1)
def load_crosstab():
    with CROSSTAB_PATH.open(encoding='utf-8') as file:
        report = json.load(file)
    if not isinstance(report, dict) or not isinstance(report.get('cells'), list) or not report.get('through_date_pacific'):
        raise ValueError('Saved calibration audit is missing its date or cells.')
    return report


def line_tier(card):
    tier = str(card.get('Line Type') or card.get('Line type') or '').strip().title()
    return 'Standard' if tier == 'Regular' else tier


def stat_family(stat):
    normalized = ' + '.join(sorted(part.strip() for part in compact_result_stat(stat).split('+')))
    return 'PRA' if normalized == 'AST + PTS + REB' else normalized


@lru_cache(maxsize=1)
def indexed_cells():
    index = {}
    for cell in load_crosstab()['cells']:
        index.setdefault((cell['tier'], cell['direction'], cell['stat']), []).append(cell)
    return index


def matching_cell(card, direction, probability):
    if probability is None or not 0 <= probability <= 1:
        return None
    if str(card.get('Platform') or '').lower() != 'prizepicks':
        return None
    key = line_tier(card), direction, stat_family(card.get('Stat', ''))
    for cell in indexed_cells().get(key, ()):
        if cell['confidence_min'] <= probability < cell['confidence_max'] or (
            cell['includes_max'] and probability == cell['confidence_max']
        ):
            return cell
    return None


def verified(cell):
    return bool(cell and cell['n'] >= MIN_SAMPLE and cell['smoothed'] is not None)


def is_winner(cell):
    return verified(cell) and cell['smoothed'] >= THRESHOLDS[cell['tier']]


def standard_more_trap(cell):
    return verified(cell) and (cell['tier'], cell['direction']) == ('Standard', 'MORE') and cell['observed'] < .50


def edge_groups(report):
    """Group requested evidence without treating pooled cells as MC-specific."""
    for tier, direction, stat in (('Standard', 'LESS', 'REB'), ('Standard', 'LESS', 'Fantasy'),
                                  ('Goblin', 'MORE', 'Fantasy')):
        rows = [cell for cell in report['cells'] if cell['n']
                and (cell['tier'], cell['direction'], cell['stat']) == (tier, direction, stat)]
        yield f'{tier} {stat} {direction}', rows


def sharp_opposition(market, direction):
    from market_compare import sharp_weighted_market

    if direction not in ('MORE', 'LESS') or market.get('match_method') != 'teams-time-player-stat-period-line':
        return False
    for pair in (market, *(market.get('books') or ())):
        try:
            more, less = float(pair['more']), float(pair['less'])
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        if not (0 <= more <= 1 and 0 <= less <= 1 and abs(more + less - 1) <= 1e-6):
            return False
    weighted = sharp_weighted_market(market)
    # The audit weights even a single book when a book-level pair is present.
    books = market.get('books') or ()
    if len(books) == 1:
        weighted = books[0]
    return float(weighted[direction.lower()]) < .49
