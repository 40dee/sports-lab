"""Read-only prospective comparison of frozen forecasts against final grades."""
import math
import pandas as pd

MODELS=("Analytical","Monte Carlo V1","Ghost V2")
START=pd.Timestamp("2026-12-01T08:00:00Z")
def stamp(value):
    return pd.to_datetime(value,utc=True,errors="coerce")

def probability(value):
    p=float(value)
    if not math.isfinite(p) or not 0<=p<=1:
        raise ValueError("Invalid probability")
    return p

def entry(row, model, side, p, raw, frozen_at, grade):
    start=stamp(row["Start (UTC)"])
    created=stamp(frozen_at)
    if pd.isna(start) or pd.isna(created) or start<START or created>=start:
        raise ValueError("Invalid pregame timing")
    if side not in ("MORE","LESS"):
        raise ValueError("Invalid direction")
    p=probability(p)
    raw=probability(raw)
    line=float(row["Line"])
    if not math.isfinite(line):
        raise ValueError("Invalid line")
    outcome="Pending"
    if grade and grade.get("status")=="FINAL":
        if grade.get("outcome") in ("TIE","DNP"):
            outcome="Excluded"
        elif grade.get("outcome") in ("WIN","LOSS"):
            actual=float(grade["actual"])
            graded=stamp(grade.get("graded_at"))
            if not math.isfinite(actual) or pd.isna(graded) or graded<start or abs(actual-line)<1e-9:
                raise ValueError("Invalid settlement")
            if ((actual>line)==(row["Pick"]=="MORE"))!=(grade["outcome"]=="WIN"):
                raise ValueError("Grade mismatch")
            outcome="Win" if (actual>line)==(side=="MORE") else "Loss"
        else:
            outcome="Excluded"
    return dict(ID=row["ID"],Model=model,Stat=row["Stat"],Date=start.tz_convert("America/Los_Angeles").date().isoformat(),Direction=side,Probability=p,Raw=raw,Outcome=outcome)

def collect(rows, grades, mc, ghost):
    from result_scopes import standard_playable_rows
    records=[]; invalid=0
    for row in standard_playable_rows(rows):
        fid=row["ID"]
        grade=grades.get(fid)
        try:
            a=entry(row,MODELS[0],row["Pick"],row["Estimated hit probability"],row["Raw hit probability"],row["Created (UTC)"],grade)
        except (KeyError,ValueError,TypeError,OverflowError):
            invalid+=1;continue
        records.append(a)
        for model,source,version in ((MODELS[1],mc,"player-game-mc-v1"),(MODELS[2],ghost,"hybrid-proxy-v2")):
            v=source.get(version+":"+fid)
            if not v:continue
            try:
                if v["version"]!=version or v["forecast_id"]!=fid or stamp(v["start"])!=stamp(row["Start (UTC)"]) or float(v["line"])!=float(row["Line"]):
                    raise ValueError("Identity mismatch")
                if model==MODELS[1]:
                    more=probability(v["conditional_more"])
                    less=probability(v["conditional_less"])
                    if abs(more+less-1)>1e-8:raise ValueError("Invalid tails")
                    side="MORE" if more>=less else "LESS"
                    if isinstance(row.get("Available sides"),(list,tuple)) and side not in row["Available sides"]:
                        raise ValueError("Unavailable side")
                    raw=max(more,less)
                    # V1 has no independently validated calibration; report raw.
                    records.append(entry(row,model,side,raw,raw,v["generated_at"],grade))
                else:
                    if v["stat"]!="AST" or v["analytical_direction"]!=row["Pick"]:
                        raise ValueError("Invalid shadow identity")
                    if isinstance(row.get("Available sides"),(list,tuple)) and v["hybrid_direction"] not in row["Available sides"]:
                        raise ValueError("Unavailable side")
                    records.append(entry(row,model,v["hybrid_direction"],v["hybrid_probability"],v["hybrid_raw_probability"],v["frozen_at"],grade))
            except (KeyError,ValueError,TypeError,OverflowError):
                invalid+=1
    return pd.DataFrame(records,columns=["ID","Model","Stat","Date","Direction","Probability","Raw","Outcome"]),invalid

def summarize(frame):
    settled=frame[frame.Outcome.isin(["Win","Loss"])]
    n=len(settled); wins=int(settled.Outcome.eq("Win").sum())
    result={"Settled":n,"Wins":wins,"Losses":n-wins,"Pending":int(frame.Outcome.eq("Pending").sum()),"Excluded":int(frame.Outcome.eq("Excluded").sum()),"Accuracy":wins/n if n else None,"Brier":None,"Raw Brier":None}
    if n:
        y=settled.Outcome.eq("Win").astype(float)
        result["Brier"]=float(((settled.Probability-y)**2).mean())
        result["Raw Brier"]=float(((settled.Raw-y)**2).mean())
    for side in ("MORE","LESS"):
        sub=settled[settled.Direction.eq(side)]
        result[side+" picks"]=len(sub)
        result[side+" share"]=len(sub)/n if n else None
        result[side+" wins"]=int(sub.Outcome.eq("Win").sum())
        result[side+" losses"]=len(sub)-result[side+" wins"]
        result[side+" hit rate"]=result[side+" wins"]/len(sub) if len(sub) else None
    return result

def matched(frame, models):
    settled=frame[frame.Outcome.isin(["Win","Loss"])]
    ids=set.intersection(*(set(settled.loc[settled.Model.eq(m),"ID"]) for m in models))
    return settled[settled.ID.isin(ids)&settled.Model.isin(models)]

def render(wf,st):
    st.markdown("### Model Comparison")
    st.caption("Prospective results from December 1, 2026 · Standard playable PrizePicks lines · no historical proxy backtest mixed in.")
    if st.button("Refresh comparison",key="compare_refresh"):
        cache=getattr(wf.store,"_read_cache",None)
        if isinstance(cache,dict):cache.clear()
    try:
        frame,invalid=collect(wf.research_rows(),dict(wf.store.items("grade")),dict(wf.store.items("monte_carlo_results")),dict(wf.store.items("shadow_hybrid")))
    except Exception:
        st.warning("Comparison unavailable. Existing predictions and grades are unchanged.")
        return
    a,b=st.columns(2)
    date=a.selectbox("Pacific game date",["All dates"]+sorted(frame.Date.unique(),reverse=True),key="compare_date")
    stat=b.selectbox("Stat",["All stats"]+sorted(frame.Stat.unique()),key="compare_stat")
    if date!="All dates":frame=frame[frame.Date.eq(date)]
    if stat!="All stats":frame=frame[frame.Stat.eq(stat)]
    scope=st.radio("Comparison cohort",["All eligible predictions","All three matched","Analytical vs V1 matched","Analytical vs Ghost matched"],horizontal=True,key="compare_scope")
    models=MODELS
    if scope!="All eligible predictions":
        models=MODELS if scope=="All three matched" else (MODELS[0],MODELS[1] if scope=="Analytical vs V1 matched" else MODELS[2])
        frame=matched(frame,models)
    else:
        st.caption("Different sample sizes and stat coverage; use matched cohorts for head-to-head conclusions.")
    def fmt(v,kind):
        return "—" if v is None else (f"{v:.2%}" if kind=="pct" else f"{v:.6f}" if kind=="brier" else str(v))
    columns=st.columns(len(models))
    summaries=[]
    for col,model in zip(columns,models):
        metrics=summarize(frame[frame.Model.eq(model)])
        summaries.append(dict(Model=model,**metrics))
        with col:
            st.markdown("**"+model+"**")
            st.metric("Accuracy",fmt(metrics["Accuracy"],"pct"),border=True)
            st.metric("Brier score",fmt(metrics["Brier"],"brier"),border=True)
            st.caption(f'{metrics["Wins"]} W / {metrics["Losses"]} L · {metrics["Settled"]} settled · {metrics["Pending"]} pending')
    st.caption("Lower Brier is better. Analytical and Ghost use calibrated probabilities; V1 uses raw simulated probabilities. Raw Brier is shown separately for all.")
    summary=pd.DataFrame(summaries).set_index("Model")
    def table(data):
        formatted=data.copy()
        for c in formatted.columns:
            if c in ("Accuracy","MORE hit rate","LESS hit rate","MORE share","LESS share"):
                formatted[c]=formatted[c].map(lambda v:"—" if pd.isna(v) else f"{v:.2%}")
            elif c in ("Brier","Raw Brier"):
                formatted[c]=formatted[c].map(lambda v:"—" if pd.isna(v) else f"{v:.6f}")
        st.dataframe(formatted,width="stretch")
    st.markdown("#### Wins, losses and direction breakdown")
    table(summary)
    if summary.Settled.sum():
        st.bar_chart(summary[["Wins","Losses"]],stack=True)
    st.markdown("#### Performance by stat")
    detail=[dict(Model=m,Stat=s,**summarize(g)) for (m,s),g in frame.groupby(["Model","Stat"])]
    if detail:table(pd.DataFrame(detail).set_index(["Stat","Model"]))
    else:st.info("No eligible predictions in this cohort yet.")
    st.caption(f"Invalid or mismatched records excluded before filters: {invalid}. Pushes and DNPs are not wins or losses. Existing final grades are reused; no provider requests or model changes.")
    with st.expander("Prediction audit"):
        st.dataframe(frame,width="stretch",hide_index=True)
