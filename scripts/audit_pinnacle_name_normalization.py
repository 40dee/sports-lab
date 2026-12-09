"""Read-only audit of the current PrizePicks board and The Odds API Pinnacle cache."""
import ast
from collections import defaultdict
from datetime import datetime
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import unicodedata
from zoneinfo import ZoneInfo

from market_compare import compare_no_vig
from odds_fallback import MARKETS
from scripts.backtest_mc_v2 import base_name, full_name, identity_rows
from scripts.export_cached_oddsapi_anchors import saved_events
from scripts.monte_carlo import query
from sportsbook_capture import capture_quotes

PACIFIC = ZoneInfo("America/Los_Angeles")
source = ast.parse(Path("app.py").read_text())
scope = {"re": re, "unicodedata": unicodedata}
defs = [node for node in source.body if isinstance(node, ast.FunctionDef)
        and node.name in ("normalize_player", "engine_team_key")]
assert len(defs) == 2, "Expected one live normalization definition"
exec(compile(ast.Module(body=defs, type_ignores=[]), "app.py", "exec"), scope)
normalize_player = scope["normalize_player"]
team_key = scope["engine_team_key"]


def stamp(value):
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result if result.tzinfo else None
    except ValueError:
        return None


def teams(game):
    return tuple(sorted(team_key(team) for team in (game or "").split(" vs ")))


def same_game(card, quote):
    first, second = stamp(card["Start (UTC)"]), stamp(quote["Start (UTC)"])
    return bool(first and second and abs((first - second).total_seconds()) <= 900
                and len(teams(card["Game"])) == 2 and teams(card["Game"]) == teams(quote["Game"]))


def index(names, normalize):
    matches = defaultdict(set)
    for name in names:
        matches[normalize(name)].add(name)
    return matches


def emit(tag, payload):
    print(tag, json.dumps(payload, ensure_ascii=False, sort_keys=True), flush=True)


metadata = "SELECT updated,json_extract(payload,'$.v4_scan_at') FROM sports_records WHERE namespace='board' AND key='board'"
[(updated, scan)] = query(metadata)
board = [
    {"Player": name, "Game": game, "Start (UTC)": start}
    for name, game, start in query("""
        SELECT DISTINCT json_extract(row.value,'$.Player'), json_extract(row.value,'$.Game'),
                        json_extract(row.value,'$.\"Start (UTC)\"')
        FROM sports_records b JOIN json_each(b.payload,'$.v4_rows') row
        WHERE b.namespace='board' AND b.key='board'
          AND lower(json_extract(row.value,'$.Platform'))='prizepicks'
          AND trim(coalesce(json_extract(row.value,'$.Player'),''))<>''
    """)
]
assert query(metadata) == [[updated, scan]], "The board changed during the read; rerun the audit"
assert board, "No saved PrizePicks names found"
scan_day = stamp(scan).astimezone(PACIFIC).date()
board = [card for card in board if (start := stamp(card["Start (UTC)"]))
         and start.astimezone(PACIFIC).date() == scan_day]
assert board, "No PrizePicks games on the saved board scan date"
days = sorted({start.astimezone(PACIFIC).date() for card in board
               if (start := stamp(card["Start (UTC)"]))})
raw_quotes, parsed_quotes, event_rows = [], [], []
for day in days:
    for captured, event in saved_events(day).values():
        if not all(event.get(field) for field in ("home_team", "away_team", "commence_time")):
            continue
        game = event["home_team"] + " vs " + event["away_team"]
        sample = {"Game": game, "Start (UTC)": event["commence_time"]}
        if not any(same_game(card, sample) for card in board):
            continue
        names = {
            outcome["description"].strip()
            for book in event["bookmakers"] if book.get("key") == "pinnacle"
            for market in book.get("markets", [])
            for outcome in market.get("outcomes", [])
            if isinstance(outcome.get("description"), str) and outcome["description"].strip()
        }
        raw_quotes.extend(dict(sample, Player=name) for name in names)
        parsed_quotes.extend(row for row in capture_quotes(event, captured.isoformat(), captured, MARKETS)
                             if row["Platform"] == "pinnacle")
        event_rows.append({"game": game, "captured": captured.isoformat(), "Pinnacle_names": len(names)})

pp_names = {card["Player"] for card in board}
pin_names = {quote["Player"] for quote in raw_quotes}
live_index = index(pin_names, normalize_player)
suffix_index = index(pin_names, base_name)
parsed_index = index({quote["Player"] for quote in parsed_quotes}, normalize_player)
board_by_name = defaultdict(list)
for card in board:
    board_by_name[card["Player"]].append(card)
same_game_names = {}
parsed_same_game_names = {}
for name, cards in board_by_name.items():
    same_game_names[name] = {quote["Player"] for quote in raw_quotes
                             if any(same_game(card, quote) for card in cards)}
    parsed_same_game_names[name] = {quote["Player"] for quote in parsed_quotes
                                    if any(same_game(card, quote) for card in cards)}
matched = {name for name in pp_names if normalize_player(name) in live_index}
matched_same = {name for name, candidates in same_game_names.items()
                if normalize_player(name) in index(candidates, normalize_player)}
suffix_matched = {name for name in pp_names if base_name(name) in suffix_index}
suffix_same = {name for name, candidates in same_game_names.items()
               if base_name(name) in index(candidates, base_name)}
eligible_same = {name for name, candidates in parsed_same_game_names.items()
                 if normalize_player(name) in index(candidates, normalize_player)}

emit("AUDIT_SUMMARY", {
    "board_scan": scan, "board_updated": updated, "days": [d.isoformat() for d in days],
    "PP_names": len(pp_names), "raw_Pinnacle_names": len(pin_names), "parsed_Pinnacle_names": len(parsed_index),
    "live_matched": len(matched), "live_failed": len(pp_names - matched),
    "live_same_game": len(matched_same), "live_eligible_same_game": len(eligible_same),
    "suffix_matched": len(suffix_matched), "suffix_failed": len(pp_names - suffix_matched),
    "suffix_same_game": len(suffix_same),
    "suffix_recoveries_same_game": sorted(suffix_same - matched_same),
    "Pinnacle_names_by_event": sorted(event_rows, key=lambda x: x["game"]),
    "board_games": sorted({card["Game"] for card in board}),
})
emit("AUDIT_PRIZEPICKS_NAMES", sorted(pp_names))
emit("AUDIT_PINNACLE_NAMES", sorted(pin_names))

for name in sorted(pp_names - matched_same):
    candidates = same_game_names[name]
    def similarity(candidate):
        return SequenceMatcher(None, normalize_player(name), normalize_player(candidate)).ratio()
    closest = min(candidates, key=lambda c: (-similarity(c), c)) if candidates else None
    emit("AUDIT_MISS", {
        "pp": name, "closest": closest,
        "score": round(similarity(closest), 3) if closest else None,
        "games": sorted({card["Game"] for card in board_by_name[name]}),
        "matches_other_game": sorted(live_index.get(normalize_player(name), [])),
        "suffix_matches_same_game": sorted(index(candidates, base_name).get(base_name(name), [])),
    })

examples = [
    ("Nikola Jokić", "Nikola Jokic"),
    ("N. Jokic", "Nikola Jokic"),
    ("Derrick Jones Jr.", "Derrick Jones"),
    ("De'Anthony Melton", "DeAnthony Melton"),
    ("Gary Payton II", "Gary Payton"),
]
for pinnacle, prizepicks in examples:
    card = {"Player": prizepicks, "Game": "Team A vs Team B", "Start (UTC)": "2026-12-20T02:00:00Z",
            "Period": "result", "Line": 10.5, "Stat Key": ["PTS"]}
    quotes = [dict(card, Player=pinnacle, Platform="pinnacle", Direction=side, Odds=-110)
              for side in ("MORE", "LESS")]
    direct = compare_no_vig(card, quotes, normalize_player, team_key, lambda c: c["Stat Key"], lambda c: {})
    shadow_same, shadow_game = identity_rows(card, quotes, {base_name(prizepicks): {full_name(prizepicks)}})
    emit("AUDIT_EDGE", {
        "pinnacle": pinnacle, "prizepicks": prizepicks,
        "live_keys": [normalize_player(pinnacle), normalize_player(prizepicks)],
        "live_match": direct is not None, "shadow_keys": [base_name(pinnacle), base_name(prizepicks)],
        "shadow_match": bool(shadow_same and shadow_game),
    })
