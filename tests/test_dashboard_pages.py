import copy

from dashboard_pages import cached_rollup, paginated
import test_request_control


def test_dashboard_page_reads_at_most_50_rows():
    visited = []

    def cohorts():
        for page in range(150):
            visited.append(page)
            yield range(50 * page, 50 * (page + 1))

    rows, _ = paginated(cohorts(), 50, lambda _: True, count_all=False)
    assert rows == list(range(50, 100))
    assert visited == [0, 1]


def test_rollup_cache_holds_three_scopes_per_view():
    from types import SimpleNamespace

    st = SimpleNamespace(session_state={})
    for index in range(4):
        assert cached_rollup(st, 'results', index, lambda: {'index': index}) == {'index': index}
    assert list(st.session_state['_dashboard_rollups']['results']) == [1, 2, 3]
    assert cached_rollup(st, 'results', 1, lambda: None) == {'index': 1}


def test_precompute_updates_existing_move_and_one_combo_record():
    fixture = test_request_control.CompactReadTests()
    fixture.setUp()
    try:
        store = fixture.store
        starting_namespaces = {row[0] for row in store.query('SELECT DISTINCT namespace FROM sports_records', (), True)}
        original = dict(card={'Player': 'Player One'}, probability=.62, timestamp='original', direction='MORE')
        store.put('moved_line_tracker', 'pick-key', original, immutable=True)
        store.put('combo', 'dashboard:goblin-suggestions', {'slate': '2026-12-16', 'pairs': []})
        for second in (1, 2):
            published_at = f'2026-12-16T22:00:0{second}Z'
            preview = {'day': '2026-12-16', 'published_at': published_at,
                       'card': {'Player': 'Player One'},
                       'pick': {'Hit if no push': .61 + second / 100}}
            store.put('moved_line_tracker', 'pick-key', dict(original, probability=.99), immutable=True)
            store.save_moved_line_preview('pick-key', preview)
            store.put('combo', 'dashboard:goblin-suggestions',
                      {'slate': '2026-12-16', 'pairs': [], 'moved_published_at': published_at})
            assert store.moved_line_previews('2026-12-16', published_at) == [preview]
        actual = copy.deepcopy(store.get('moved_line_tracker', 'pick-key'))
        del actual['dashboard_preview']
        assert actual == original
        assert store.namespace_count('moved_line_tracker') == 1
        assert store.namespace_count('combo') == 1
        assert store.items('combo') == []
        assert store.combo_audit_items(after='') == []
        assert store.moved_line_previews('2026-12-16', '2026-12-16T22:00:01Z') == []
        assert {row[0] for row in store.query('SELECT DISTINCT namespace FROM sports_records', (), True)} == starting_namespaces | {'combo', 'moved_line_tracker'}
    finally:
        fixture.tearDown()


def test_manual_grader_projects_only_frozen_identity_evidence():
    import ast
    import json
    import sqlite3
    from pathlib import Path

    tree = ast.parse((Path(__file__).resolve().parents[1] / 'app.py').read_text())
    helper = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                  and node.name == 'grading_forecast_projection')
    env = {}
    exec(compile(ast.Module(body=[helper], type_ignores=[]), 'app.py', 'exec'), env)
    original = {
        'result': {'direction': 'MORE', 'player_id': 'p', 'roster': {}, 'games': [], 'game_context': {}},
        'snapshot': {'verified_event_id': 'event', 'verified_team_id': 'team',
                     'verified_game_roster': [{'id': 'p', 'team_id': 'team'}],
                     'roster': {'id': 'p', 'displayName': 'Player', 'team': {'id': 'team'}, 'unused': 123},
                     'large': 'x' * 10000},
    }
    with sqlite3.connect(':memory:') as db:
        statement = env['grading_forecast_projection'](False)
        row, = db.execute('SELECT ' + statement + ' FROM (SELECT ? AS payload)',
                          (json.dumps(original),)).fetchone()
    projected = json.loads(row)
    assert projected['result'] == {'direction': 'MORE', 'player_id': 'p'}
    assert 'snapshot' not in projected
    expected = original['snapshot'].copy()
    expected.pop('large')
    expected['roster'].pop('unused')
    assert projected['grading_identity'] == expected
