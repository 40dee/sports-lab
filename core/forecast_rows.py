"""Saved forecast identity and research rows shared by API and Streamlit."""

import hashlib
import json
import re
from decimal import Decimal

import pandas as pd


RESEARCH_COLUMNS = (
    'ID', 'Line type', 'Stat columns', 'Period',
    'Selectable', 'Grade status', 'Start (UTC)', 'Player',
    'Platform', 'Stat', 'Line', 'Pick',
    'Forecast model', 'Analytical forecast', 'Projection', 'Estimated hit probability',
    'Raw hit probability', 'Market', 'Available sides', 'Actual',
    'Outcome', 'Created (UTC)', 'Event', 'Game date',
)


def _forecast_rows(store):
    reader = getattr(store, 'forecast_items', None)
    return reader() if callable(reader) else store.items('forecast')


def identity(card):
    fields = (
        "Fixture ID",
        "Platform",
        "Player",
        "Stat Key",
        "Period",
        "Line",
        "Line Type",
    )
    values = [str(card.get(field)) for field in fields]
    return hashlib.sha256(json.dumps(values, sort_keys=True, allow_nan=False).encode()).hexdigest()


def utc_timestamp(value):
    """Fast scalar timestamp parsing for saved rows; invalid values stay missing."""
    try:
        stamp = pd.Timestamp(value)
        if pd.isna(stamp):
            return pd.NaT
        return stamp.tz_localize('UTC') if stamp.tzinfo is None else stamp.tz_convert('UTC')
    except (TypeError, ValueError, OverflowError):
        return pd.NaT


def _base_market_columns(card):
    if str(card["Period"]).lower() != "result":
        return None
    name = str(card["Stat"]).lower()
    name = re.sub(r"\s*\(incl\.?\s*overtime\)\s*", "", name)
    name = name.replace("over under player ", "").strip()
    mapping = {
        "points": ["PTS"],
        "rebounds": ["REB"],
        "assists": ["AST"],
        "steals": ["STL"],
        "blocks": ["BLK"],
        "turnovers": ["TOV"],
        "3 point fg": ["FG3M"],
        "3 point field goals": ["FG3M"],
        "points + rebounds": ["PTS", "REB"],
        "points + assists": ["PTS", "AST"],
        "assists + rebounds": ["AST", "REB"],
        "rebounds + assists": ["REB", "AST"],
        "points + assists + rebounds": ["PTS", "AST", "REB"],
        "points + rebounds + assists": ["PTS", "REB", "AST"],
        "blocks + steals": ["BLK", "STL"],
        "steals + blocks": ["STL", "BLK"],
    }
    return mapping.get(name)




def fantasy_weights(card):
    name = str(card.get("Stat", "")).lower()
    if (
        "fantasy" in name
        and card.get("Platform") == "prizepicks"
        and str(card.get("Period", "")).lower() == "result"
    ):
        return {
            "PTS": 1.0,
            "REB": 1.2,
            "AST": 1.5,
            "STL": 3.0,
            "BLK": 3.0,
            "TOV": -1.0,
        }
    return None


def market_columns(card):
    weights = fantasy_weights(card)
    return list(weights) if weights else _base_market_columns(card)



def market_signature(card, event_id=None, across_platforms=False, *,
                     columns_for=market_columns, weights_for=fantasy_weights):
    """Stable market identity; scan IDs and tier-label corrections are metadata."""
    import re
    import unicodedata
    def clean(value):
        value = unicodedata.normalize('NFKD', str(value or ''))
        return re.sub(r'[^a-z0-9]', '', value.encode('ascii', 'ignore').decode().lower())
    player = str(card.get('Player') or '')
    if ',' in player:
        last, first = player.split(',', 1)
        player = first + ' ' + last
    start = utc_timestamp(card.get('Start (UTC)'))
    teams=str(card.get('Game') or '').split(' vs ')
    game = '|'.join(sorted(clean(team) for team in teams)) if len(teams)==2 else clean(card.get('Game'))
    # Refuse to merge unknown events or unknown players on weak metadata.
    if not player or (not event_id and (not game or pd.isna(start))):
        return ('unverified', identity(card))
    try:
        line = Decimal(str(card['Line'])).normalize()
        if not line.is_finite():
            raise ValueError('Invalid line')
        columns = tuple(sorted(columns_for(card) or ()))
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return ('unverified', identity(card))
    if not columns:
        return ('unverified', identity(card))
    scoring = tuple(sorted((weights_for(card) or {}).items()))
    event = ('espn', str(event_id)) if event_id else ('fixture', game, start.isoformat())
    return (event, clean(player), columns, scoring, clean(card.get('Period') or 'fullgame'),
            str(line), '' if across_platforms else clean(card.get('Platform')))


def unique_forecasts(records, across_platforms=False, *, signature_for=market_signature):
    """Earliest original forecast wins; source records remain untouched."""
    def created(item):
        stamp = utc_timestamp(item[1].get('created_at'))
        return (pd.isna(stamp), stamp.value if pd.notna(stamp) else 0, str(item[0]))
    kept = {}
    for key, frozen in sorted(records, key=created):
        signature = signature_for(frozen.get('card') or {}, frozen.get('event_id'), across_platforms)
        kept.setdefault(signature, (key, frozen))
    return list(kept.values())


def research_rows(store, columns=market_columns, across_platforms=False, *,
                  deduplicate=unique_forecasts):
    rows = []
    paired_reader = getattr(store, "research_forecasts_with_grades", None)
    if callable(paired_reader):
        records, grades = paired_reader()
    else:
        grades = dict(store.items("grade"))
        reader = getattr(store, "research_forecast_items", None)
        records = reader() if callable(reader) else _forecast_rows(store)
    for key, frozen in deduplicate(records, across_platforms=across_platforms):
        grade = grades.get(key)
        card = frozen["card"]
        result = frozen["result"]
        start=utc_timestamp(card.get("Start (UTC)"))

        rows.append({
            "ID": key,
            "Line type": card.get("Line Type") or card.get("Line type") or "Unverified",
            "Stat columns": columns(card),
            "Period": card.get("Period","fullgame"),
            "Selectable": result.get("selection_allowed") is not False and result.get("direction") in ("MORE","LESS") and not result.get("tie") and (result.get("direction") in card["Available Sides"] if isinstance(card.get("Available Sides"), (list, tuple)) else str(card.get("Line Type") or card.get("Line type") or "").lower() in ("standard", "regular")),
            "Grade status": (grade or {}).get("status"),
            "Start (UTC)": card.get("Start (UTC)"),
            "Player": card["Player"],
            "Platform": card["Platform"],
            "Stat": card["Stat"],
            "Line": card["Line"],
            "Pick": result["direction"],
            "Forecast model": result.get("forecast_model"),
            "Analytical forecast": result.get("analytical_forecast"),
            "Projection": result["projection"],
            "Estimated hit probability": __import__("probability_calibration").display_probability(result),
            "Raw hit probability": __import__("probability_calibration").raw_probability(result),
            "Market": result.get("market"),
            "Available sides": card.get("Available Sides"),
            "Actual": (
                grade.get("actual")
                if grade
                else None
            ),
            "Outcome": (
                grade.get("outcome")
                if grade
                else "PENDING"
            ),
            "Created (UTC)": frozen["created_at"],
            "Event": frozen["event_id"],
            "Game date": start.tz_convert("America/Los_Angeles").strftime("%Y-%m-%d") if pd.notna(start) else "Unknown",
        })

    return rows
