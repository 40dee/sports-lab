"""Slate-wide exposure control for newly saved Standard suggestions."""

from collections import Counter
from decimal import Decimal
from hashlib import sha256
import json

MAX_LEG_USES = 3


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
    signature = json.dumps(legs_key(combo), separators=(",", ":"))
    return "std-diversified:" + combo["day"] + ":" + sha256(signature.encode()).hexdigest()


def choose_additions(saved, candidates):
    """Keep the candidate order, trying tighter ceilings for small portfolios."""
    used = Counter(leg for combo in saved.values() for leg in legs_key(combo))
    proposals = {}
    groups = {}
    for combo in candidates:
        key = portfolio_id(combo)
        if key in saved or key in proposals:
            continue
        proposals[key] = (combo, legs_key(combo))
        groups.setdefault(combo["size"], []).append(key)
    if not proposals:
        return {}

    sizes = sorted(groups, reverse=True)
    orderings = [list(proposals)]
    for size_order in (sizes, list(reversed(sizes))):
        for offset in range(len(sizes)):
            rotated = size_order[offset:] + size_order[:offset]
            orderings.append([
                groups[size][i] for i in range(max(map(len, groups.values())))
                for size in rotated if i < len(groups[size])
            ])

    best, best_value = {}, (0, 0)
    for ceiling in range(MAX_LEG_USES, max(1, max(used.values(), default=0)) - 1, -1):
        for order in orderings:
            additions = {}
            counts = used.copy()
            for key in order:
                combo, legs = proposals[key]
                if any(counts[leg] >= ceiling for leg in legs):
                    continue
                additions[key] = dict(combo, id=key)
                counts.update(legs)
            if not additions or 10 * max(counts.values()) > 3 * (len(saved) + len(additions)):
                continue
            value = (len({combo["size"] for combo in additions.values()}), len(additions))
            if value > best_value:
                best, best_value = additions, value
    return best


def saved_portfolio(store, day):
    prefix = "std-diversified:" + day + ":"
    if callable(getattr(store, "query", None)):
        rows = store.query(
            "SELECT key,payload FROM sports_records WHERE namespace=? AND key LIKE ? ORDER BY key",
            ("combo", prefix + "%"), True,
        )
        return {key: json.loads(payload) for key, payload in rows}
    return {key: combo for key, combo in store.items("combo") if key.startswith(prefix)}


def save_portfolio(store, day, candidates, stamp, encode):
    for _ in range(4):
        saved = saved_portfolio(store, day)
        additions = choose_additions(saved, candidates)
        if not additions:
            return saved, 0
        if not callable(getattr(store, "query", None)):
            for key, combo in additions.items():
                store.put("combo", key, combo, immutable=True)
            return dict(saved, **additions), len(additions)

        # The unique batch key serializes writers across processes. The same SQL
        # statement writes the marker and the entire balanced batch or neither.
        marker = f"{day}:standard:diversification:{len(saved)}"
        batch = [("combo_suggestions", marker, encode({"count": len(additions)}), stamp)]
        batch.extend(("combo", key, encode(combo), stamp) for key, combo in additions.items())
        values = tuple(value for row in batch for value in row)
        try:
            store.query("INSERT INTO sports_records VALUES " + ",".join(["(?,?,?,?)"] * len(batch)), values)
        except Exception:
            if set(saved_portfolio(store, day)) == set(saved):
                raise
            continue
        cache = getattr(store, "_read_cache", None)
        if cache is not None:
            for key in list(cache):
                if key[0] == "combo_audit" or key[:2] == ("items", "combo"):
                    cache.pop(key, None)
                elif key[:2] == ("get", "combo") and key[2] in additions:
                    cache.pop(key, None)
        return dict(saved, **additions), len(additions)
    raise RuntimeError("Standard suggestions changed during concurrent builds.")
