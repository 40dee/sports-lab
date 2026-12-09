"""Read-only Dec 2 replay. No inference writes or external sports requests."""
import json, math, unittest
from collections import Counter
from datetime import datetime
from pathlib import Path
from scripts.audit_shadow_coverage import COHORT, DAY, query, get, Store
from scripts.backtest_mc_v2 import norm, base_name, full_name, teams, anchors
from scripts.shadow_mc_v2 import dependency_status
from scripts.game_monte_carlo import stamp
from sportsbook_capture import capture_quotes
from odds_fallback import MARKETS
from line_edges import saved_quotes

def reason(m,o,t):
    if not MARKETS.get((m.get("key") or "").removesuffix("_alternate")):return "unsupported market"
    try:
        observed=datetime.fromisoformat(str(m.get("last_update")).replace("Z","+00:00"))
        age=(t-observed).total_seconds()
    except (ValueError,TypeError):return "invalid timestamp"
    if age< -5:return "future timestamp"
    if age>1800:return "stale timestamp"
    for k,label in (("point","invalid line"),("price","invalid price")):
        try:
            v=float(o[k])
            if isinstance(o[k],bool) or not math.isfinite(v) or (v<=0 if k=="point" else abs(v)<100):return label
        except (KeyError,ValueError,TypeError):return label
    if o.get("name") not in ("Over","Under"):return "invalid direction"
    if not isinstance(o.get("description"),str):return "invalid player description"
    return "normalized"

class Regression(unittest.TestCase):
    def test_names(self):
        self.assertEqual(norm("Jokić"),"jokic")
        self.assertEqual(norm("Diabaté"),"diabate")
        self.assertNotEqual(base_name("Michael Porter Jr."),base_name("Mikel Brown Jr."))
    def test_pass(self):
        self.assertEqual(dependency_status("PASS",None,"x",None,None),"ineligible_pass")
        self.assertEqual(dependency_status("MORE",None,"x",None,None),"missing_mc_v1")
    def test_clock_skew(self):
        t=stamp("2026-12-02T23:00:00Z")
        o={"point":10.5,"price":-110,"name":"Over","description":"Test Player"}
        e={"id":"test","home_team":"A","away_team":"B","commence_time":"2026-12-03T01:00:00Z","bookmakers":[{"key":"pinnacle","markets":[{"key":"player_points","last_update":"2026-12-02T23:00:02Z","outcomes":[o]}]}]}
        self.assertEqual(len(capture_quotes(e,t.isoformat(),t,MARKETS)),1)
        e["bookmakers"][0]["markets"][0]["last_update"]="2026-12-03T00:00:00Z"
        self.assertEqual(capture_quotes(e,t.isoformat(),t,MARKETS),[])
        e["bookmakers"][0]["markets"][0]["last_update"]="2026-12-02T22:29:59Z"
        self.assertEqual(capture_quotes(e,t.isoformat(),t,MARKETS),[])
    def test_stale(self):
        t=stamp("2026-12-02T23:00:00Z")
        self.assertEqual(reason({"key":"player_points","last_update":"2026-12-02T22:00:00Z"},{},t),"stale timestamp")

def main():
    counts=Counter(); raw=0; events=Counter(); future_offsets=[]; recovered=0
    for (payload,) in query("SELECT payload FROM sports_records WHERE namespace=? AND key LIKE ?",("source","the_odds_api_game_v2:%")):
        record=json.loads(payload);t=stamp(record.get("fetched_at"));e=record.get("event") or {}
        if not t or str(t.astimezone(__import__("zoneinfo").ZoneInfo("America/Los_Angeles")).date())!=DAY:continue
        for b in e.get("bookmakers",[]):
            if b.get("key")!="pinnacle":continue
            for m in b.get("markets",[]):
                for o in m.get("outcomes",[]):
                    if not o.get("description"):continue
                    raw+=1
                    try: label=reason(m,o,t)
                    except Exception:label="unknown parsing error"
                    try:
                        offset=(stamp(m.get("last_update"))-t).total_seconds()
                        if offset>0:
                            future_offsets.append(offset)
                            if label=="normalized":recovered+=1
                    except (TypeError,ValueError):pass
                    counts[label]+=1
                    events[(str(e.get("id")),label)]+=1
    quotes,_=saved_quotes(Store(),DAY)
    pin=[q for q in quotes if q["Platform"]=="pinnacle"]
    assert raw==776, ("cached cohort changed",raw)
    assert len(pin)==counts["normalized"], ("reconciliation mismatch",len(pin),dict(counts))
    identities={}
    for (payload,) in query("""SELECT payload FROM sports_records WHERE namespace='forecast' AND substr(json_extract(payload,'$.card."Start (UTC)"'),1,10) IN (?,?)""",(DAY,"2026-12-03")):
        c=json.loads(payload).get("card") or {}
        if all(k in c for k in ("Game","Start (UTC)","Player")):
            identities.setdefault((teams(c["Game"]),c["Start (UTC)"]),{}).setdefault(base_name(c["Player"]),set()).add(full_name(c["Player"]))
    results=Counter(); passed=[]
    for x in COHORT:
        f=get("forecast",x["forecast_id"])
        if not f:results["missing forecast"]+=1;continue
        c=f["card"];r=f["result"];cutoff=stamp(f["created_at"]);start=stamp(c["Start (UTC)"])
        m=get("monte_carlo_results","player-game-mc-v1:"+x["forecast_id"])
        status=dependency_status(r["direction"],m,x["forecast_id"],cutoff,start)
        if status:results[status]+=1;continue
        try:
            anchors(c,pin,cutoff,forecast_names=identities.get((teams(c["Game"]),c["Start (UTC)"]),{}))
            passed.append(x);results["anchors passed; history unverified"]+=1
        except ValueError as exc:results[str(exc)]+=1
    p=Path("research_outputs");p.mkdir(exist_ok=True)
    report=dict(recovered_with_five_seconds=recovered, future_offset_seconds=dict(min=min(future_offsets),max=max(future_offsets),mean=sum(future_offsets)/len(future_offsets),median=__import__("statistics").median(future_offsets)) if future_offsets else {},raw=raw,normalized=len(pin),ratio=len(pin)/raw,rejections=dict(counts),by_event=[dict(event=k[0],reason=k[1],count=v) for k,v in sorted(events.items())],replay=dict(results),anchor_pass_forecasts=passed,potential_anchor_coverage=(48+len(passed))/323,verified_prospective_coverage=48/323,limitations="Retained cache; no historical refetch or new shadow forecasts. Anchor coverage is not full eligibility.")
    (p/"rejection_reasons.json").write_text(json.dumps(report,indent=2))
    print(json.dumps(report))
if __name__=="__main__":
    suite=unittest.defaultTestLoader.loadTestsFromTestCase(Regression)
    if not unittest.TextTestRunner().run(suite).wasSuccessful():raise SystemExit(1)
    main()
