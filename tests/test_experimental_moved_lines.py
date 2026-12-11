import ast
from pathlib import Path
from unittest.mock import patch

import pytest

from line_edges import experimental_moved_line, poisson_outcomes, poisson_shift, stamp
from market_compare import compare_no_vig
from scripts.shadow_mc_v2 import inference


def test_integer_poisson_uses_both_non_push_tails():
    more, less, push = poisson_outcomes(20, 20)
    assert push > 0
    assert more + less + push == pytest.approx(1)
    p = more / (more + less)
    assert poisson_shift(p, 20, 20) == pytest.approx((p, push))
    fitted, target_push = poisson_shift(p, 20, 19.5)
    assert fitted == pytest.approx(more + push)
    assert target_push == 0


def test_moved_line_requires_verified_neighbor_and_strict_threshold():
    observed = '2026-12-11T22:55:00Z'
    captured = '2026-12-11T23:00:00Z'
    current = stamp('2026-12-11T23:05:00Z')
    card = {'Platform': 'prizepicks', 'Player': 'Player One', 'Game': 'Atlanta Hawks vs Boston Celtics',
            'Start (UTC)': '2026-12-12T01:00:00Z', 'Period': 'result',
            'Line Type': 'Standard', 'Line': 20, 'Stat Key': ['PTS'],
            'Odds checked (UTC)': captured}
    quotes = [
        dict(card, Platform='pinnacle', Line=21, Direction=side, Odds=-110,
             **{'Odds checked (UTC)': observed, 'Provider fetched at': captured})
        for side in ('MORE', 'LESS')
    ]

    def compare(card, rows):
        return compare_no_vig(card, rows, str.lower, str.lower, lambda c: c['Stat Key'], lambda c: None)

    def detect(card=card, rows=quotes, columns=('PTS',), offered=('MORE', 'LESS')):
        return experimental_moved_line(card, rows, current, compare, columns, offered)

    result = detect()
    assert result['side'] == 'MORE'
    assert result['book_line'] == 21
    assert result['probability'] > .54
    assert result['push'] > 0
    assert detect(card=dict(card, **{'Line Type': 'Goblin'})) is None
    assert detect(columns=('REB',)) is None
    assert detect(offered=('LESS',)) is None
    assert detect(rows=quotes[:1]) is None
    assert detect(rows=[dict(q, Platform='bovada') for q in quotes]) is None
    for invalid_line in (20, 21.5):
        assert detect(rows=[dict(q, Line=invalid_line) for q in quotes]) is None
    for invalid_capture in (None, '2026-12-11T23:06:00Z', '2026-12-12T01:00:00Z'):
        assert detect(rows=[dict(q, **{'Provider fetched at': invalid_capture}) for q in quotes]) is None
    with patch('line_edges.poisson_shift', return_value=(.54, .08)):
        assert detect() is None
    with patch('line_edges.poisson_shift', return_value=(.540001, .08)):
        assert detect()['probability'] == .540001
    pra = ['PTS', 'REB', 'AST']
    assert detect(dict(card, **{'Stat Key': pra}), [dict(q, **{'Stat Key': pra}) for q in quotes], pra)


def test_shadow_production_jobs_no_longer_start_prediction_writers():
    with patch('scripts.shadow_mc_v2.get', side_effect=AssertionError('unexpected database access')):
        inference()
    tree = ast.parse(Path('app.py').read_text())
    assert not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                   and n.func.id in {'shadow_capture', 'shadow_worker_settlement'} for n in ast.walk(tree))
    for workflow in ('board-capture', 'manual-pull', 'prepare-board-now'):
        source = Path(f'.github/workflows/{workflow}.yml').read_text()
        assert 'shadow-cron-launcher' not in source
        assert 'scripts/game_monte_carlo.py' in source
