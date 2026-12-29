import ast
from html import escape
from pathlib import Path
from unittest.mock import patch

from core import calibration_display as display


def badge_renderer():
    app = Path(__file__).resolve().parents[1] / 'app.py'
    tree = ast.parse(app.read_text())
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                    and node.name == 'ui_pick_audit_badge')
    namespace = {'ui_text': escape}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(app), 'exec'), namespace)
    return namespace[function.name]


CARD = {'Platform': 'PrizePicks', 'Line Type': 'Standard', 'Stat': 'Rebounds'}


def test_sample_boundary_uses_saved_smoothed_value():
    render = badge_renderer()
    cell = dict(tier='Standard', direction='LESS', observed=.61, smoothed=.577)
    with patch.object(display, 'matching_cell', return_value=dict(cell, n=99)):
        html = render(CARD, {'direction': 'LESS'}, .62)
        assert 'Historical hit rate 61.0%' in html
        assert 'Small sample · raw only' in html
        assert '57.7%' not in html
    with patch.object(display, 'matching_cell', return_value=dict(cell, n=100)):
        assert 'Calibrated (smoothed) 57.7%' in render(CARD, {'direction': 'LESS'}, .62)


def test_three_warnings_trigger_independently():
    render = badge_renderer()
    flags = ('Standard MORE · historical', 'Sharp opposition', 'MORE · model probability')
    cases = (
        (dict(tier='Standard', direction='MORE', observed=.49, smoothed=.49, n=100), {}, .60),
        (None, {'match_method': 'teams-time-player-stat-period-line', 'more': .48, 'less': .52}, .60),
        (None, {}, .49),
    )
    for index, (cell, market, probability) in enumerate(cases):
        with patch.object(display, 'matching_cell', return_value=cell):
            html = render(CARD, {'direction': 'MORE', 'market': market}, probability)
        assert [flag in html for flag in flags] == [index == i for i in range(len(flags))]


def test_missing_cross_tab_does_not_invent_rates():
    with patch.object(display, 'matching_cell', side_effect=FileNotFoundError):
        html = badge_renderer()(CARD, {'direction': 'LESS'}, .62)
    assert 'Historical hit rate unavailable' in html
    assert 'Calibrated (smoothed)' not in html


def test_featured_groups_use_rows_from_given_cross_tab():
    groups = dict(display.edge_groups(display.load_crosstab()))
    assert groups['Standard REB LESS']
    assert groups['Standard Fantasy LESS']
    assert groups['Goblin Fantasy MORE']
    example = dict(groups['Standard REB LESS'][0], n=100, smoothed=.54)
    assert dict(display.edge_groups({'cells': [example]}))['Standard REB LESS'] == [example]
    assert display.is_winner(example)
    assert not display.is_winner(dict(example, smoothed=.52))
