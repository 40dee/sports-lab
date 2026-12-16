"""Collect a separate pregame research snapshot without loading the app."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import math
import os
import time

import requests

from injury_news import LIVE_SNAPSHOT_KEY, PACIFIC, live_status_for, timestamp
from market_compare import normalize_player_name
from odds_fallback import BOARD_MARKETS, MARKETS, decode
from scripts.monte_carlo import query as read_query
from scripts.sync_news import query
from sportsbook_capture import capture_quotes, credit_ceiling
from team_normalization import normalize_team
from the_odds_api import BASE

NAMESPACE = "board_snapshot_60m"
LEAD = timedelta(minutes=60)
GRACE = timedelta(minutes=3)
LOOKAHEAD = timedelta(minutes=15)
MAX_SLATES = 10
BOOKS = "prizepicks,pinnacle"
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"


def now():
    return datetime.now(timezone.utc)


def read(namespace, key):
    rows = query("SELECT payload FROM sports_records WHERE namespace=? AND key=?",
                 [namespace, key], True)
    return json.loads(rows[0][0]["value"]) if rows else None


def save_once(key, payload):
    return bool(query(
        "INSERT INTO sports_records(namespace,key,payload,updated) VALUES (?,?,?,?) "
        "ON CONFLICT(namespace,key) DO NOTHING RETURNING key",
        [NAMESPACE, key, json.dumps(payload, separators=(",", ":")), now().isoformat()], True))


def reserve(limit, markets):
    key = "budget:study"
    cost = credit_ceiling(markets, BOOKS)
    if cost > limit:
        return False
    return bool(query(
        "INSERT INTO sports_records(namespace,key,payload,updated) VALUES (?,?,?,?) "
        "ON CONFLICT(namespace,key) DO UPDATE SET "
        "payload=CAST(CAST(sports_records.payload AS INTEGER)+CAST(excluded.payload AS INTEGER) AS TEXT), "
        "updated=excluded.updated WHERE CAST(sports_records.payload AS INTEGER)+"
        "CAST(excluded.payload AS INTEGER)<=CAST(? AS INTEGER) RETURNING key",
        [NAMESPACE, key, str(cost), now().isoformat(), str(limit)], True))


def request_json(url, **params):
    try:
        response = requests.get(url, params=params, timeout=20)
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}")
        return response.json()
    except requests.RequestException as error:
        raise ValueError(type(error).__name__) from None


def games_due(scoreboard, odds_events, clock):
    odds_by_teams = defaultdict(list)
    for event in odds_events:
        teams = frozenset(normalize_team(event.get(field)) for field in ("home_team", "away_team"))
        odds_by_teams[teams].append(event)
    games = []
    for game in scoreboard["events"]:
        start = timestamp(game.get("date"))
        if not start or start.astimezone(PACIFIC).date() != clock.astimezone(PACIFIC).date():
            continue
        target = start - LEAD
        if not clock - GRACE <= target <= clock + LOOKAHEAD:
            continue
        competitors = game["competitions"][0]["competitors"]
        teams = frozenset(normalize_team(team["team"].get("abbreviation")) for team in competitors)
        matches = [event for event in odds_by_teams[teams]
                   if timestamp(event.get("commence_time"))
                   and abs(timestamp(event["commence_time"]) - start) <= timedelta(minutes=20)]
        event = matches[0] if len(teams) == 2 and "" not in teams and len(matches) == 1 else None
        games.append((str(game["id"]), start, target, event))
    return games


def archive_news():
    live = read("injury_news", LIVE_SNAPSHOT_KEY) or {}
    synced_at = timestamp(live.get("synced_at"))
    if not synced_at or synced_at > now():
        return
    seeded = read(NAMESPACE, "news_seed")
    if seeded is None:
        save_once("news_seed", {"synced_at": synced_at.isoformat()})
        seeded = read(NAMESPACE, "news_seed")
    seed_time = timestamp(seeded["synced_at"])
    for post in live.get("posts", []):
        published = timestamp(post.get("timestamp"))
        if not post.get("link") or not published or published > synced_at:
            continue
        save_once("news:" + post["link"], {
            **post,
            "first_seen_at": synced_at.isoformat() if synced_at > seed_time else None,
            "first_observed_at": synced_at.isoformat(),
        })


def injury_evidence(clock):
    lower = (clock - timedelta(hours=24)).isoformat()
    rows = query(
        "SELECT payload FROM sports_records WHERE namespace=? AND key LIKE 'news:%' "
        "AND json_extract(payload,'$.timestamp')>=? "
        "AND json_extract(payload,'$.first_observed_at')<=?",
        [NAMESPACE, lower, clock.isoformat()], True)
    posts = [json.loads(row[0]["value"]) for row in rows]
    return posts, (read(NAMESPACE, "news_seed") or {}).get("synced_at")


def quotes(body, captured):
    pp = decode(body, captured.isoformat(), captured)
    pin = [row for row in capture_quotes(body, captured.isoformat(), captured, MARKETS)
           if row["Platform"] == "pinnacle" and not row["Market ID"].endswith("_alternate")]
    groups = defaultdict(lambda: {"prizepicks": [], "pinnacle": []})
    for row in [*pp, *pin]:
        key = normalize_player_name(row["Player"], strip_suffix=False), row["Stat Key"]
        group = groups[key]
        group.update(player=row["Player"], player_key=key[0], stat=key[1])
        if row["Platform"] == "prizepicks":
            group["prizepicks"].append({
                "line": row["Line"], "tier": row["Line Type"], "sides": row["Available Sides"],
                "observed_at": row["Odds checked (UTC)"],
            })
        else:
            group["pinnacle"].append({
                "line": row["Line"], "side": row["Direction"], "american_odds": row["Odds"],
                "observed_at": row["Odds checked (UTC)"],
            })
    return list(groups.values())


def annotate(rows, start, clock, posts):
    for row in rows:
        reports = [post for post in posts
                   if live_status_for([post], row["player"], start.isoformat(), now=clock)]
        row["bluesky_status"] = live_status_for(reports, row["player"], start.isoformat(), now=clock)
        row["bluesky_injury_posts"] = [
            {field: post.get(field) for field in
             ("link", "timestamp", "first_seen_at", "first_observed_at")}
            for post in reports]
        seen = [post["first_seen_at"] for post in reports if post.get("first_seen_at")]
        row["bluesky_first_seen_at"] = min(seen) if seen and len(seen) == len(reports) else None
    return rows


def baseline(event_id, clock, start):
    # Read the original provider event payload, including Pinnacle markets
    # at lines different from PrizePicks. Preserve its true receive time.
    rows = query(
        "SELECT payload FROM sports_records WHERE namespace='source' "
        "AND key LIKE ? AND json_extract(payload,'$.event.id')=?",
        ["the_odds_api_game_v2:%:" + event_id, event_id], True)
    saved = [json.loads(row[0]["value"]) for row in rows]
    candidates = [(timestamp(item.get("fetched_at")), item["event"]) for item in saved]
    candidates = [(at, body) for at, body in candidates if at and at < clock
                  and at.astimezone(PACIFIC).date() == start.astimezone(PACIFIC).date()
                  and timestamp(body.get("commence_time"))
                  and abs(timestamp(body["commence_time"]) - start) <= timedelta(minutes=20)]
    if not candidates:
        return None
    received, body = min(candidates, key=lambda item: item[0])
    posts, _seed = injury_evidence(received)
    return {"captured_at": received.isoformat(), "rows": annotate(quotes(body, received), start, received, posts)}


def capture_game(game, key, limit, markets):
    game_id, start, target, event = game
    time.sleep(max(0, (target - now()).total_seconds()))
    if now() > target + GRACE:
        return
    day = start.astimezone(PACIFIC).date().isoformat()
    snapshot_key = f"game:{day}:{game_id}"
    if read(NAMESPACE, snapshot_key):
        return
    metadata = {"game_id": game_id, "slate_date": day, "tipoff": start.isoformat(),
                "target_at": target.isoformat(), "provider": "The Odds API"}
    if not event:
        save_once(snapshot_key, dict(metadata, status="no_unique_provider_game"))
        return
    event_id = str(event["id"])
    if not event_id.isalnum():
        raise ValueError("Invalid event identifier")
    if not save_once("claim:" + snapshot_key, metadata):
        return
    if not reserve(limit, markets):
        save_once(snapshot_key, dict(metadata, status="research_credit_cap"))
        return
    try:
        body = request_json(BASE + "/events/" + event_id + "/odds", apiKey=key,
                            bookmakers=BOOKS, regions="us_dfs", markets=",".join(markets),
                            oddsFormat="american", dateFormat="iso")
    except ValueError as error:
        save_once(snapshot_key, dict(metadata, status="provider_error", error=str(error)))
        return
    captured = now()
    if (body.get("id") != event["id"] or body.get("commence_time") != event["commence_time"]
            or captured > target + GRACE):
        save_once(snapshot_key, dict(metadata, status="response_outside_window_or_wrong_game",
                                    captured_at=captured.isoformat()))
        return
    posts, seed = injury_evidence(captured)
    old = baseline(event_id, captured, start)
    rows = quotes(body, captured)
    if not rows:
        save_once(snapshot_key, dict(metadata, status="no_usable_quotes", captured_at=captured.isoformat()))
        return
    players = {row["player_key"]: {"player_key": row["player_key"], "player": row["player"]}
               for row in [*((old or {}).get("rows") or []), *rows]}
    saved = dict(metadata, status="captured", provider_game_id=event_id,
                 captured_at=captured.isoformat(), news_tracking_started_at=seed,
                 requested_markets=list(markets),
                 rows=annotate(rows, start, captured, posts),
                 player_news=annotate(list(players.values()), start, captured, posts),
                 baseline=old)
    save_once(snapshot_key, saved)
    print("Research snapshot", game_id, "captured", len(saved["rows"]), "player-stat rows", flush=True)


def collect():
    archive_news()
    key = os.getenv("BOARD_SNAPSHOT_ODDS_API_KEY")
    limit = int(os.getenv("BOARD_SNAPSHOT_TOTAL_CREDITS") or "0")
    markets = tuple(dict.fromkeys((os.getenv("BOARD_SNAPSHOT_MARKETS") or ",".join(BOARD_MARKETS)).split(",")))
    if not all(market in BOARD_MARKETS for market in markets):
        raise ValueError("Unsupported research market")
    if not key or limit < credit_ceiling(markets, BOOKS):
        print("Quote capture paused. Configure the research Odds API key, markets and total credit cap.")
        return
    if key in {os.getenv("THE_ODDS_API_KEY"), os.getenv("ODDS_API_KEY")}:
        raise ValueError("Use a separate key to preserve production credits")
    clock = now()
    day = clock.astimezone(PACIFIC).date().isoformat()
    rows = query("SELECT DISTINCT substr(key,6,10) FROM sports_records WHERE namespace=? "
                 "AND key LIKE 'game:%' AND json_extract(payload,'$.status')='captured' LIMIT 10",
                 [NAMESPACE], True)
    if len(rows) >= MAX_SLATES and day not in {row[0]["value"] for row in rows}:
        print("Ten research slates completed.")
        return
    scoreboard = request_json(ESPN, dates=day.replace("-", ""))
    upcoming = [timestamp(event.get("date")) for event in scoreboard["events"]]
    if not any(start and clock - GRACE <= start - LEAD <= clock + LOOKAHEAD for start in upcoming):
        return
    events = request_json(BASE + "/events", apiKey=key, dateFormat="iso")
    games = games_due(scoreboard, events, clock)
    with ThreadPoolExecutor(max_workers=max(1, len(games))) as pool:
        for _ in pool.map(lambda game: capture_game(game, key, limit, markets), games):
            pass


def quote_sets(rows, source):
    grouped = defaultdict(set)
    for row in rows:
        for quote in row[source]:
            if source == "pinnacle":
                grouped[row["player_key"], row["stat"], "main", quote["side"]].add(quote["line"])
            else:
                for side in quote["sides"]:
                    grouped[row["player_key"], row["stat"], quote["tier"], side].add(quote["line"])
    return grouped


def movement(early, late, source):
    before, after = quote_sets(early, source), quote_sets(late, source)
    if source == "pinnacle":
        # Keep just the two-sided main line and count one observation per market.
        def paired(quotes):
            return {key[:-1]: lines for key, lines in quotes.items()
                    if key[-1] == "MORE" and len(lines) == 1
                    and quotes.get((*key[:-1], "LESS")) == lines}
        before, after = paired(before), paired(after)
    matched = before.keys() & after.keys()
    return Counter(matched=len(matched), moved=sum(before[k] != after[k] for k in matched),
                   baseline_only=len(before.keys() - after.keys()),
                   snapshot_only=len(after.keys() - before.keys()))


def grade_lines(snapshot):
    baseline_capture = snapshot["baseline"]["captured_at"]
    tipoff = snapshot["tipoff"]
    rows = read_query(
        """SELECT json_extract(f.payload,'$.card.Player'),
                  json_extract(f.payload,'$.card.Stat'),
                  json_extract(f.payload,'$.card.Line Type'),
                  json_extract(f.payload,'$.card.Line'),
                  json_extract(g.payload,'$.direction'),
                  json_extract(g.payload,'$.actual'),
                  json_extract(f.payload,'$.created_at')
           FROM sports_records f JOIN sports_records g ON g.namespace='grade' AND g.key=f.key
           WHERE f.namespace='forecast' AND json_extract(f.payload,'$.event_id')=?
             AND json_extract(f.payload,'$.result.selection_allowed')=1
             AND json_extract(g.payload,'$.status')='FINAL'
             AND json_extract(f.payload,'$.card.Platform')='prizepicks'
             AND json_extract(f.payload,'$.card.Provider fetched at')=?
           ORDER BY json_extract(f.payload,'$.created_at'), f.key""",
        [snapshot["game_id"], baseline_capture])
    before = quote_sets(snapshot["baseline"]["rows"], "prizepicks")
    after = quote_sets(snapshot["rows"], "prizepicks")
    late_out = {row["player_key"] for row in snapshot["player_news"] if row["bluesky_status"] == "OUT"}
    stats = {label: stat for label, stat in MARKETS.values()}
    seen = set()
    counts = Counter()
    for player, stat, tier, line, side, actual, created_at in rows:
        created, captured, start = map(timestamp, (created_at, snapshot["captured_at"], tipoff))
        if not created or not captured or not start or not created <= captured < start:
            continue
        key = normalize_player_name(player, strip_suffix=False), stats.get(stat), tier, side
        old, new = before.get(key), after.get(key)
        try:
            line, actual = float(line), float(actual)
        except (TypeError, ValueError):
            continue
        if key in seen or not old or len(old) != 1 or line not in old:
            continue
        seen.add(key)
        if key[0] in late_out:
            counts["excluded_out_at_60m"] += 1
            continue
        if not new or len(new) != 1:
            counts["missing_or_ambiguous_60m_line"] += 1
            continue
        if not math.isfinite(actual):
            continue
        for phase, threshold in (("baseline", line), ("snapshot", next(iter(new)))):
            delta = actual - threshold
            outcome = "push" if abs(delta) < 1e-9 else (
                "win" if (delta > 0) == (side == "MORE") else "loss")
            counts[f"{phase}_{outcome}"] += 1
    return counts


def report():
    result = {"slates": {}, "pinnacle": Counter(), "prizepicks": Counter(),
              "fixed_direction_replay": Counter(), "confirmed_scratch_candidates": 0,
              "method": "Existing production Odds API quotes captured at 75m ±3m versus 60m Odds API quotes. "
                        "Replay uses the saved direction and final actual. No reranking or ROI."}
    cursor = "game:"
    while True:
        rows = read_query("SELECT key,payload FROM sports_records WHERE namespace=? "
                          "AND key LIKE 'game:%' AND key>? ORDER BY key LIMIT 10", [NAMESPACE, cursor])
        for cursor, payload in rows:
            snapshot = json.loads(payload)
            slate = result["slates"].setdefault(snapshot["slate_date"], Counter())
            slate[snapshot["status"]] += 1
            old = snapshot.get("baseline")
            if snapshot["status"] != "captured" or not old:
                slate["no_paired_quotes"] += 1
                continue
            tipoff = timestamp(snapshot["tipoff"])
            baseline_lead = (tipoff - timestamp(old["captured_at"])).total_seconds() / 60
            if not 72 <= baseline_lead <= 78:
                slate["production_capture_outside_75m_window"] += 1
                continue
            slate["paired_75m_60m_games"] += 1
            for source in ("pinnacle", "prizepicks"):
                supported = {MARKETS[k.removesuffix("_alternate")][1] for k in snapshot["requested_markets"]}
                baseline_rows = [row for row in old["rows"] if row["stat"] in supported]
                result[source].update(movement(baseline_rows, snapshot["rows"], source))
            start, captured = map(timestamp, (snapshot["tipoff"], snapshot["target_at"]))
            earliest = start - timedelta(minutes=75)
            scratch_players = set()
            seed = timestamp(snapshot.get("news_tracking_started_at"))
            if seed and seed <= earliest:
                slate["scratch_window_covered"] += 1
                for row in snapshot["player_news"]:
                    for post in row["bluesky_injury_posts"]:
                        seen = timestamp(post["first_seen_at"])
                        archived = read(NAMESPACE, "news:" + post["link"])
                        if (row["bluesky_status"] == "OUT" and seen and earliest < seen <= captured
                                and archived and live_status_for([archived], row["player"],
                                    snapshot["tipoff"], now=captured) == "OUT"):
                            scratch_players.add(row["player_key"])
            result["confirmed_scratch_candidates"] += len(scratch_players)
            result["fixed_direction_replay"].update(grade_lines(snapshot))
        if len(rows) < 10:
            break
    result["captured_slates"] = sum(bool(slate["captured"]) for slate in result["slates"].values())
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", action="store_true")
    if parser.parse_args().report:
        print(json.dumps(report(), indent=2, sort_keys=True))
    else:
        collect()
