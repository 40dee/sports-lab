"""Export frozen, settled PrizePicks forecasts using Turso SELECTs only."""
import csv
import json
import math
from collections import Counter, defaultdict
from datetime import datetime

from market_compare import compare_no_vig, fuzzy_name_match, matchup_key, normalize_player_name
from odds_fallback import MARKETS
from scripts import audit_export
from sportsbook_capture import capture_quotes
from team_normalization import normalize_team


CONTEXT_FIELDS = (
    "days_since_last_appearance", "played_previous_day", "last5_minutes",
    "previous5_minutes", "minutes_shift", "out_teammates", "starting_status",
    "usage_adjustment",
)
FIELDS = (
    "forecast_id", "event_id", "player_id", "player", "game", "team", "opponent",
    "season", "stat_type", "stat_key", "period", "line_type", "prizepicks_line",
    "prizepicks_line_source", "forecast_created_at", "game_start", "forecast_model",
    "forecast_direction", "forecast_projection", "forecast_probability",
    "pinnacle_line", "pinnacle_over_american", "pinnacle_under_american",
    "pinnacle_observed_at", "pinnacle_captured_at", "pinnacle_anchor_source",
    "pinnacle_line_gap", "pinnacle_age_minutes", "expected_minutes", "position",
    "pace_factor", "opponent_defense_factor", "component_features_json",
    "game_total", "home_spread", "injury_status", "injury_checked_at",
    *CONTEXT_FIELDS, "actual_value", "outcome", "target_win", "target_more",
)


def stamp(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else None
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


def pages(sql):
    cursor = ""
    while True:
        audit_export.SQL = sql.format(cursor=cursor.replace("'", "''"))
        batch = audit_export.read_rows()
        if not batch:
            return
        yield from batch
        cursor = batch[-1][0]
        if len(batch) < 50:
            return


def columns(card):
    key = card.get("Stat Key")
    if isinstance(key, (list, tuple)):
        return key
    if isinstance(key, str) and key.strip():
        return (key.strip().casefold(),)
    return next(((key,) for label, key in MARKETS.values()
                 if str(card.get("Stat", "")).casefold() == label.casefold()), ())


def same_game(card):
    return matchup_key(card.get("Game"), normalize_team)


def timestamped_pair(book, cutoff):
    observed = stamp(book.get("observed_at"))
    captured = stamp(book.get("captured_at"))
    over = number(book.get("over_price"))
    under = number(book.get("under_price"))
    if (not observed or not captured or max(observed, captured) > cutoff
            or not -5 <= (captured - observed).total_seconds() <= 1800
            or over is None or under is None or abs(over) < 100 or abs(under) < 100):
        return None
    return over, under, observed, captured


def find_anchor(card, market, created, archived, peers):
    line = float(card["Line"])
    # The frozen match was only produced by the exact-line comparator.
    frozen = market.get("books") or [market]
    matches = {pair for book in frozen if book.get("book") == "pinnacle"
               if (pair := timestamped_pair(book, created))}
    if len(matches) == 1:
        return line, matches.pop(), "frozen_exact_match"
    if "fantasy" in str(card.get("Stat", "")).lower():
        return None  # Component markets are not a real Fantasy Score anchor.

    def matching(rows):
        candidates = [q for q in rows if q.get("Platform") == "pinnacle"
                      and fuzzy_name_match(card.get("Player"), q.get("Player"))
                      and (observed := stamp(q.get("Odds checked (UTC)"))) is not None
                      and (captured := stamp(q.get("Provider fetched at"))) is not None
                      and max(observed, captured) <= created]
        for anchor_line in {q["Line"] for q in candidates}:
            found = compare_no_vig(dict(card, Line=anchor_line), candidates + peers,
                                   normalize_player_name, normalize_team, columns, lambda _: None)
            for book in (found or {}).get("books", []):
                if book["book"] == "pinnacle" and (pair := timestamped_pair(book, created)):
                    yield float(anchor_line), pair

    options = [(p, pair, "frozen_card_quote") for p, pair in matching(card.get("Sportsbook Quotes") or [])]
    for captured, quotes in archived:
        if captured <= created:
            options.extend((p, pair, "archived_pinnacle_quote") for p, pair in matching(quotes))
    if not options:
        return None
    def rank(quote):
        return (abs(quote[0] - line), -quote[1][3].timestamp(), quote[0])
    best = min(options, key=rank)
    if any(rank(q) == rank(best) and q[1][:2] != best[1][:2] for q in options):
        return None
    return best


def settled_row(key, forecast, grade):
    card = forecast.get("card") or {}
    result = forecast.get("result") or {}
    created, start = stamp(forecast.get("created_at")), stamp(card.get("Start (UTC)"))
    line, actual = number(card.get("Line")), number(grade.get("actual"))
    direction, outcome = result.get("direction"), grade.get("outcome")
    if (str(card.get("Platform", "")).lower() != "prizepicks" or card.get("Decoded") is False
            or not card.get("Player") or not card.get("Stat") or not created or not start
            or created >= start or line is None or line <= 0 or actual is None
            or direction not in ("MORE", "LESS")):
        return None, "invalid_forecast_or_grade"
    event, grade_event = forecast.get("event_id"), grade.get("event_id")
    if event and grade_event and str(event) != str(grade_event):
        return None, "event_mismatch"
    if abs(actual - line) < 1e-9 or ((actual > line) == (direction == "MORE")) != (outcome == "WIN"):
        return None, "outcome_mismatch"

    availability = result.get("availability") or {}
    checked = stamp(availability.get("checked_at") or availability.get("fetched_at"))
    fetched = stamp(availability.get("fetched_at"))
    injury_status = None
    if availability.get("available") and checked and checked <= created and (not fetched or fetched <= created):
        entries = sorted({str(e["status"]) for e in availability.get("entries", []) if e.get("status")})
        injury_status = " | ".join(entries) if entries else "no_listing"
    context = result.get("predictive_context") or {}
    context_as_of = stamp(context.get("as_of"))
    features = {field: context.get(field) for field in CONTEXT_FIELDS} if context_as_of and context_as_of <= created else {}
    components = [{k: v for k, v in c.items() if k in (
        "Stat", "Games", "Per minute", "Expected minutes", "Pace factor",
        "Position factor", "Projection", "Fantasy weight")}
        for c in result.get("components") or [] if isinstance(c, dict)]

    def mean_factor(field):
        values = [v for c in components if (v := number(c.get(field))) is not None]
        return sum(values) / len(values) if values else None

    game = result.get("game_context") or {}
    game_time = stamp(game.get("fetched_at"))
    if not game_time or game_time > created:
        game = {}
    probability = number(result.get("calibrated_probability"))
    if probability is None:
        probability = number(result.get("estimated_hit_probability"))
    team = result.get("team") or card.get("Team")
    opponent = result.get("opponent") or card.get("Opponent")
    sides = str(card.get("Game") or "").split(" vs ")
    if not opponent and len(sides) == 2 and normalize_team(team):
        if normalize_team(sides[0]) == normalize_team(team):
            opponent = sides[1]
        elif normalize_team(sides[1]) == normalize_team(team):
            opponent = sides[0]
    return dict(
        forecast_id=key, event_id=event, player_id=result.get("player_id"), player=card["Player"],
        game=card.get("Game"), team=team, opponent=opponent, season=forecast.get("season"),
        stat_type=card["Stat"], stat_key="+".join(map(str, columns(card))), period=card.get("Period"),
        line_type=card.get("Line Type"), prizepicks_line=line,
        prizepicks_line_source=card.get("Line Source") or card.get("Tier Source"),
        forecast_created_at=created.isoformat(), game_start=start.isoformat(),
        forecast_model=result.get("forecast_model") or result.get("model_version") or result.get("version"),
        forecast_direction=direction, forecast_projection=number(result.get("projection")),
        forecast_probability=probability, expected_minutes=number(result.get("minutes")),
        position=result.get("position"), pace_factor=mean_factor("Pace factor"),
        opponent_defense_factor=mean_factor("Position factor"),
        component_features_json=json.dumps(components, separators=(",", ":")) if components else None,
        game_total=number(game.get("total")), home_spread=number(game.get("home_spread")),
        injury_status=injury_status, injury_checked_at=checked.isoformat() if injury_status else None,
        actual_value=actual, outcome=outcome, target_win=int(outcome == "WIN"),
        target_more=int(actual > line), **features,
    ), None


def main():
    forecasts = []
    peers = defaultdict(dict)
    skipped = Counter()
    for key, payload, grade in pages("""SELECT f.key,
        json_remove(f.payload,'$.snapshot','$.result.games','$.result.advanced',
          '$.result.position_data','$.result.roster','$.result.analytical_forecast'),g.payload
        FROM sports_records f JOIN sports_records g ON g.namespace='grade' AND g.key=f.key
        WHERE f.namespace='forecast' AND f.key>'{cursor}'
          AND lower(json_extract(f.payload,'$.card.Platform'))='prizepicks'
          AND json_extract(g.payload,'$.status')='FINAL'
          AND json_extract(g.payload,'$.outcome') IN ('WIN','LOSS')
        ORDER BY f.key LIMIT 50"""):
        forecast, grade = json.loads(payload), json.loads(grade)
        row, reason = settled_row(key, forecast, grade)
        if row is None:
            skipped[reason] += 1
            continue
        card = forecast["card"]
        peers[same_game(card)].setdefault((card["Player"], card.get("Start (UTC)")), []).append(row["forecast_created_at"])
        # Keep all valid names for anchor matching, even if the pick cannot be exported.
        result = forecast.get("result") or {}
        if result.get("selection_allowed") is not True:
            skipped["selection_not_allowed"] += 1
            continue
        forecasts.append((row, card, result.get("market") or {}))

    archive = defaultdict(list)
    for _, payload in pages("""SELECT key,json_object(
        'fetched_at',json_extract(payload,'$.fetched_at'),
        'event',json_set(json_extract(payload,'$.event'),'$.bookmakers',
            json((SELECT json_group_array(json(book.value)) FROM json_each(payload,'$.event.bookmakers') book
             WHERE json_extract(book.value,'$.key')='pinnacle'))))
        FROM sports_records WHERE namespace='source'
        AND key LIKE 'the_odds_api_game_v2:%' AND key>'{cursor}' ORDER BY key LIMIT 50"""):
        record = json.loads(payload)
        event = record.get("event") or {}
        captured = stamp(record.get("fetched_at"))
        if captured and all(event.get(k) for k in ("id", "home_team", "away_team", "commence_time")):
            quotes = capture_quotes(event, captured.isoformat(), captured, MARKETS)
            if quotes:
                archive[same_game(quotes[0])].append((captured, quotes))

    coverage, anchors, outcomes, stat_counts, anchored_stats = (Counter() for _ in range(5))
    with open("training_data.csv", "w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=FIELDS)
        writer.writeheader()
        for row, card, market in forecasts:
            game = same_game(card)
            cutoff = stamp(row["forecast_created_at"])
            player_rows = [{"Player": name, "Start (UTC)": start, "Platform": "prizepicks", "Game": card["Game"]}
                           for (name, start), timestamps in peers[game].items()
                           if any(t <= row["forecast_created_at"] for t in timestamps)]
            anchor = find_anchor(card, market, cutoff, archive[game], player_rows)
            if anchor:
                line, (over, under, observed, captured), source = anchor
                row.update(pinnacle_line=line, pinnacle_over_american=over, pinnacle_under_american=under,
                           pinnacle_observed_at=observed.isoformat(), pinnacle_captured_at=captured.isoformat(),
                           pinnacle_anchor_source=source, pinnacle_line_gap=row["prizepicks_line"] - line,
                           pinnacle_age_minutes=round((cutoff - captured).total_seconds() / 60, 4))
                anchors[source] += 1
                anchored_stats[row["stat_type"]] += 1
            writer.writerow(row)
            coverage.update(k for k, v in row.items() if v is not None and v != "")
            outcomes[row["outcome"]] += 1
            stat_counts[row["stat_type"]] += 1
    if not forecasts:
        raise RuntimeError("No qualifying settled forecasts were exported.")
    print("TRAINING_SUMMARY", json.dumps({
        "rows": len(forecasts), "outcomes": outcomes, "skipped": skipped, "anchors": anchors,
        "missing_pinnacle": len(forecasts) - sum(anchors.values()),
        "by_stat": stat_counts, "anchored_by_stat": anchored_stats,
        "first_forecast": min(row["forecast_created_at"] for row, _, _ in forecasts),
        "last_forecast": max(row["forecast_created_at"] for row, _, _ in forecasts),
        "feature_coverage": {field: coverage[field] for field in FIELDS},
    }, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
