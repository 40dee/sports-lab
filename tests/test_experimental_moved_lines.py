import ast
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import streamlit

from line_edges import experimental_moved_line, poisson_outcomes, poisson_shift, stamp
from market_compare import compare_no_vig
from model_comparison import summarize
from scripts.shadow_mc_v2 import inference
from test_combo_regression import Memory, env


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
    card = {'Decoded': True, 'Platform': 'prizepicks', 'Player': 'Player One', 'Game': 'Atlanta Hawks vs Boston Celtics',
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

    target = dict(card, Line=5.5)
    neighbor_quotes = [dict(q, Line=6.5) for q in quotes]
    for mean, expected in [(5.6, None), (5.99, None), (6.0, 'MORE'), (6.01, 'MORE'),
                           (5.01, None), (5.0, 'LESS'), (4.99, 'LESS')]:
        with patch('scipy.optimize.brentq', return_value=mean):
            pick = detect(card=target, rows=neighbor_quotes)
        assert (pick['side'] if pick else None) == expected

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

    def compare_with_stale_probability(card, rows):
        pair = compare(card, rows)
        if pair:
            for book in pair['books']:
                book['more'] = book['less'] = .5
        return pair

    target = dict(card, Line=16.5)
    for prices, side, probability in [((106, -120), 'MORE', .565498409493),
                                      ((130, -145), None, None),
                                      ((200, -240), 'LESS', .598766051665)]:
        priced_quotes = [dict(q, Line=17.5, Odds=price) for q, price in zip(quotes, prices)]
        pick = experimental_moved_line(target, priced_quotes, current, compare_with_stale_probability,
                                       ('PTS',), ('MORE', 'LESS'))
        if side is None:
            assert pick is None
        else:
            assert pick['side'] == side
            assert pick['probability'] == pytest.approx(probability)

    names = {'ui_card_header', 'ui_moved_line_card', 'render_experimental_moved_lines', 'track_moved_line_pick',
             'moved_line_quote_reference', 'calculate_moved_line_picks', 'plays_page', 'precompute_moved_lines'}
    nodes = [node for node in ast.parse(Path('app.py').read_text()).body
             if isinstance(node, ast.FunctionDef) and node.name in names]
    st = MagicMock()
    st.session_state = {}
    st.cache_data = streamlit.cache_data
    st.columns.return_value = [MagicMock(), MagicMock()]
    compared = MagicMock(side_effect=compare)
    namespace = dict(env, st=st, engine_no_vig=compared, ui_stat=lambda c: 'PTS',
                     ui_text=str, ui_name=str, ui_html=str, ui_photo=lambda f: '',
                     pick_offered_sides=lambda c: ('MORE', 'LESS'))
    exec(compile(ast.Module(body=nodes, type_ignores=[]), 'app.py', 'exec'), namespace)
    store = Memory()
    store.put = MagicMock(wraps=store.put)
    render = namespace['render_experimental_moved_lines']
    from types import SimpleNamespace

    rows = [card, dict(card, Line=22), dict(card, Line=21)]
    forecasts = namespace['forecast_index']([])
    namespace['board_live_injuries'] = lambda *_: {}
    store.put('board', 'board', {'v4_rows': rows})
    previews = []
    store.save_moved_line_preview = lambda _, preview: previews.append(preview)
    store.moved_line_previews = lambda *args: previews
    with patch('line_edges.saved_quotes', return_value=(quotes, [])):
        assert namespace['precompute_moved_lines'](SimpleNamespace(store=store), current) == 2
    store.put('combo', 'dashboard:goblin-suggestions', {'slate': namespace['slate_day'](current),
                                                       'moved_published_at': current.isoformat()})
    comparisons = compared.call_count
    assert comparisons > 0
    store.put.reset_mock()
    render({}, set(), current, store, forecasts)
    render({}, set(), stamp('2026-12-11T23:06:00Z'), store, forecasts)
    assert compared.call_count == comparisons
    assert store.put.call_count == 0
    tracked = {pick['direction']: pick for _, pick in store.items('moved_line_tracker')}
    assert {side: pick['prizepicks_line'] for side, pick in tracked.items()} == {'MORE': 20, 'LESS': 22}
    assert len(store.items('moved_line_tracker')) == 2
    assert st.markdown.call_count == 4
    for call in st.markdown.call_args_list[:2]:
        html = call.args[0]
        side = 'MORE' if '↑ MORE' in html else 'LESS'
        assert ('↑ MORE' if side == 'MORE' else '↓ LESS') in html
        assert all(label in html for label in ('sl-card sl-compact', 'Player One', card['Game'], 'PTS', 'PrizePicks', 'Pinnacle', 'Poisson hit'))
        assert f"{tracked[side]['probability']:.2%}" in html
    st.dataframe.assert_not_called()
    later_quote = dict(quotes[0], **{'Provider fetched at': '2026-12-11T23:07:00Z'})
    quote_reference = namespace['moved_line_quote_reference']
    assert quote_reference(rows, rows, quotes + [later_quote], current) == stamp(captured)
    assert quote_reference(rows, rows, quotes + [later_quote], stamp('2026-12-11T23:07:00Z')) == stamp('2026-12-11T23:07:00Z')
    render({}, set(), stamp(card['Start (UTC)']), store, forecasts)
    assert st.markdown.call_count == 4


def test_plays_pagination_caps_a_900_prop_board_at_50_cards():
    source = ast.parse(Path('app.py').read_text())
    node = next(node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == 'plays_page')
    st = MagicMock()
    namespace = {'st': st}
    exec(compile(ast.Module(body=[node], type_ignores=[]), 'app.py', 'exec'), namespace)
    records = list(range(900))
    for page in (1, 2, 18):
        st.number_input.return_value = page
        assert namespace['plays_page'](records, 'standard') == records[(page - 1) * 50:page * 50]
        assert st.number_input.call_args.kwargs['max_value'] == 18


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


def test_moved_line_tracking_freezes_first_pick_and_grades_its_own_direction():
    source = Path('app.py').read_text()
    nodes = [node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)
             and node.name in ('track_moved_line_pick', 'moved_line_results')]
    namespace = dict(env, combo_clock=lambda: stamp('2026-12-12T06:00:00Z'))
    exec(compile(ast.Module(body=nodes, type_ignores=[]), 'app.py', 'exec'), namespace)
    track = namespace['track_moved_line_pick']
    signature = namespace['market_signature']
    store = Memory()
    reference = stamp('2026-12-11T23:05:00Z')
    points = {'Platform': 'prizepicks', 'Player': 'Player One', 'Fixture ID': 'fixture',
              'Game': 'Atlanta Hawks vs Boston Celtics', 'Start (UTC)': '2026-12-12T01:00:00Z',
              'Period': 'result', 'Line Type': 'Standard', 'Line': 20, 'Stat Key': ['PTS'], 'Stat': 'Points'}
    pick = {'PrizePicks line': 20., 'Pinnacle line': 21., 'Hit if no push': .6, 'Side': 'MORE'}
    track(store, signature(points), points, pick, {'id': 'points', 'event_id': 'game'}, reference)
    track(store, signature(points), points, dict(pick, Side='LESS'), {}, reference)
    saved = store.items('moved_line_tracker')
    assert len(saved) == 1
    observation = saved[0][1]
    assert {key: observation[key] for key in ('forecast_id', 'player', 'stat', 'prizepicks_line',
                                              'pinnacle_line', 'probability', 'timestamp', 'direction')} == {
        'forecast_id': 'points', 'player': 'Player One', 'stat': 'PTS', 'prizepicks_line': 20.,
        'pinnacle_line': 21., 'probability': .6, 'timestamp': reference.isoformat(), 'direction': 'MORE',
    }
    store.put('grade', 'points', {'status': 'FINAL', 'outcome': 'LOSS', 'actual': 23, 'event_id': 'game'})

    # A production forecast saved after the pick can still supply the verified actual.
    pra = dict(points, **{'Stat Key': ['PTS', 'REB', 'AST']})
    track(store, signature(pra), pra, dict(pick, Side='LESS'), {}, reference)
    store.put('forecast', 'pra', {'id': 'pra', 'card': pra, 'created_at': reference.isoformat(), 'event_id': 'game'})
    store.put('grade', 'pra', {'status': 'FINAL', 'outcome': 'WIN', 'actual': 22, 'event_id': 'game'})

    for player, actual in [('Push', 20), ('Pending', None)]:
        card = dict(points, Player=player)
        track(store, signature(card), card, pick, {'id': player, 'event_id': 'game'}, reference)
        if actual is not None:
            store.put('grade', player, {'status': 'FINAL', 'outcome': 'TIE', 'actual': actual})

    frame = namespace['moved_line_results'](store)
    assert frame['Outcome'].tolist() == ['Win', 'Loss', 'Excluded', 'Pending']
    summary = summarize(frame)
    assert summary['Accuracy'] == .5
    assert summary['Brier'] == pytest.approx(.26)
    assert summary['Settled'] == 2
    assert summary['MORE wins'] == summary['LESS losses'] == summary['Tie'] == summary['Pending'] == 1
    assert len(store.items('grade')) == 3
