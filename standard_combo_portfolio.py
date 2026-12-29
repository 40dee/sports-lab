"""Slate-wide exposure control for newly saved Standard suggestions."""

from collections import Counter
from decimal import Decimal
from hashlib import sha256
import json

MAX_LEG_USES = 3
MAX_SLATE_COMBOS = 15


def legs_key(combo):
    keys = set()
    for leg in combo["legs"]:
        card = leg["card"]
        stat = leg.get("proven_edge", {}).get("group") or leg.get("stat_group") or card["Stat Key"]
        if isinstance(stat, (list, tuple)):
            stat = "+".join(stat)
        keys.add((
            str(leg["event_id"]), str(leg["player_id"]),
            "+".join(sorted(str(stat).lower().replace(" ", "").split("+"))),
            str(Decimal(str(card["Line"])).normalize()), leg["direction"].upper(),
        ))
    return tuple(sorted(keys))


def portfolio_id(combo):
    legs = legs_key(combo)
    if combo.get("tier_split"):
        # Version new suggestions without replacing immutable, pre-ladder history.
        legs = (combo["selection_revision"], legs)
    signature = json.dumps(legs, separators=(",", ":"))
    return "std-diversified:" + combo["day"] + ":" + sha256(signature.encode()).hexdigest()


def slate_combo_budget(distinct_legs):
    return min(MAX_SLATE_COMBOS, (distinct_legs + 1) // 2)


def choose_additions(saved, candidates, *, preferred=()):
    """Pick the highest score first, then rotate through sizes, players and games."""
    used = Counter(leg for combo in saved.values() for leg in legs_key(combo))
    proposals = {}
    available_legs = set(used)
    for combo in candidates:
        legs = legs_key(combo)
        available_legs.update(legs)
        key = portfolio_id(combo)
        if key not in saved and (key not in proposals or combo["ranking_score"] > proposals[key][0]["ranking_score"]):
            proposals[key] = (combo, legs)

    # Budget one combo for every two distinct legs, rounded up for thin slates.
    limit = slate_combo_budget(len(available_legs))
    sizes = {combo["size"] for combo in saved.values()}
    players = Counter()
    games = Counter()
    for (game, player, *_), count in used.items():
        players[player] += count
        games[game] += count

    def priority(key):
        combo, legs = proposals[key]
        score = -combo["ranking_score"]
        if not sizes:
            return (key not in preferred, score, key)
        size = combo["size"]
        return (
            size in sizes,
            key not in preferred,
            sum(used[leg] for leg in legs) / size,
            sum(players[leg[1]] for leg in legs) / size,
            sum(games[leg[0]] for leg in legs) / size,
            score,
            key,
        )

    additions = {}
    while proposals and len(saved) + len(additions) < limit:
        key = min(proposals, key=priority)
        combo, legs = proposals.pop(key)
        if any(used[leg] >= MAX_LEG_USES for leg in legs):
            continue
        additions[key] = dict(combo, id=key)
        sizes.add(combo["size"])
        used.update(legs)
        players.update(leg[1] for leg in legs)
        games.update(leg[0] for leg in legs)
    return additions


def saved_portfolio(store, day):
    prefix = "std-diversified:" + day + ":"
    if callable(getattr(store, "query", None)):
        rows = store.query(
            "SELECT key,payload FROM sports_records WHERE namespace=? AND key LIKE ? ORDER BY key",
            ("combo", prefix + "%"), True,
        )
        return {key: json.loads(payload) for key, payload in rows}
    return {key: combo for key, combo in store.items("combo") if key.startswith(prefix)}


def save_portfolio(store, day, candidates, stamp, encode, *, preferred=()):
    # Rebuild the active portfolio from current candidates. Historical records
    # remain immutable and can be linked again when their legs qualify.
    selected = choose_additions({}, candidates, preferred=preferred)
    for _ in range(4):
        historical = saved_portfolio(store, day)
        additions = {key: combo for key, combo in selected.items() if key not in historical}
        if not additions:
            return selected, 0, len(historical)
        if not callable(getattr(store, "query", None)):
            for key, combo in additions.items():
                store.put("combo", key, combo, immutable=True)
            return selected, len(additions), len(historical)

        # Keep the batch marker and new records atomic across concurrent builds.
        marker = f"{day}:standard:diversification:{len(historical)}"
        batch = [("combo_suggestions", marker, encode({"count": len(additions)}), stamp)]
        batch.extend(("combo", key, encode(combo), stamp) for key, combo in additions.items())
        values = tuple(value for row in batch for value in row)
        try:
            store.query("INSERT INTO sports_records VALUES " + ",".join(["(?,?,?,?)"] * len(batch)), values)
        except Exception:
            if set(saved_portfolio(store, day)) == set(historical):
                raise
            continue
        cache = getattr(store, "_read_cache", None)
        if cache is not None:
            for key in list(cache):
                if key[0] == "combo_audit" or key[:2] == ("items", "combo"):
                    cache.pop(key, None)
                elif key[:2] == ("get", "combo") and key[2] in additions:
                    cache.pop(key, None)
        return selected, len(additions), len(historical)
    raise RuntimeError("Standard suggestions changed during concurrent builds.")
