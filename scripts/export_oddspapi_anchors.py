"""Export active OddsPapi Pinnacle main-line player props for one NBA slate."""
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from scripts.compare_anchor_sources import (
    PACIFIC, american, export_parser, number, player_key, selected_players, timestamp, write_export,
)

BASE = "https://api.oddspapi.io/v4"
STAT_KEYS = {"points": "PTS", "rebounds": "REB", "assists": "AST"}


def fetch(key, path, **params):
    url = BASE + path + "?" + urlencode(dict(params, apiKey=key, language="en"))
    try:
        with urlopen(url, timeout=30) as response:
            return json.load(response)
    except HTTPError as error:
        raise SystemExit(f"OddsPapi {path} returned HTTP {error.code}") from None
    except (URLError, TimeoutError, ValueError):
        raise SystemExit(f"Could not read OddsPapi {path}") from None


def market_stat(definition):
    label = str(definition.get("marketName", "")).strip().lower()
    label = re.sub(r"\s*\(incl\.?\s*overtime\)\s*$", "", label)
    return STAT_KEYS.get(str(definition.get("marketType", "")).lower()) or STAT_KEYS.get(
        label.removeprefix("over under player ")
    )


def extract(fixture, catalog, players):
    book = fixture.get("bookmakerOdds", {}).get("pinnacle", {})
    if fixture.get("statusId") != 0 or book.get("bookmakerIsActive") is not True or book.get("suspended"):
        return []
    rows = {}
    for market_id, market in book.get("markets", {}).items():
        definition = catalog.get(market_id, {})
        stat, line = market_stat(definition), number(definition.get("handicap"))
        if not stat or line is None or line <= 0 or definition.get("playerProp") is not True:
            continue
        if player_key(definition.get("period", "")) not in {"result", "game", "fullgame", "full", "match"}:
            continue
        if market.get("marketActive") is not True:
            continue
        sides = {str(o["outcomeId"]): str(o.get("outcomeName", "")).strip().lower()
                 for o in definition.get("outcomes", []) if "outcomeId" in o}
        for outcome_id, outcome in market.get("outcomes", {}).items():
            side = sides.get(outcome_id)
            if side not in ("over", "under"):
                continue
            for player_id, quote in outcome.get("players", {}).items():
                player = players.get(player_key(quote.get("playerName", "")))
                price = american(quote.get("priceAmerican"))
                if not player or price is None or quote.get("active") is not True or quote.get("mainLine") is not True:
                    continue
                row = rows.setdefault((market_id, player_id), {
                    "player": player, "stat": stat, "line": line, "over_american": None,
                    "under_american": None, "quote_timestamp": None, "event_id": str(fixture["fixtureId"]),
                    "event_start": fixture.get("startTime"), "game": [
                        fixture.get("participant1Name"), fixture.get("participant2Name")],
                    "over_timestamp": None, "under_timestamp": None,
                })
                row[f"{side}_american"] = price
                observed = timestamp(quote.get("bookmakerChangedAt")) or timestamp(quote.get("changedAt"))
                row[f"{side}_timestamp"] = observed.isoformat() if observed else None
    for row in rows.values():
        times = [t for side in ("over", "under") if (t := timestamp(row[f"{side}_timestamp"]))]
        row["quote_timestamp"] = max(times).isoformat() if times else None
    return list(rows.values())


def main():
    parser = export_parser(__doc__, "oddspapi_anchors.json")
    parser.add_argument("--fixture-id", action="append", help="Limit to this OddsPapi fixture ID; repeat per game")
    args = parser.parse_args()
    players = selected_players(parser, args.players)
    key = os.environ.get("ODDSPAPI_KEY")
    if not key:
        parser.error("ODDSPAPI_KEY is required")
    begin = datetime.combine(args.date, datetime.min.time(), tzinfo=PACIFIC)
    end = datetime.combine(args.date + timedelta(days=1), datetime.min.time(), tzinfo=PACIFIC)
    fixture_ids = list(dict.fromkeys(args.fixture_id or []))
    if not fixture_ids:
        fixtures = fetch(key, "/fixtures", sportId=11, statusId=0, **{
            "from": begin.astimezone(timezone.utc).isoformat(), "to": end.astimezone(timezone.utc).isoformat(),
        })
        for fixture in fixtures:
            start = timestamp(fixture.get("startTime"))
            if fixture.get("tournamentSlug") == "nba" and start and begin <= start < end:
                fixture_ids.append(str(fixture["fixtureId"]))
    if not fixture_ids:
        parser.error("no upcoming NBA fixtures found for that Pacific slate")
    markets = fetch(key, "/markets")
    if isinstance(markets, dict):
        markets = markets.get("markets", markets.get("data"))
    if not isinstance(markets, list):
        parser.error("unexpected OddsPapi market catalog")
    catalog = {str(row["marketId"]): row for row in markets if str(row.get("sportId")) == "11"}
    if not catalog:
        parser.error("OddsPapi did not return a basketball market catalog")
    quotes = []
    for i, fixture_id in enumerate(fixture_ids):
        if i:
            time.sleep(0.5)
        fixture = fetch(key, "/odds", fixtureId=fixture_id, bookmakers="pinnacle", oddsFormat="american", verbosity=3)
        start = timestamp(fixture.get("startTime"))
        if str(fixture.get("fixtureId")) != fixture_id or fixture.get("tournamentSlug") != "nba" or not start or not begin <= start < end:
            parser.error(f"fixture {fixture_id} does not match the requested NBA slate")
        quotes.extend(extract(fixture, catalog, players))
    write_export(args, "oddspapi", quotes)


if __name__ == "__main__":
    main()
