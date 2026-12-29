from collections import Counter
from copy import deepcopy

from core.calibration_display import line_tier
from core.combo_evidence import winning_edge
from standard_combo_portfolio import legs_key
from test_combo_regression import REF, ladder_env, populated


def test_live_worker_builds_mixed_ladder_and_zeroes_unfillable_sizes():
    store = populated(18)
    board = store.get('board', 'board')
    for index, card in enumerate(board['v4_rows']):
        old_id = ladder_env['identity'](card)
        forecast = store.get('forecast', old_id)
        if index % 6 == 1:
            card.update({'Line Type': 'Goblin', 'Available Sides': ['MORE']})
            probability, direction = .55, 'MORE'
        else:
            probability = {2: .68, 3: .58, 5: .58}.get(index % 6, .54)
            direction = 'LESS'
        forecast['result'].update(direction=direction, estimated_hit_probability=probability)
        forecast.update(id=ladder_env['identity'](card), card=deepcopy(card))
        store.put('forecast', forecast['id'], forecast)
    store.put('board', 'board', board)

    report = ladder_env['update_combos'](store, True, REF)
    snapshot = store.get('combo_suggestions', '2026-11-09')
    combos = dict(store.items('combo'))
    assert report['generated'] <= snapshot['slate_budget'] <= 15
    assert all(snapshot['sizes'][str(size)] for size in (2, 3, 4))
    assert snapshot['sizes']['5'] == snapshot['sizes']['6'] == []
    assert any(snapshot['sizes_by_tier']['mixed'].values())
    assert not any(snapshot['sizes_by_tier']['goblin'].values())  # Only one qualifying Goblin stat.
    usage = Counter()
    for combo in combos.values():
        assert len({leg['player_id'] for leg in combo['legs']}) == combo['size']
        assert len({ladder_env['combo_stat_key'](leg['card']) for leg in combo['legs']}) == combo['size']
        assert combo['tier_split']['goblin'] == sum(line_tier(leg['card']) == 'Goblin' for leg in combo['legs'])
        assert ladder_env['combo_selection_valid'](combo['legs'])
        usage.update(legs_key(combo))
    assert max(usage.values()) <= 3


def test_model_cohort_without_saved_smoothed_rate_cannot_supply_a_leg():
    card = {'Platform': 'PrizePicks', 'Line Type': 'Standard', 'Stat': 'Assists',
            'Stat Key': ['AST'], 'Period': 'result', 'Available Sides': ['MORE', 'LESS']}
    assert winning_edge(card, 'LESS', .61, 'player-game-mc-v1') is None
