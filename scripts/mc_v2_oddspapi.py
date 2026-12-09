"""OddsPapi Pinnacle input for MC V2 shadow research."""
import json
import math
import os
import re
import time
from collections import Counter
from functools import lru_cache

import pandas as pd
import requests

from market_compare import fuzzy_name_match
from scripts.backtest_mc_v2 import game_match, norm, stamp

BASE = "https://api.oddspapi.io/v4"
STAT_KEYS = {"points": "PTS", "rebounds": "REB", "assists": "AST"}


def log_rejection(reason, **details):
    print("MC_V2_ODDSPAPI_REJECTION", json.dumps(dict(reason=reason, **details)), flush=True)


def fixture_fields(fixture):
    return {
        "Fixture ID": str(fixture["fixtureId"]),
        "Game": f'{fixture["participant1Name"]} vs {fixture["participant2Name"]}',
        "Start (UTC)": fixture["startTime"],
    }


def pinnacle_rows(payload, fixture, catalog, fetched_at, expected_players=()):
    expected = set(expected_players)

    @lru_cache(maxsize=None)
    def requested_names(raw):
        return {name for name in expected if fuzzy_name_match(name, raw)}

    fixture_id = fixture["Fixture ID"]
    book = payload.get("bookmakerOdds", {}).get("pinnacle", {})
    if book.get("bookmakerIsActive") is not True or book.get("suspended") is not False:
        log_rejection("Market missing" if not book else "Pinnacle inactive or suspended", fixture_id=fixture_id)
        return []
    if payload.get("statusId") != 0 or fixture["Fixture ID"] != str(payload.get("fixtureId")):
        log_rejection("Fixture not pregame or identity mismatch", fixture_id=fixture_id,
                      provider_fixture=payload.get("fixtureId"), status=payload.get("statusId"))
        return []
    if stamp(payload.get("startTime")) != stamp(fixture["Start (UTC)"]):
        log_rejection("Timestamp rejected", fixture_id=fixture_id,
                      fixture_start=fixture["Start (UTC)"], response_start=payload.get("startTime"))
        return []

    rows = []
    seen_players = set()
    seen_markets = set()
    raw_players = set()
    raw_reasons = Counter()
    for market_id, market in book.get("markets", {}).items():
        raw_names = {name for outcome in market.get("outcomes", {}).values()
                     for player in outcome.get("players", {}).values()
                     for name in requested_names(str(player.get("playerName") or ""))}
        raw_players.update(raw_names)
        if raw_names:
            definition = catalog.get(market_id)
            if not definition:
                reason = "Market catalog ID missing"
            elif definition.get("playerProp") is not True:
                reason = "Market playerProp flag rejected"
            elif norm(definition.get("period")) not in {"result", "fullgame", "game", "full", "match"}:
                reason = "Market period rejected"
            else:
                reason = "Market reached stat and line validation"
            for name in raw_names:
                raw_reasons[name, reason] += 1
        definition = catalog.get(market_id, {})
        # A pregame snapshot can retain prices while market and quote flags
        # are inactive. Require valid prices and timestamps for both sides.
        if definition.get("playerProp") is not True:
            continue
        if norm(definition.get("period")) not in {"result", "fullgame", "game", "full", "match"}:
            continue
        name = str(definition.get("marketName", "")).lower().strip()
        stat = STAT_KEYS.get(norm(definition.get("marketType"))) or STAT_KEYS.get(
            re.sub(r"\s*\(incl\.?\s*overtime\)\s*$", "", name.removeprefix("over under player "))
        )
        try:
            line = float(definition["handicap"])
        except (KeyError, TypeError, ValueError):
            continue
        if not stat or not math.isfinite(line) or line <= 0:
            continue
        directions = {
            str(item["outcomeId"]): {"over": "MORE", "under": "LESS"}.get(norm(item.get("outcomeName")))
            for item in definition.get("outcomes", []) if "outcomeId" in item
        }
        for outcome_id, outcome in market.get("outcomes", {}).items():
            direction = directions.get(outcome_id)
            if not direction:
                continue
            for player_id, player in outcome.get("players", {}).items():
                name = player.get("playerName")
                targeted = requested_names(str(name or ""))
                seen_players.update(targeted)
                seen_markets.update((player, stat) for player in targeted)
                try:
                    price = float(player.get("priceAmerican"))
                except (TypeError, ValueError):
                    price = math.nan
                if not math.isfinite(price) or abs(price) < 100:
                    if targeted:
                        log_rejection("Invalid American odds", fixture_id=fixture_id, player=name,
                                      stat=stat, line=line, side=direction)
                    continue
                timestamps = [player[field] for field in ("changedAt", "bookmakerChangedAt")
                              if player.get(field) is not None]
                observed = [stamp(value) for value in timestamps]
                if not name or not observed or any(
                    not t or not 0 <= (fetched_at - t).total_seconds() <= 1800 for t in observed
                ):
                    if targeted:
                        log_rejection("Timestamp rejected", fixture_id=fixture_id, player=name, stat=stat,
                                      line=line, side=direction, observed=timestamps, fetched_at=fetched_at.isoformat())
                    continue
                # Each side has its own change time. Once both qualify, pair
                # within this fixture response by market and provider player ID.
                rows.append(dict(fixture, **{
                    "Platform": "pinnacle", "Player": name, "Stat Key": stat,
                    "Period": "result", "Line": line, "Direction": direction,
                    "Odds": price, "Market ID": f"oddspapi:{market_id}:{player_id}",
                    "Odds checked (UTC)": fetched_at.isoformat(), "Provider fetched at": fetched_at.isoformat(),
                }))
    log_rejection("Fixture quote inventory", fixture_id=fixture_id, markets=len(book.get("markets", {})),
                  requested_players=len(expected), raw_requested_players=len(raw_players))
    for (name, reason), count in sorted(raw_reasons.items()):
        log_rejection(reason, fixture_id=fixture_id, player=name, markets=count)
    for name in sorted(expected):
        if name not in seen_players:
            log_rejection("Player missing" if name not in raw_players else "No supported player market",
                          fixture_id=fixture_id, player=name, stats=list(STAT_KEYS.values()))
        else:
            for stat in STAT_KEYS.values():
                if (name, stat) not in seen_markets:
                    log_rejection("Market missing", fixture_id=fixture_id, player=name, stat=stat)
    return rows


def fetch_pinnacle_quotes(cards, day):
    key = os.environ.get("ODDSPAPI_KEY")
    if not key:
        raise ValueError("ODDSPAPI_KEY is required for OddsPapi research anchors")

    def fetch(path, **params):
        try:
            response = requests.get(BASE + path, params=dict(params, apiKey=key, language="en"), timeout=25)
            response.raise_for_status()
            return response.json()
        except requests.HTTPError as error:
            code = error.response.status_code if error.response is not None else None
            reason = "401 Unauthorized" if code == 401 else f"HTTP {code}"
            log_rejection(reason, endpoint=path, fixture_id=params.get("fixtureId"))
            raise ValueError(f"OddsPapi {path}: {reason}") from None
        except (requests.RequestException, ValueError) as error:
            # Exception text can contain the credential-bearing URL.
            reason = type(error).__name__
            log_rejection(reason, endpoint=path, fixture_id=params.get("fixtureId"))
            raise ValueError(f"OddsPapi {path}: {reason}") from None

    start = pd.Timestamp(day, tz="America/Los_Angeles")
    end = start + pd.DateOffset(days=1)
    fixtures = fetch("/fixtures", sportId=11, statusId=0, **{
        "from": start.tz_convert("UTC").isoformat(), "to": end.tz_convert("UTC").isoformat(),
    })
    games = [fixture_fields(fixture) for fixture in fixtures if fixture.get("tournamentSlug") == "nba"]
    matched = {}
    players_by_fixture = {}
    for card in cards:
        matches = [game for game in games if game_match(card, game)]
        if len(matches) == 1:
            fixture_id = matches[0]["Fixture ID"]
            matched[fixture_id] = matches[0]
            players_by_fixture.setdefault(fixture_id, set()).add(card["Player"])
        else:
            log_rejection("Fixture missing" if not matches else "Fixture ambiguous",
                          player=card["Player"], game=card["Game"], start=card["Start (UTC)"],
                          stats=list(STAT_KEYS.values()))
    if not matched:
        return []

    markets = fetch("/markets")
    if isinstance(markets, dict):
        markets = markets.get("markets", markets.get("data"))
    catalog = {str(market["marketId"]): market for market in markets if market.get("sportId") in (11, "11")}
    rows = []
    for index, (fixture_id, fixture) in enumerate(matched.items()):
        if index:
            time.sleep(0.5)
        try:
            payload = fetch("/odds", fixtureId=fixture_id, bookmakers="pinnacle", oddsFormat="american", verbosity=3)
        except ValueError:
            continue
        rows.extend(pinnacle_rows(payload, fixture, catalog, pd.Timestamp.now(tz="UTC"),
                                  players_by_fixture[fixture_id]))
    return rows
