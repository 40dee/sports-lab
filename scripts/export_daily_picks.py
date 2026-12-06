"""Export saved pregame forecasts; no provider requests or database writes."""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from scripts.monte_carlo import query

def main():
    now = datetime.now(timezone.utc)
    day = now.astimezone(ZoneInfo("America/Los_Angeles")).date()
    rows = query("""SELECT key, json_extract(payload,'$.card'),
        json_extract(payload,'$.created_at'),
        json_extract(payload,'$.result.direction'),
        json_extract(payload,'$.result.projection'),
        json_extract(payload,'$.result.estimated_hit_probability'),
        json_extract(payload,'$.result.selection_allowed'),
        json_extract(payload,'$.result.tie')
        FROM sports_records WHERE namespace='forecast'
        AND substr(json_extract(payload,'$.card."Start (UTC)"'),1,10) IN (?,?)""",
        (day.isoformat(), (day+timedelta(days=1)).isoformat()))
    picks = {}
    for key, raw, created, side, projection, probability, allowed, tie in rows:
        card = json.loads(raw or "{}")
        try:
            start = datetime.fromisoformat(card["Start (UTC)"].replace("Z","+00:00"))
            frozen = datetime.fromisoformat(created.replace("Z","+00:00"))
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        if start.tzinfo is None or frozen.tzinfo is None:
            continue
        tier = str(card.get("Line Type","")).lower()
        if (start <= now or start.astimezone(ZoneInfo("America/Los_Angeles")).date() != day
            or frozen >= min(now,start) or str(card.get("Platform","")).lower() != "prizepicks"
            or side not in ("MORE","LESS") or tier not in ("standard","regular","goblin")
            or (tier == "goblin" and side != "MORE") or allowed in (0,"0",False,"false")
            or tie in (1,"1",True,"true")):
            continue
        sides = card.get("Available Sides")
        if isinstance(sides,list) and side not in sides:
            continue
        if tier == "goblin" and not isinstance(sides,list):
            continue
        sig = tuple(str(card.get(k)) for k in ("Fixture ID","Player","Stat","Period","Line","Line Type"))
        if sig not in picks or frozen < picks[sig][0]:
            picks[sig] = (frozen, dict(forecast_id=key,player=card.get("Player"),stat=card.get("Stat"),
                line=card.get("Line"),tier=tier,direction=side,projection=projection,
                saved_probability=probability,start=start.isoformat()))
    print("DAILY_PICKS",day,"count",len(picks))
    for _, pick in sorted(picks.values(),key=lambda x:(x[1]["start"],str(x[1]["player"]))):
        print(json.dumps(pick,ensure_ascii=True))
    print("Saved forecasts only; current platform availability is not independently verified.")

if __name__ == "__main__":
    main()
