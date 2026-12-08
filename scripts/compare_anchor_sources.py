"""Compare American prices on identical Pinnacle player prop lines."""
import argparse
import json
import math
import re
import unicodedata
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

STATS = ("PTS", "REB", "AST")
PACIFIC = ZoneInfo("America/Los_Angeles")
TOLERANCE = 0.05


def player_key(name):
    name = str(name).strip()
    if "," in name:
        last, first = name.split(",", 1)
        name = f"{first} {last}"
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", ascii_name.lower())


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else None
    except ValueError:
        return None


def number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (ValueError, TypeError):
        return None


def american(value):
    price = number(value)
    return int(price) if price is not None and abs(price) >= 100 and price.is_integer() else None


def export_parser(description, output):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("players", nargs=5, help="Five distinct player names, each quoted")
    parser.add_argument("--date", type=date.fromisoformat, default=datetime.now(PACIFIC).date(),
                        help="Pacific slate date (YYYY-MM-DD, defaults to today)")
    parser.add_argument("--output", type=Path, default=Path(output))
    return parser


def write_export(args, source, quotes):
    document = {"source": source, "slate_date": args.date.isoformat(), "players": args.players,
                "quotes": sorted(quotes, key=lambda row: (row["player"], row["stat"], row["line"], row["event_id"]))}
    args.output.write_text(json.dumps(document, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(f"Wrote {len(document['quotes'])} quote rows to {args.output}")


def selected_players(parser, names):
    players = {player_key(name): name for name in names}
    if len(players) != 5 or "" in players:
        parser.error("provide five distinct player names")
    return players


def index_quotes(document, players):
    index = {}
    events = {}
    for row in document["quotes"]:
        key = (player_key(row["player"]), row["stat"], row["line"])
        if key[0] not in players or key[1] not in STATS:
            raise ValueError(f"Unexpected player or stat in {document['source']}: {key}")
        events.setdefault(key[0], set()).add(row["event_id"])
        if key in index and index[key] != row:
            raise ValueError(f"Ambiguous quote for {key} in {document['source']}")
        index[key] = row
    for player, ids in events.items():
        if len(ids) > 1:
            raise ValueError(f"Multiple events for {player} in {document['source']}")
    return index


def implied(price):
    return 100 / (price + 100) if price > 0 else -price / (-price + 100)


def describe(row):
    if row is None:
        return "missing"
    over = f"{row['over_american']:+d}" if row["over_american"] is not None else "missing"
    under = f"{row['under_american']:+d}" if row["under_american"] is not None else "missing"
    return f"{row['line']:g} {over}/{under} @ {row['quote_timestamp'] or 'unknown time'}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("oddspapi_json", type=Path)
    parser.add_argument("odds_api_json", type=Path)
    args = parser.parse_args()
    direct, cache = [json.loads(path.read_text(encoding="utf-8"))
                     for path in (args.oddspapi_json, args.odds_api_json)]
    if direct["source"] != "oddspapi" or cache["source"] != "the_odds_api":
        parser.error("supply the OddsPapi export first and The Odds API export second")
    if direct["slate_date"] != cache["slate_date"]:
        parser.error("the exports must use the same Pacific slate date")
    players = selected_players(parser, direct["players"])
    if players.keys() != selected_players(parser, cache["players"]).keys():
        parser.error("the exports must name the same five players")
    try:
        left, right = (index_quotes(document, players) for document in (direct, cache))
    except ValueError as error:
        parser.error(str(error))

    present = [0, 0]
    two_way = [0, 0]
    matched = 0
    print("Player | Stat | Line | OddsPapi O/U | Cached Odds API O/U | Cached minus direct (pp) | Status")
    for player, name in players.items():
        for stat in STATS:
            lines = [{key[2] for key in index if key[:2] == (player, stat)} for index in (left, right)]
            for i, index in enumerate((left, right)):
                present[i] += bool(lines[i])
                two_way[i] += any(all(index[player, stat, line][f"{side}_american"] is not None
                                      for side in ("over", "under")) for line in lines[i])
            within = False
            for line in sorted(lines[0] | lines[1]) or [None]:
                a, b = left.get((player, stat, line)), right.get((player, stat, line))
                notes, deltas = [], []
                for i, (label, row) in enumerate((("OddsPapi", a), ("Odds API", b))):
                    if row is None:
                        notes.append(f"{label}: {'line mismatch' if lines[i] else 'prop missing'}")
                    else:
                        notes.extend(f"{label}: missing {side}" for side in ("over", "under")
                                     if row[f"{side}_american"] is None)
                for side in ("over", "under"):
                    field = f"{side}_american"
                    x, y = a.get(field) if a else None, b.get(field) if b else None
                    if x is not None and y is not None:
                        deltas.append((side, implied(y) - implied(x)))
                if any(abs(delta) > TOLERANCE + 1e-12 for _, delta in deltas):
                    notes.append("outside 5 pp tolerance (potentially stale)")
                elif len(deltas) == 2:
                    notes.append("within tolerance")
                    within = True
                diff = ", ".join(f"{side} {100 * delta:+.2f}" for side, delta in deltas) or "—"
                print(f"{name} | {stat} | {line if line is not None else '—'} | {describe(a)} | "
                      f"{describe(b)} | {diff} | {', '.join(notes)}")
            matched += within
    for i, label in enumerate(("OddsPapi", "The Odds API")):
        print(f"{label}: {present[i]}/15 props present, {two_way[i]}/15 with both sides at one line")
    print(f"Both sides match within tolerance at the same line: {matched}/15 props")


if __name__ == "__main__":
    main()
