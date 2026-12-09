"""OddsPapi Pinnacle input for MC V2 shadow research."""
import math
import os
import re
import time

import pandas as pd
import requests

from scripts.backtest_mc_v2 import game_match, norm, stamp

BASE = "https://api.oddspapi.io/v4"
STAT_KEYS = {"points": "PTS", "rebounds": "REB", "assists": "AST"}


def fixture_fields(fixture):
    return {
        "Fixture ID": str(fixture["fixtureId"]),
        "Game": f'{fixture["participant1Name"]} vs {fixture["participant2Name"]}',
        "Start (UTC)": fixture["startTime"],
    }


def pinnacle_rows(payload, fixture, catalog, fetched_at):
    book = payload.get("bookmakerOdds", {}).get("pinnacle", {})
    if book.get("bookmakerIsActive") is not True or book.get("suspended") is not False:
        return []
    if payload.get("statusId") != 0 or fixture["Fixture ID"] != str(payload.get("fixtureId")):
        return []
    if stamp(payload.get("startTime")) != stamp(fixture["Start (UTC)"]):
        return []

    rows = []
    for market_id, market in book.get("markets", {}).items():
        definition = catalog.get(market_id, {})
        if market.get("marketActive") is not True or definition.get("playerProp") is not True:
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
                if player.get("active") is not True:
                    continue
                name = player.get("playerName")
                timestamps = [player[field] for field in ("changedAt", "bookmakerChangedAt")
                              if player.get(field) is not None]
                observed = [stamp(value) for value in timestamps]
                if not name or not observed or any(
                    not t or not 0 <= (fetched_at - t).total_seconds() <= 1800 for t in observed
                ):
                    continue
                # Each side has its own change time. Once both qualify, pair
                # within this fixture response by market and provider player ID.
                rows.append(dict(fixture, **{
                    "Platform": "pinnacle", "Player": name, "Stat Key": stat,
                    "Period": "result", "Line": line, "Direction": direction,
                    "Odds": player.get("priceAmerican"), "Market ID": f"oddspapi:{market_id}:{player_id}",
                    "Odds checked (UTC)": fetched_at.isoformat(), "Provider fetched at": fetched_at.isoformat(),
                }))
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
        except (requests.RequestException, ValueError):
            # Request exceptions can include the credential-bearing URL.
            raise ValueError(f"OddsPapi {path} request failed") from None

    start = pd.Timestamp(day, tz="America/Los_Angeles")
    end = start + pd.DateOffset(days=1)
    fixtures = fetch("/fixtures", sportId=11, statusId=0, **{
        "from": start.tz_convert("UTC").isoformat(), "to": end.tz_convert("UTC").isoformat(),
    })
    games = [fixture_fields(fixture) for fixture in fixtures if fixture.get("tournamentSlug") == "nba"]
    matched = {}
    for card in cards:
        matches = [game for game in games if game_match(card, game)]
        if len(matches) == 1:
            matched[matches[0]["Fixture ID"]] = matches[0]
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
        rows.extend(pinnacle_rows(payload, fixture, catalog, pd.Timestamp.now(tz="UTC")))
    return rows
