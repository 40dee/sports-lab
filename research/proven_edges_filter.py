"""
Proven Edges Research Filter (v2)
Standalone classification module for historical analysis.
"""

def is_excluded_record(record: dict) -> bool:
    """Returns True if the record has been explicitly excluded."""
    status = str(record.get("status", "") or "").strip()
    excl_status = str(record.get("exclusion_status", "") or "").strip()
    
    if status in ("EXCLUDED_DEMON", "EXCLUDED_PHANTOM_BET"):
        return True
    if excl_status in ("EXCLUDED_DEMON", "EXCLUDED_PHANTOM_BET"):
        return True
        
    return False

def is_eligible_for_research(record: dict) -> bool:
    """Returns True if the record matches the proven edge classifications."""
    if is_excluded_record(record):
        return False
        
    line_type = str(record.get("line_type", "") or "").strip()
    stat = str(record.get("stat_type", "") or record.get("stat", "") or "").strip()
    direction = str(record.get("direction", "") or "").strip().upper()

    # Reject PASS directions outright
    if direction == "PASS":
        return False

    # Goblin Fantasy Score MORE
    if line_type == "Goblin" and stat == "Fantasy Score" and direction == "MORE":
        return True

    # Standard 3PM LESS
    if line_type == "Standard" and stat == "3PM" and direction == "LESS":
        return True

    # Reject everything else
    return False
