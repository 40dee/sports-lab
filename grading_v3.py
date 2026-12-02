"""Pure grading policy; no database or provider access."""
import re
import unicodedata
from difflib import SequenceMatcher
import requests

class PermanentGradingError(ValueError):
    pass

class IdentityReviewRequired(ValueError):
    pass

class TemporaryGradingError(Exception):
    pass

def direction_for(result):
    raw = result.get("direction")
    direction = raw.strip().upper() if isinstance(raw, str) else ""
    if direction not in {"MORE", "LESS", "PASS"}:
        raise PermanentGradingError("invalid_direction")
    return direction

def normalized_name(value):
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", str(value or "")).lower())

def roster_candidate(name, team_id, roster, boxscore):
    """Only exact normalized names with independent same-team evidence settle."""
    target = normalized_name(name)
    if not target or not team_id:
        raise IdentityReviewRequired("missing_identity_evidence")
    candidates = {}
    for row in roster:
        if str(row.get("team_id")) != str(team_id) or not row.get("id"):
            continue
        candidate = normalized_name(row.get("name"))
        score = SequenceMatcher(None, target, candidate).ratio()
        if score >= .94:
            candidates[str(row["id"])] = (score, candidate)
    ranked = sorted(candidates.items(), key=lambda item: item[1][0], reverse=True)
    if not ranked or (len(ranked) > 1 and ranked[0][1][0] - ranked[1][1][0] < .05):
        raise IdentityReviewRequired("ambiguous_or_missing_roster_match")
    player_id, (_, candidate) = ranked[0]
    if candidate != target:
        raise IdentityReviewRequired("fuzzy_candidate_requires_confirmation")
    matches = {str(row.get("id")) for row in boxscore
               if str(row.get("team_id")) == str(team_id)
               and normalized_name(row.get("name")) == target}
    if matches != {player_id}:
        raise IdentityReviewRequired("roster_boxscore_conflict")
    return player_id

def retry_policy(error, attempts):
    if isinstance(error, PermanentGradingError):
        category, temporary = "invalid_forecast", False
    elif isinstance(error, IdentityReviewRequired):
        category, temporary = "identity_review", False
    elif isinstance(error, TemporaryGradingError):
        category, temporary = "temporary_data", True
    elif isinstance(error, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        category, temporary = "network_failure", True
    elif isinstance(error, requests.exceptions.HTTPError):
        status = error.response.status_code if error.response is not None else None
        temporary = status in (408, 429, 500, 502, 503, 504)
        category = "temporary_http_failure" if temporary else "permanent_http_failure"
    elif isinstance(error, (ValueError, KeyError, TypeError)):
        category, temporary = "data_validation_failure", False
    else:
        category, temporary = "unexpected_code_failure", False
    delay = (5, 15, 30, 60)[attempts-1] if temporary and 1 <= attempts < 5 else None
    if delay is not None and isinstance(error, requests.exceptions.HTTPError):
        raw = error.response.headers.get("Retry-After", "") if error.response is not None else ""
        if raw.isdigit():
            delay = max(delay, (int(raw)+59)//60)
    return category, delay
