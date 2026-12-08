"""Freeze a live pick with the existing player-game Monte Carlo V1 simulator."""
import hashlib
import json

import pandas as pd

from scripts.game_monte_carlo import FANTASY, VERSION, probabilities, simulate


def stat_group(card, columns, fantasy_weights):
    if str(card.get("Period", "")).lower() not in ("result", "fullgame"):
        return None
    if fantasy_weights:
        return "fantasy"
    groups = {("AST",): "assists", ("FG3M",): "3pm", ("AST", "PTS", "REB"): "pra"}
    return groups.get(tuple(sorted(columns or ())))


def promote(result, card, season, event_id, columns, weights, store):
    cutoff = pd.Timestamp.now(tz="UTC")
    start = pd.to_datetime(card["Start (UTC)"], utc=True)
    day = start.tz_convert("America/Los_Angeles").date().isoformat()
    group = (event_id, str(card["Player"]))
    seed = int.from_bytes(hashlib.sha256(repr((day, group)).encode()).digest()[:8], "big")

    try:
        history = result["games"]
        if isinstance(history, dict):
            history = store.get("source", history["source_ref"])["data"]
        if isinstance(history, str):
            history = json.loads(history)
        pace = float(result["components"][0]["Pace factor"])
        box, minutes, sample_size = simulate(history, min(cutoff, start), season, pace, seed)
    except (KeyError, TypeError, ValueError, IndexError) as error:
        raise ValueError("MC V1 requires complete pregame history and a valid pace.") from error

    values = sum(box[column] * weight for column, weight in FANTASY.items()) / 10 if weights else sum(
        box[column] for column in columns
    )
    line = float(card["Line"])
    tails = probabilities(values, line)
    more, less = tails["conditional_more"], tails["conditional_less"]
    direction = "PASS"
    if more is not None and more != less and not (result.get("injury_news_context") or {}).get("out"):
        direction = "MORE" if more > less else "LESS"
    probability = {"MORE": more, "LESS": less}.get(direction)
    projection = float(values.mean())
    spread = float(values.std())

    from probability_calibration import display_probability, raw_probability
    analytical = {
        "direction": result["direction"],
        "raw": raw_probability(result),
        "probability": display_probability(result),
    }
    promoted = dict(result,
        forecast_model=VERSION, analytical_forecast=analytical,
        projection=projection, gap=projection - line, tie=False,
        standardized_gap=abs(projection - line) / spread if spread > 1e-9 else None,
        ranking_games=sample_size,
        minutes=float(minutes.mean()), direction=direction, direction_method=VERSION,
        raw_p_more=more, raw_p_less=less, p_more=more, p_less=less,
        estimated_hit_probability=probability, probability_sample_games=sample_size,
        probability_method=VERSION, probability_note="MC V1 simulation conditional on playing and no push.",
    )
    for field in ("direction_tau", "legacy_estimated_hit_probability", "calibrated_probability"):
        promoted.pop(field, None)
    return promoted
