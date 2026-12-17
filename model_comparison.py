"""Read-only prospective comparison of frozen forecasts against final grades."""
import math
from html import escape
import pandas as pd

MODELS=("Analytical","Monte Carlo V1","Ghost V2","Monte Carlo V2-A","Monte Carlo V2-B")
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
    reason=""
    if grade and grade.get("status")=="DNP" and grade.get("outcome")=="DNP":
        outcome="Excluded"; reason="DNP"
    elif grade and grade.get("status")=="EXCLUDED":
        outcome="Excluded"; reason="Insufficient evidence" if grade.get("outcome")=="EXCLUDED_INSUFFICIENT_EVIDENCE" else "Other"
    elif grade and grade.get("status")=="FINAL":
        if grade.get("outcome") in ("TIE","DNP"):
            outcome="Excluded"; reason="Tie" if grade.get("outcome")=="TIE" else "DNP"
        elif grade.get("outcome") in ("WIN","LOSS"):
            actual=float(grade["actual"])
            graded=stamp(grade.get("graded_at"))
            if not math.isfinite(actual) or pd.isna(graded) or graded<start or abs(actual-line)<1e-9:
                raise ValueError("Invalid settlement")
            if ((actual>line)==(row["Pick"]=="MORE"))!=(grade["outcome"]=="WIN"):
                raise ValueError("Grade mismatch")
            outcome="Win" if (actual>line)==(side=="MORE") else "Loss"
        else:
            outcome="Excluded"; reason="Other"
    return dict(ID=row["ID"],Model=model,Stat=row["Stat"],Date=start.tz_convert("America/Los_Angeles").date().isoformat(),Direction=side,Probability=p,Raw=raw,Outcome=outcome,Exclusion=reason)

def collect(rows, grades, mc, ghost, v2=None):
    v2=v2 or {}
    from result_scopes import standard_playable_rows
    records=[]; invalid=0; historical=0
    for row in standard_playable_rows(rows):
        start=stamp(row.get("Start (UTC)"))
        if pd.notna(start) and start<START:
            historical+=1;continue
        fid=row["ID"]
        grade=grades.get(fid)
        analytical = row.get("Analytical forecast") or {
            "direction": row["Pick"], "probability": row["Estimated hit probability"],
            "raw": row["Raw hit probability"],
        }
        live_mc = row.get("Forecast model") == "player-game-mc-v1"
        try:
            records.append(entry(row, MODELS[0], analytical["direction"], analytical["probability"],
                                 analytical["raw"], row["Created (UTC)"], grade))
        except (KeyError, ValueError, TypeError, OverflowError):
            invalid += 1
            if not live_mc:
                continue
        if live_mc:
            try:
                records.append(entry(row, MODELS[1], row["Pick"], row["Estimated hit probability"],
                                     row["Raw hit probability"], row["Created (UTC)"], grade))
            except (KeyError, ValueError, TypeError, OverflowError):
                invalid += 1
        for model,source,version in ((MODELS[1],mc,"player-game-mc-v1"),(MODELS[2],ghost,"hybrid-proxy-v2")):
            if live_mc and model == MODELS[1]:
                continue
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
                    if v["stat"]!="AST" or v["analytical_direction"]!=analytical["direction"]:
                        raise ValueError("Invalid shadow identity")
                    if isinstance(row.get("Available sides"),(list,tuple)) and v["hybrid_direction"] not in row["Available sides"]:
                        raise ValueError("Unavailable side")
                    records.append(entry(row,model,v["hybrid_direction"],v["hybrid_probability"],v["hybrid_raw_probability"],v["frozen_at"],grade))
            except (KeyError,ValueError,TypeError,OverflowError):
                invalid+=1
        for model,engine in zip(MODELS[3:],("V2-A","V2-B")):
            v=v2.get(engine+":"+fid)
            if not v:continue
            try:
                if (v["engine_id"]!=engine or v["model_version"]!="mc-v2-shadow-v1" or v["forecast_id"]!=fid
                    or stamp(v["start"])!=start or float(v["line"])!=float(row["Line"])
                    or v["direction"]!=row["Pick"] or v["stat_type"]!=row["Stat"]
                    or "fantasy" not in str(row["Stat"]).lower()
                    or stamp(v["forecast_created"])!=stamp(row["Created (UTC)"])
                    or not stamp(v["forecast_created"])<=stamp(v["calculated_at"])<start):
                    raise ValueError("Invalid V2 shadow identity")
                p=probability(v["probability"])
                records.append(entry(row,model,v["direction"],p,p,v["calculated_at"],grade))
            except (KeyError,ValueError,TypeError,OverflowError):
                invalid+=1
    return pd.DataFrame(records,columns=["ID","Model","Stat","Date","Direction","Probability","Raw","Outcome","Exclusion"]),invalid,historical

def summarize(frame):
    settled=frame[frame.Outcome.isin(["Win","Loss"])]
    n=len(settled); wins=int(settled.Outcome.eq("Win").sum())
    result={"Settled":n,"Wins":wins,"Losses":n-wins,"Pending":int(frame.Outcome.eq("Pending").sum()),"Excluded":int(frame.Outcome.eq("Excluded").sum()),"Accuracy":wins/n if n else None,"Brier":None,"Raw Brier":None}
    for reason in ("Tie","DNP","Insufficient evidence","Other"):
        result[reason]=int((frame.Outcome.eq("Excluded") & frame.get("Exclusion",pd.Series("",index=frame.index)).eq(reason)).sum())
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

def comparison_cohorts(wf, dates):
    from result_scopes import standard_playable_rows

    for day in dates:
        rows = standard_playable_rows(wf.research_rows(day=day))
        ids = [row['ID'] for row in rows]
        grades = wf.store.items_by_keys('grade', ids)
        mc = wf.store.items_by_keys('monte_carlo_results', ['player-game-mc-v1:' + key for key in ids])
        frame, _, _ = collect(rows, grades, mc, {})
        yield frame[frame.Model.isin(MODELS[:2])]


def merge_summaries(parts):
    from dashboard_pages import weighted_average

    counts = ('Settled', 'Wins', 'Losses', 'Pending', 'Excluded', 'Tie', 'DNP',
              'Insufficient evidence', 'Other')
    metrics = {field: sum(part.get(field, 0) for part in parts) for field in counts}
    settled = metrics['Settled']
    metrics['Accuracy'] = metrics['Wins'] / settled if settled else None
    for score in ('Brier', 'Raw Brier'):
        metrics[score] = weighted_average(parts, score, 'Settled')
    for side in ('MORE', 'LESS'):
        for suffix in ('picks', 'wins', 'losses'):
            field = f'{side} {suffix}'
            metrics[field] = sum(part.get(field, 0) for part in parts)
        n = metrics[f'{side} picks']
        metrics[f'{side} share'] = n / settled if settled else None
        metrics[f'{side} hit rate'] = metrics[f'{side} wins'] / n if n else None
    return metrics


def render(wf, st):
    st.markdown("### Model Comparison")
    st.caption("Prospective results from December 1, 2026 · Standard playable PrizePicks lines · no historical proxy backtest mixed in.")
    from collections import defaultdict
    from dashboard_pages import PAGE_SIZE, cached_rollup, page_number

    models = MODELS[:2]
    dates = [day for day in wf.store.forecast_dates() if day >= '2026-12-01']
    date = st.selectbox("Pacific game date", ["All dates"] + dates, key="compare_date")
    selected = dates if date == "All dates" else [date]
    def rollup():
        totals, stat_parts = defaultdict(list), defaultdict(list)
        count = 0
        for frame in comparison_cohorts(wf, selected):
            count += len(frame)
            for model, group in frame.groupby('Model'):
                totals[model].append(summarize(group))
            for (stat, model), group in frame.groupby(['Stat', 'Model']):
                stat_parts[(stat, model)].append(summarize(group))
        return totals, stat_parts, count

    try:
        with st.spinner("Loading saved model comparisons…"):
            totals, stat_parts, count = cached_rollup(st, 'compare', tuple(selected), rollup)
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Saved comparison load failed")
        st.warning("Comparison unavailable. Existing predictions and grades are unchanged.")
        return
    st.caption("All eligible predictions · sample sizes and stat coverage differ between models.")
    def fmt(v,kind):
        return "—" if v is None else (f"{v:.2%}" if kind=="pct" else f"{v:.6f}" if kind=="brier" else str(v))
    def cards(items):
        html='<div class="sl-results-kpis">'
        for label,value,detail in items:
            html+='<div class="sl-results-kpi"><span>'+escape(str(label))+'</span><strong>'+escape(str(value))+'</strong><span>'+escape(str(detail))+'</span></div>'
        st.markdown(html+'</div>',unsafe_allow_html=True)
    for model in models:
        metrics=merge_summaries(totals[model])
        def metric(key,kind="count"):
            return escape(fmt(metrics[key],kind))
        win_pct=100*metrics["Wins"]/metrics["Settled"] if metrics["Settled"] else 0
        loss_pct=100-win_pct if metrics["Settled"] else 0
        html='<div class="sl-results-kpi" style="display:block;margin:0 0 12px;padding:14px;">'
        html+=f'<strong style="font-size:1.15rem">{escape(model)}</strong>'
        html+='<div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin:12px 0">'
        for label,value in (("Accuracy",metric("Accuracy","pct")),("Brier score",metric("Brier","brier")),("Settled",metric("Settled"))):
            html+=f'<div style="min-width:0"><span>{label}</span><strong style="font-size:clamp(0.95rem,3vw,1.25rem);overflow-wrap:anywhere">{value}</strong></div>'
        html+='</div>'
        html+=f'<div role="img" aria-label="{metrics["Wins"]} wins, {metrics["Losses"]} losses" style="display:flex;height:9px;border-radius:8px;overflow:hidden;background:#334155"><div style="width:{win_pct:.6f}%;background:#22c55e"></div><div style="width:{loss_pct:.6f}%;background:#ef4444"></div></div>'
        html+=f'<div style="display:flex;justify-content:space-between;margin:6px 0 12px"><span style="color:#22c55e">{metric("Wins")} Wins</span><span style="color:#ef4444">{metric("Losses")} Losses</span></div>'
        html+='<div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;border-top:1px solid #334155;padding-top:10px">'
        for side in ("MORE","LESS"):
            html+=f'<div><span>{side} · {metric(side+" wins")}W–{metric(side+" losses")}L</span><strong style="font-size:1.1rem">{metric(side+" hit rate","pct")}</strong><span>{metric(side+" share","pct")} of settled picks</span></div>'
        html+='</div>'
        html+=f'<div style="border-top:1px solid #334155;margin-top:10px;padding-top:10px"><span>Pending: {metric("Pending")} · Excluded: {metric("Excluded")}</span><span>Ties: {metric("Tie")} · DNP: {metric("DNP")} · Insufficient evidence: {metric("Insufficient evidence")}</span><span>Raw Brier: {metric("Raw Brier","brier")} · Other exclusions: {metric("Other")}</span></div></div>'
        st.markdown(html,unsafe_allow_html=True)
    st.caption("Lower Brier is better. Analytical uses calibrated probabilities. "
               "Monte Carlo V1 uses raw simulated probabilities.")
    st.markdown("#### Performance by stat")
    if not count:st.info("Waiting for eligible saved predictions in this cohort.")
    for stat in sorted({stat for stat, _ in stat_parts}):
        html='<div class="sl-results-kpi" style="display:block;margin:0 0 12px;padding:14px;">'
        html+=f'<strong style="font-size:1.15rem">{escape(str(stat))}</strong>'
        for model in models:
            parts=stat_parts[(stat, model)]
            if not parts:
                continue
            m=merge_summaries(parts)
            win_pct=100*m["Wins"]/m["Settled"] if m["Settled"] else 0
            loss_pct=100-win_pct if m["Settled"] else 0
            html+='<div style="border-top:1px solid #334155;margin-top:10px;padding-top:10px">'
            html+=f'<div style="display:flex;justify-content:space-between;gap:8px;align-items:center"><span>{escape(model)}</span><strong style="font-size:1.1rem">{fmt(m["Accuracy"],"pct")}</strong></div>'
            html+=f'<div role="img" aria-label="{m["Wins"]} wins, {m["Losses"]} losses" style="display:flex;height:6px;border-radius:8px;overflow:hidden;background:#334155;margin:6px 0"><div style="width:{win_pct:.6f}%;background:#22c55e"></div><div style="width:{loss_pct:.6f}%;background:#ef4444"></div></div>'
            html+=f'<div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap"><span><span style="color:#22c55e;display:inline">{m["Wins"]}W</span>–<span style="color:#ef4444;display:inline">{m["Losses"]}L</span></span><span>Brier {fmt(m["Brier"],"brier")} · {m["Pending"]} pending</span></div></div>'
        st.markdown(html+'</div>',unsafe_allow_html=True)
    st.caption("Pushes and DNPs are excluded from wins and losses.")
    with st.expander("Prediction audit"):
        if st.checkbox("Load prediction audit", key="compare_load_audit"):
            page = page_number(st, count, f'compare_audit:{date}', 'Prediction page')
            start, rows = (page - 1) * PAGE_SIZE, []
            for frame in comparison_cohorts(wf, selected):
                if start >= len(frame):
                    start -= len(frame)
                    continue
                rows.extend(frame.iloc[start:start + PAGE_SIZE - len(rows)].to_dict('records'))
                start = 0
                if len(rows) == PAGE_SIZE:
                    break
            if rows:
                frame = pd.DataFrame(rows)
                st.dataframe(frame, hide_index=True, width='stretch')
                st.download_button("Download this page (CSV)", frame.to_csv(index=False),
                                   "model_comparison_page.csv", "text/csv", key="compare_audit_csv")
            st.caption(f"{count} prediction records in selected cohort · 50 per page")
