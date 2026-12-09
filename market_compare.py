"""Cross-provider sportsbook comparison using exact semantic market identity."""
from datetime import datetime
from functools import lru_cache
from sportsbook_capture import BOOKS
from power_devig import power_devig
import math
import re
import unicodedata

BOOK_WEIGHTS = {
    "pinnacle": 3.0,
    "fanduel": 1.5,
    "draftkings": 1.5,
    "betmgm": 1.0,
    "bovada": 1.0,
}


_SUFFIX = re.compile(r"(?:\s*,\s*|\s+)(jr|sr|ii|iii|iv|v)\.?$", re.IGNORECASE)
_NICKNAMES = {"herb": "herbert", "mike": "michael"}


def _clean(value):
    value = unicodedata.normalize("NFKD", value)
    return re.sub(r"[^a-z0-9]", "", value.lower())


@lru_cache(maxsize=4096)
def _name_parts(value):
    suffix = _SUFFIX.search(value)
    name = value[:suffix.start()] if suffix else value
    if "," in name:
        last, first = name.split(",", 1)
        name = first.strip() + " " + last.strip()
        if not suffix and (suffix := _SUFFIX.search(name)):
            name = name[:suffix.start()]
    words = tuple(filter(None, map(_clean, name.split())))
    return words, suffix[1].lower() if suffix else ""


def normalize_player_name(name, *, strip_suffix=True):
    words, suffix = _name_parts(str(name or "").strip())
    return "".join(words) + ("" if strip_suffix else suffix)


def fuzzy_name_match(pp_name, pin_name):
    """Compare normalized spellings, a provider initial, or a known nickname."""
    pp, pp_suffix = _name_parts(str(pp_name or "").strip())
    pin, pin_suffix = _name_parts(str(pin_name or "").strip())
    if not pp or not pin or (pp_suffix and pin_suffix and pp_suffix != pin_suffix):
        return False
    if "".join(pp) == "".join(pin):
        return True
    if len(pp) < 2 or len(pin) < 2 or pp[1:] != pin[1:]:
        return False
    if len(pin[0]) == 1 and len(pp[0]) > 1 and pin[0] == pp[0][0]:
        return True
    return _NICKNAMES.get(pp[0], pp[0]) == _NICKNAMES.get(pin[0], pin[0])


def matchup_key(value, team_key):
    keys = tuple(sorted(team_key(name) for name in str(value or "").split(" vs ")))
    return keys if len(keys) == 2 and all(keys) and keys[0] != keys[1] else None


def _book_player(name, rows, prizepicks_names):
    # Keep one identity per book, even if two players are quoted at different lines.
    exact = normalize_player_name(name, strip_suffix=False)
    candidates = {normalize_player_name(row.get("Player"), strip_suffix=False): row["Player"]
                  for row in rows if fuzzy_name_match(name, row.get("Player"))}
    if exact in candidates:
        return exact
    base = normalize_player_name(name)
    normalized = {key for key, raw in candidates.items() if normalize_player_name(raw) == base}
    possible = normalized or candidates.keys()
    if len(possible) != 1:
        return None
    key = next(iter(possible))
    if any(fuzzy_name_match(other, candidates[key])
           for other in prizepicks_names if normalize_player_name(other, strip_suffix=False) != exact):
        return None
    return key


def sharp_weighted_market(market):
    """Derive a display copy from saved per-book pairs; never mutate a forecast."""
    books=market.get('books') or []
    if len(books)<2:return market
    try:
        if not all(isinstance(b,dict) and all(math.isfinite(float(b[k])) and 0<=float(b[k])<=1 for k in ('more','less'))
                   and abs(float(b['more'])+float(b['less'])-1)<1e-6 for b in books):return market
        weights=[BOOK_WEIGHTS.get(b['book'],1.0) for b in books]
        more=sum(float(b['more'])*w for b,w in zip(books,weights))/sum(weights)
    except (KeyError,TypeError,ValueError):return market
    return dict(market,book='consensus',more=more,less=1-more,book_count=len(books),consensus_method='sharp-weighted-no-vig')

def compare_no_vig(card, rows, normalize_player, team_key, columns, fantasy_weights):
    from team_normalization import normalize_team
    team_key = normalize_team
    def stamp(value):
        try:
            result=datetime.fromisoformat(str(value).replace("Z","+00:00"))
            return result if result.tzinfo else None
        except (TypeError,ValueError):
            return None
    def period(value):
        value=normalize_player(value or "fullgame")
        return "fullgame" if value in ("result","fullgame","game","full","match") else value
    start = stamp(card.get("Start (UTC)"))
    game = matchup_key(card.get("Game"), team_key)
    name = card.get("Player")
    own_columns=tuple(sorted(columns(card) or []))
    scoring=tuple(sorted((fantasy_weights(card) or {}).items()))
    if not start or not game or not own_columns or not normalize_player_name(name):
        return None

    books, prizepicks_names = {}, set()
    for row in rows:
        book = str(row.get("Platform", "")).lower()
        if book not in BOOKS and book != "prizepicks":
            continue
        other = stamp(row.get("Start (UTC)"))
        if not other or abs((other - start).total_seconds()) > 900:
            continue
        if matchup_key(row.get("Game"), team_key) != game:
            continue
        if book == "prizepicks":
            prizepicks_names.add(row.get("Player"))
        else:
            books.setdefault(book, []).append((row, other))

    pairs={}
    for book, game_rows in books.items():
        player = _book_player(name, (row for row, _ in game_rows), prizepicks_names)
        if not player:
            continue
        for row, other in game_rows:
            if normalize_player_name(row.get("Player"), strip_suffix=False) != player:
                continue
            observed=stamp(row.get("Odds checked (UTC)"))
            captured=stamp(row.get("Provider fetched at"))
            if observed and observed>=start:continue
            if captured and (captured>=start or (observed and not -5<=(captured-observed).total_seconds()<=1800)):continue
            if tuple(sorted(columns(row) or []))!=own_columns:continue
            if tuple(sorted((fantasy_weights(row) or {}).items()))!=scoring:continue
            if period(row.get("Period"))!=period(card.get("Period")):continue
            try:
                line,other_line,price=float(card["Line"]),float(row["Line"]),float(row["Odds"])
                if not all(math.isfinite(v) for v in (line,other_line,price)):continue
                if line!=other_line or abs(price)<100:continue
            except (KeyError,TypeError,ValueError):continue
            direction=str(row.get("Direction","")).upper()
            if direction not in ("MORE","LESS"):continue
            probability=100/(price+100) if price>0 else -price/(-price+100)
            # Pair within a sportsbook's own market, never across two snapshots.
            key=(book,str(row.get("Fixture ID") or other.isoformat()),str(row.get("Market ID") or own_columns),
                 str(row.get("Odds checked (UTC)") or ""),str(row.get("Provider fetched at") or ""))
            pairs.setdefault(key,{}).setdefault(direction,set()).add((price,probability))
    valid={}
    for pair_key,sides in pairs.items():
        if set(sides)!={"MORE","LESS"} or any(len(v)!=1 for v in sides.values()):continue
        over,under=next(iter(sides["MORE"])),next(iter(sides["LESS"]))
        if pair_key[0] == "pinnacle":
            try:
                more, less = power_devig(over[0], under[0])
            except ValueError:
                continue
        else:
            total = over[1] + under[1]
            more, less = over[1] / total, under[1] / total
        valid.setdefault(pair_key[0],{})[(over[0],under[0])]={"book":pair_key[0],"over_price":over[0],"under_price":under[0],
            "more":more,"less":less,"observed_at":pair_key[3] or None,"captured_at":pair_key[4] or None,"match_method":"teams-time-player-stat-period-line"}
    books=[next(iter(values.values())) for values in valid.values() if len(values)==1]
    if not books:return None
    if len(books)==1:
        return dict(books[0],books=[books[0]],book_count=1,consensus_method="equal-weight-no-vig")
    weights=[BOOK_WEIGHTS.get(book["book"],1.0) for book in books]
    total_weight=sum(weights)
    more=sum(book["more"]*w for book,w in zip(books,weights))/total_weight
    return {"book":"consensus","more":more,"less":1-more,"books":books,"book_count":len(books),
            "match_method":"teams-time-player-stat-period-line","consensus_method":"sharp-weighted-no-vig"}

