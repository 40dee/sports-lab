import pytest
from research.proven_edges_filter import is_eligible_for_research

def test_goblin_fantasy_more_is_allowed():
    record = {"line_type": "Goblin", "stat_type": "Fantasy Score", "direction": "MORE"}
    assert is_eligible_for_research(record) is True

def test_standard_3pm_less_is_allowed():
    record = {"line_type": "Standard", "stat_type": "3PM", "direction": "LESS"}
    assert is_eligible_for_research(record) is True

def test_demon_is_rejected():
    record = {"line_type": "Demon", "stat_type": "Fantasy Score", "direction": "MORE"}
    assert is_eligible_for_research(record) is False

def test_standard_pts_more_is_rejected():
    record = {"line_type": "Standard", "stat_type": "PTS", "direction": "MORE"}
    assert is_eligible_for_research(record) is False

def test_goblin_less_is_rejected():
    record = {"line_type": "Goblin", "stat_type": "Fantasy Score", "direction": "LESS"}
    assert is_eligible_for_research(record) is False

def test_excluded_phantom_bet_is_rejected():
    record = {"line_type": "Goblin", "stat_type": "Fantasy Score", "direction": "MORE", "status": "EXCLUDED_PHANTOM_BET"}
    assert is_eligible_for_research(record) is False
