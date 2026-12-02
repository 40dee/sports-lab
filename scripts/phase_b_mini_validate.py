"""Read-only Phase B-mini; no simulation or recovery."""
import json
import zipfile
import os
from pathlib import Path
import numpy as np
import pandas as pd
from scripts.history_refetch_probe import history_functions

STATS = ["PTS","REB","AST","STL","BLK","TOV"]
def main():
    out=Path("research_outputs")
    out.mkdir(exist_ok=True)
    with zipfile.ZipFile(os.environ["PHASE_A_ZIP"]) as z:
        data=json.loads(z.read("history_refetch_probe_46978799064.json"))
    records=data["per_forecast"]
    assert len(records)==94 and len({r["forecast_id"] for r in records})==94
    assert sum(r["status"]=="ok" for r in records)==86
    assert sum(r["status"]=="season_mismatch" for r in records)==8
    env=history_functions()
    original=env["saved_fetch"]
    def guarded(url,params,*args,**kwargs):
        if not url.startswith("https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/") or not url.endswith("/gamelog"):
            raise RuntimeError("Unexpected provider")
        return original(url,params,*args,**kwargs)
    env["saved_fetch"]=guarded
    rows=[]; excluded=[]
    for r in records:
        key={k:r[k] for k in ("forecast_id","player_name")}
        if r["status"]!="ok":
            excluded.append(dict(key,exclusion_reason=r["status"]))
            continue
        reasons=[]; pct=0.0; missing=list(STATS); name_match=False; n=0
        try:
            h=env["fetch_player_history"](r["player_id"],r["player_name"],season=r["forecast_season"])
            h=h.drop_duplicates(["PLAYER_ID","GAME_ID"])
            h=h[pd.to_datetime(h.GAME_DATE,utc=True,errors="coerce")<pd.Timestamp(r["forecast_creation_timestamp"])]
            h=h[h.PLAYER_ID.astype(str)==str(r["player_id"])]
            missing=[s for s in STATS if s not in h.columns]
            numeric=h.reindex(columns=STATS).apply(pd.to_numeric,errors="coerce")
            full=np.isfinite(numeric).all(axis=1)
            core=np.isfinite(numeric[["PTS","REB","AST"]]).all(axis=1)
            n=int(core.sum())
            pct=float(full.mean()*100) if len(h) else 0.0
            name_match=bool(len(h) and h.PLAYER_NAME.map(lambda x:isinstance(x,str) and x.strip().casefold()==r["player_name"].strip().casefold()).all())
            if h.attrs.get("history_warnings"):reasons.append("season_mismatch_on_refetch")
            if n!=r["n_pre_cutoff"]:reasons.append("phase_a_count_changed")
            if int(full.sum())<30:reasons.append("fewer_than_30_full_stat_games")
        except Exception as e:
            reasons.append("fetch_or_validation_error:"+type(e).__name__)
        stats_pass=pct>=80 and not missing
        if not stats_pass:reasons.append("stats_validation_fail")
        if not name_match:reasons.append("identity_fail")
        if n<30 or r["n_pre_cutoff"]<30:reasons.append("fewer_than_30_games")
        rows.append(dict(key,player_id=r["player_id"],n_pre_cutoff=n,pct_games_with_full_stats=pct,missing_columns=";".join(missing),name_match=name_match,stats_pass=stats_pass,eligible=not reasons))
        if reasons:excluded.append(dict(key,exclusion_reason=";".join(reasons)))
    frame=pd.DataFrame(rows)
    summary=dict(forecasts_processed=len(frame),stats_validation_pass=int(frame.stats_pass.sum()),stats_validation_fail=int((~frame.stats_pass).sum()),identity_pass=int(frame.name_match.sum()),identity_fail=int((~frame.name_match).sum()),final_eligible_n=int(frame.eligible.sum()),identity_limitation="PLAYER_NAME is supplied to the parser; consistency only, not independent provider identity",phase_a_artifact_id=15658470849)
    (out/"phase_b_mini_summary.json").write_text(json.dumps(summary,indent=2))
    frame.drop(columns="stats_pass").to_csv(out/"phase_b_mini_forecasts.csv",index=False)
    pd.DataFrame(excluded).to_csv(out/"phase_b_mini_excluded.csv",index=False)
    print("PHASE_B_MINI",json.dumps(summary),flush=True)

if __name__=="__main__":
    main()
