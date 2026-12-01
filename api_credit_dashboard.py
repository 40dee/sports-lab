"""Read-only API status; no odds or projection downloads."""
import hashlib
import pandas as pd
import requests

FREE_SPORTS_URL = "https://api.the-odds-api.com/v4/sports"

def odds_remaining(key, get=requests.get):
    if not key:
        raise ValueError("Missing key")
    response=get(FREE_SPORTS_URL,params={"apiKey":key},timeout=8)
    response.raise_for_status()
    remaining=int(response.headers["x-requests-remaining"])
    if remaining<0:
        raise ValueError("Invalid quota")
    return remaining

def prizepicks_remaining(store, day, cap):
    ledger=store.get("automation",day) or {}
    reserved=store.get("request_budget",day+":prizepicks")
    used=max(int(ledger.get("feed_requests",0)),int(reserved or 0))
    if used<0 or cap<0:
        raise ValueError("Invalid budget")
    return max(0,cap-used)

def last_successful_pull(store, timezone):
    rows=store.items("board_run")
    stamps=[]
    for _,record in rows:
        if record.get("import_complete") is True and record.get("stage") in ("preparing","finished"):
            stamp=pd.to_datetime(record.get("import_finished_at"),utc=True,errors="coerce")
            if pd.notna(stamp):
                stamps.append(stamp)
    if not stamps:
        raise ValueError("No successful pull")
    return max(stamps).tz_convert(timezone).strftime("%b %d, %I:%M %p %Z")

def render_api_credit_dashboard(st,store,key,pp_configured,day,cap,timezone):
    # Expander bodies execute even when closed. Cache the free request to avoid
    # repeated network calls during normal Streamlit reruns.
    @st.cache_data(ttl=300,show_spinner=False)
    def free_balance(fingerprint,_key):
        try:
            return odds_remaining(_key),pd.Timestamp.now(tz="UTC").isoformat()
        except Exception:
            return None,None
    if st.button("Refresh API status (free)",key="api_credit_refresh"):
        free_balance.clear()
    odds=pp=pull="Unavailable"
    checked=None
    try:
        key=str(key or "").strip()
        if key:
            value,checked=free_balance(hashlib.sha256(key.encode()).hexdigest(),key)
            if value is not None:
                odds=value
    except Exception:
        pass
    try:
        if pp_configured and getattr(store,"remote",False):
            pp=prizepicks_remaining(store,day,cap)
    except Exception:
        pass
    try:
        pull=last_successful_pull(store,timezone)
    except Exception:
        pass
    cols=st.columns(3)
    cols[0].metric("The Odds API Remaining Credits",odds)
    if checked:
        cols[0].caption("Provider verified: "+pd.Timestamp(checked).tz_convert(timezone).strftime("%I:%M %p %Z"))
    cols[1].metric("PrizePicks API Requests Left Today",pp)
    cols[1].caption("Local daily budget, not provider credit balance.")
    cols[2].metric("Last Successful Pull",pull)
    cols[2].caption("Latest completed import recorded in board_run.")
    st.caption("Free status checks only. No paid odds or projection requests.")
