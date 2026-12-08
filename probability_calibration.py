import math

def calibrated_probability(raw):
    try:
        p = float(raw)
    except (TypeError, ValueError):
        return None
    return min(0.90*p, 0.60) if math.isfinite(p) and 0 <= p <= 1 else None

def raw_probability(result):
    side = result.get("direction")
    if side not in ("MORE", "LESS"):
        return None
    raw = result.get("raw_p_" + side.lower())
    return raw if raw is not None else result.get("estimated_hit_probability")

def display_probability(result):
    raw = raw_probability(result)
    if result.get("forecast_model") == "player-game-mc-v1":
        return raw
    return calibrated_probability(raw)
