"""Export saved The Odds API Pinnacle prices from Turso without refreshing odds."""
import json
import os
from datetime import datetime, timedelta

from scripts.compare_anchor_sources import (
    PACIFIC, american, export_parser, number, player_key, selected_players, timestamp, write_export,
)
from scripts.monte_carlo import query

STAT_KEYS = {"player_points": "PTS", "player_rebounds": "REB", "player_assists": "AST"}
# Current boards store The Odds API per-game responses in source. Also read
# compatible odds_cache entries, excluding OddsPapi's bookmakerOdds format.
CACHED_EVENTS = """
    SELECT key, coalesce(json_extract(payload,'$.event'), json_extract(payload,'$.payload')),
           coalesce(json_extract(payload,'$.fetched_at'), updated)
    FROM sports_records
    WHERE namespace=? AND key>? AND
          (?='odds_cache' OR key LIKE 'the_odds_api_game_v2:%')
      AND datetime(coalesce(json_extract(payload,'$.event.commence_time'),
                            json_extract(payload,'$.payload.commence_time'))) >= datetime(?)
      AND datetime(coalesce(json_extract(payload,'$.event.commence_time'),
                            json_extract(payload,'$.payload.commence_time'))) < datetime(?)
    ORDER BY key LIMIT 5
"""


def saved_events(day):
    begin = datetime.combine(day, datetime.min.time(), tzinfo=PACIFIC)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=PACIFIC)
    events = {}
    for namespace in ("odds_cache", "source"):
        cursor = ""
        while True:
            page = query(CACHED_EVENTS, (namespace, cursor, namespace, begin.isoformat(), end.isoformat()))
            for cursor, payload, fetched in page:
                event = json.loads(payload)
                captured = timestamp(fetched)
                started = timestamp(event.get("commence_time"))
                if not all((event.get("id"), captured, started)) or captured >= started:
                    continue
                if not isinstance(event.get("bookmakers"), list):
                    continue
                event_id = str(event["id"])
                # Use one complete saved response, without stitching sides from older captures.
                previous = events.get(event_id)
                if previous is None or captured >= previous[0]:
                    events[event_id] = (captured, event)
            if len(page) < 5:
                break
    return events


def extract(event, captured, players):
    rows = {}
    for book in event["bookmakers"]:
        if book.get("key") != "pinnacle":
            continue
        for market in book.get("markets", []):
            stat = STAT_KEYS.get(market.get("key"))
            if stat is None:
                continue
            observed = timestamp(market.get("last_update")) or timestamp(book.get("last_update"))
            for quote in market.get("outcomes", []):
                player = players.get(player_key(quote.get("description", "")))
                price, line = american(quote.get("price")), number(quote.get("point"))
                side = str(quote.get("name", "")).lower()
                if not player or line is None or price is None or side not in ("over", "under"):
                    continue
                row = rows.setdefault((player, stat, line), {
                    "player": player, "stat": stat, "line": line, "over_american": None,
                    "under_american": None, "quote_timestamp": observed.isoformat() if observed else None,
                    "cache_timestamp": captured.isoformat(), "event_id": str(event["id"]),
                    "event_start": event["commence_time"], "game": [event.get("home_team"), event.get("away_team")],
                })
                field = f"{side}_american"
                if row[field] is not None and row[field] != price:
                    raise SystemExit(f"Conflicting cached {side} prices for {player} {stat} {line:g}")
                row[field] = price
    return rows.values()


def main():
    parser = export_parser(__doc__, "cached_oddsapi_anchors.json")
    args = parser.parse_args()
    players = selected_players(parser, args.players)
    if not os.environ.get("TURSO_DATABASE_URL") or not os.environ.get("TURSO_AUTH_TOKEN"):
        parser.error("TURSO_DATABASE_URL and TURSO_AUTH_TOKEN are required")
    events = saved_events(args.date)
    if not events:
        parser.error("no saved pregame The Odds API events found for that Pacific slate")
    quotes = [row for captured, event in events.values() for row in extract(event, captured, players)]
    write_export(args, "the_odds_api", quotes)


if __name__ == "__main__":
    main()
