"""Canonical NBA team identities; unknown or ambiguous aliases fail closed."""
import re
import unicodedata
from functools import lru_cache

def _key(name):
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", str(name or "")).lower())

_ALIASES = {}
for _code, *_names in [["ATL","Atlanta Hawks","Atlanta","Hawks"],["BOS","Boston Celtics","Boston","Celtics"],["BKN","Brooklyn Nets","Brooklyn","Nets","BRK"],["CHA","Charlotte Hornets","Charlotte","Hornets","CHO"],["CHI","Chicago Bulls","Chicago","Bulls"],["CLE","Cleveland Cavaliers","Cleveland","Cavaliers","Cavs"],["DAL","Dallas Mavericks","Dallas","Mavericks","Mavs"],["DEN","Denver Nuggets","Denver","Nuggets"],["DET","Detroit Pistons","Detroit","Pistons"],["GSW","Golden State Warriors","Golden State","Warriors","GS"],["HOU","Houston Rockets","Houston","Rockets"],["IND","Indiana Pacers","Indiana","Pacers"],["LAC","Los Angeles Clippers","LA Clippers","Clippers"],["LAL","Los Angeles Lakers","LA Lakers","Lakers"],["MEM","Memphis Grizzlies","Memphis","Grizzlies"],["MIA","Miami Heat","Miami","Heat"],["MIL","Milwaukee Bucks","Milwaukee","Bucks"],["MIN","Minnesota Timberwolves","Minnesota","Timberwolves","Wolves"],["NOP","New Orleans Pelicans","New Orleans","Pelicans","NO","NOLA"],["NYK","New York Knicks","New York","Knicks","NY"],["OKC","Oklahoma City Thunder","Oklahoma City","Thunder"],["ORL","Orlando Magic","Orlando","Magic"],["PHI","Philadelphia 76ers","Philadelphia","76ers","Sixers"],["PHX","Phoenix Suns","Phoenix","Suns","PHO"],["POR","Portland Trail Blazers","Portland","Trail Blazers","Blazers"],["SAC","Sacramento Kings","Sacramento","Kings"],["SAS","San Antonio Spurs","San Antonio","Spurs","SA"],["TOR","Toronto Raptors","Toronto","Raptors"],["UTA","Utah Jazz","Utah","Jazz","UTAH"],["WAS","Washington Wizards","Washington","Wizards","WSH"]]:
    for _name in [_code, *_names]:
        _alias = _key(_name)
        if _alias in _ALIASES and _ALIASES[_alias] != _code:
            raise ValueError("Ambiguous NBA team alias")
        _ALIASES[_alias] = _code

def normalize_team(name):
    """Return a canonical three-letter NBA code, or empty string if unknown."""
    return _team_code(str(name or ""))


# Board comparisons ask for the same few names many thousands of times.
@lru_cache(maxsize=1024)
def _team_code(name):
    return _ALIASES.get(_key(name), "")
