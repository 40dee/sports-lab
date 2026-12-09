import ast
from pathlib import Path

import pytest

from market_compare import compare_no_vig, fuzzy_name_match
from scripts.backtest_mc_v2 import anchors, base_name, stamp


CASES = (
    ("Nikola Jokic", "N. Jokic"),
    ("Derrick Jones Jr.", "Derrick Jones"),
    ("Herbert Jones", "Herb Jones"),
    ("Michael Porter Jr.", "Mike Porter"),
    ("Nikola Jokić", "Nikola Jokic"),
    ("De'Anthony Melton", "DeAnthony Melton"),
)


def market(prizepicks, pinnacle):
    card = {"Player": prizepicks, "Platform": "prizepicks", "Game": "Team A vs Team B",
            "Start (UTC)": "2026-12-09T02:00:00Z", "Period": "result",
            "Line": 12.5, "Stat Key": ["PTS"], "Odds checked (UTC)": "2026-12-09T00:50:00Z"}
    quotes = [
        dict(card, Player=pinnacle, Platform="pinnacle", Direction=side, Odds=-110,
             **{"Fixture ID": "game", "Market ID": stat, "Stat Key": [stat],
                "Provider fetched at": "2026-12-09T00:55:00Z"})
        for stat in ("PTS", "REB", "AST") for side in ("MORE", "LESS")
    ]
    return card, quotes


def compare(card, rows):
    return compare_no_vig(card, rows, str.lower, str.lower, lambda c: c["Stat Key"], lambda _: {})


@pytest.mark.parametrize("prizepicks,pinnacle", CASES)
def test_aliases_reach_live_and_shadow_quotes(prizepicks, pinnacle):
    assert fuzzy_name_match(prizepicks, pinnacle)
    card, quotes = market(prizepicks, pinnacle)
    assert compare(card, quotes)["book"] == "pinnacle"
    assert set(anchors(card, quotes, stamp("2026-12-09T01:00:00Z"))) == {"PTS", "REB", "AST"}


@pytest.mark.parametrize("suffix", ("Jr.", "Sr", "II", "III", "IV", "V"))
def test_app_normalizer_strips_player_suffixes(suffix):
    tree = ast.parse(Path("app.py").read_text())
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "normalize_player")
    scope = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "app.py", "exec"), scope)
    assert scope["normalize_player"](f"Derrick Jones {suffix}") == "derrickjones"
    assert scope["normalize_player"](f"Jones {suffix}, Derrick") == "derrickjones"


def test_conflicting_suffixes_and_wrong_surnames_do_not_match():
    assert not fuzzy_name_match("Gary Payton II", "Gary Payton Sr.")
    assert not fuzzy_name_match("Nikola Jokic", "N. Jovic")
    assert not fuzzy_name_match("Herbert Jones", "Herb Williams")


def test_ambiguous_initial_is_rejected_when_two_prizepicks_players_qualify():
    card, quotes = market("Nikola Jokic", "N. Jokic")
    other = dict(card, Player="Nick Jokic")
    assert compare(card, [card, other, *quotes]) is None
    names = {base_name(row["Player"]): {row["Player"]} for row in (card, other)}
    with pytest.raises(ValueError, match="ambiguous player identity"):
        anchors(card, quotes, stamp("2026-12-09T01:00:00Z"), forecast_names=names)


def test_exact_provider_name_wins_and_one_quote_pair_cannot_mix_players():
    card, exact = market("Herbert Jones", "Herbert Jones")
    _, alias = market("Herbert Jones", "Herb Jones")
    alias = [dict(row, Odds=-150 if row["Direction"] == "MORE" else 130) for row in alias]
    assert compare(card, [*alias, *exact])["over_price"] == -110
    assert compare(card, [exact[0], alias[1]]) is None
