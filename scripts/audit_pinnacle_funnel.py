"""Read-only historical Pinnacle discovery funnel; no provider requests."""
from audit_ev_thresholds import *
from market_compare import _book_player, normalize_player_name, fuzzy_name_match, power_devig
from line_edges import stamp
from statistics import median

def provider(row):
    if str(row.get("Fixture ID","")).startswith("theodds:") or str(row.get("Market ID","")).startswith("theodds:"):
        return "The Odds API"
    if str(row.get("Fixture ID","")).isdigit() and str(row.get("Market ID","")).isdigit():
        return "OddsPapi (native ID inference)"
    return "Unknown"

def trace(card, rows, e):
    name=card.get("Player")
    start=stamp(card.get("Start (UTC)"))
    game=matchup_key(card.get("Game"),e["engine_team_key"])
    cols=lambda r:tuple(sorted(e["market_columns"](r) or []))
    weights=lambda r:tuple(sorted((e["fantasy_weights"](r) or {}).items()))
    def period(r):
        v=normalize_player_name(r.get("Period") or "fullgame")
        return "fullgame" if v in ("result","fullgame","game","full","match") else v
    pin=[r for r in rows if str(r.get("Platform","")).lower()=="pinnacle"]
    passed=[]
    def fail(reason, evidence):
        return reason,passed,evidence[:5]
    named=[r for r in pin if fuzzy_name_match(name,r.get("Player"))]
    if not named:
        return fail("no matching player in retained Pinnacle quotes", [r for r in pin if matchup_key(r.get("Game"),e["engine_team_key"])==game])
    passed.append("player coverage")
    same=[r for r in named if game and matchup_key(r.get("Game"),e["engine_team_key"])==game]
    if not same:return fail("team or matchup mismatch",named)
    passed.append("team matchup")
    timed=[r for r in same if start and stamp(r.get("Start (UTC)")) and abs((stamp(r["Start (UTC)"])-start).total_seconds())<=900]
    if not timed:return fail("fixture start mismatch",same)
    passed.append("fixture start")
    game_rows=[r for r in pin if matchup_key(r.get("Game"),e["engine_team_key"])==game and start and stamp(r.get("Start (UTC)")) and abs((stamp(r["Start (UTC)"])-start).total_seconds())<=900]
    pp={r.get("Player") for r in rows if str(r.get("Platform","")).lower()=="prizepicks" and matchup_key(r.get("Game"),e["engine_team_key"])==game and start and stamp(r.get("Start (UTC)")) and abs((stamp(r["Start (UTC)"])-start).total_seconds())<=900}
    player=_book_player(name,game_rows,pp)
    if not player:return fail("ambiguous player identity",timed)
    selected=[r for r in game_rows if normalize_player_name(r.get("Player"),strip_suffix=False)==player]
    passed.append("player identity")
    stat=[r for r in selected if cols(card) and cols(r)==cols(card) and weights(r)==weights(card) and period(r)==period(card)]
    if not stat:return fail("stat period or scoring unavailable",selected)
    passed.append("stat period scoring")
    line=[r for r in stat if e["ui_number"](r.get("Line")) is not None and e["ui_number"](r.get("Line"))==e["ui_number"](card.get("Line"))]
    if not line:return fail("exact line unavailable",stat)
    passed.append("exact line")
    def fresh(r):
        o,c=stamp(r.get("Odds checked (UTC)")),stamp(r.get("Provider fetched at"))
        return not (o and o>=start or c and (c>=start or o and not -5<=(c-o).total_seconds()<=1800))
    good=[r for r in line if fresh(r)]
    if not good:return fail("quote timestamp rejected",line)
    passed.append("timestamp validation")
    pairs=defaultdict(lambda:defaultdict(set))
    for r in good:
        price=e["ui_number"](r.get("Odds"))
        side=str(r.get("Direction","")).upper()
        if price is None or abs(price)<100 or side not in ("MORE","LESS"):continue
        key=(str(r.get("Fixture ID") or stamp(r["Start (UTC)"]).isoformat()),str(r.get("Market ID") or cols(card)),str(r.get("Odds checked (UTC)") or ""),str(r.get("Provider fetched at") or ""))
        pairs[key][side].add(price)
    clean=[(next(iter(v["MORE"])),next(iter(v["LESS"]))) for v in pairs.values() if set(v)=={"MORE","LESS"} and all(len(x)==1 for x in v.values())]
    if not clean:return fail("missing or conflicting two-sided odds",good)
    passed.append("two sided")
    valid=set()
    for a,b in clean:
        try:power_devig(a,b)
        except ValueError:continue
        valid.add((a,b))
    if not valid:return fail("Power Devig rejected",good)
    passed.append("Power Devig")
    if len(valid)>1:return fail("conflicting valid price snapshots",good)
    passed.append("unique price pair")
    return "valid replay pair not selected by effective market",passed,good[:5]

def evidence(r):
    return {**{k:r.get(k) for k in ("Player","Game","Stat","Period","Line","Direction","Odds","Start (UTC)","Odds checked (UTC)","Provider fetched at","Fixture ID","Market ID")},"provider":provider(r)}

def bucket(p):
    for limit,label in ((.51,"50-51"),(.52,"51-52"),(.53,"52-53"),(.535,"53-53.5"),(.54,"53.5-54"),(.55,"54-55")):
        if p<limit:return label
    return "55+"

def main():
    e=load_helpers()
    now=datetime.now(timezone.utc)
    tz=ZoneInfo("America/Los_Angeles")
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("date", nargs="?", default="2026-12-10")
    day=datetime.strptime(parser.parse_args().date,"%Y-%m-%d").date()
    start=datetime.combine(day,datetime.min.time(),tz).astimezone(timezone.utc)
    end=datetime.combine(day+timedelta(days=1),datetime.min.time(),tz).astimezone(timezone.utc)
    data=query("SELECT payload,updated FROM sports_records WHERE namespace='board' AND key='board'")
    if len(data)!=1:
        raise RuntimeError("Saved board missing")
    board=json.loads(data[0][0])
    rows=board.get("v4_rows") or []
    def today(c):
        stamp=e["utc_timestamp"](c.get("Start (UTC)"))
        return pd.notna(stamp) and start<=stamp<end
    cards={e["identity"](c):c for c in rows if today(c) and str(c.get("Platform","")).lower()=="prizepicks" and str(c.get("Line Type","")).lower() in ("standard","regular")}
    forecasts=[]
    cursor=""
    while True:
        page=query("""SELECT key,json_object('id',json_extract(payload,'$.id'),'created_at',json_extract(payload,'$.created_at'),'event_id',json_extract(payload,'$.event_id'),'card',json_extract(payload,'$.card'),'result',json_object('direction',json_extract(payload,'$.result.direction'),'market',json_extract(payload,'$.result.market'))) FROM sports_records WHERE namespace='forecast' AND key>? AND julianday(json_extract(payload,'$.card."Start (UTC)"'))>=julianday(?) AND julianday(json_extract(payload,'$.card."Start (UTC)"'))<julianday(?) ORDER BY key LIMIT 100""",(cursor,start.isoformat(),end.isoformat()))
        if not page:break
        for key,payload in page:
            cursor=key
            forecasts.append((key,json.loads(payload)))
    index=e["forecast_index"](forecasts)
    class ReadStore:
        def query(self,sql,args,read=True):
            return query(sql,args)
    quotes,captures=saved_quotes(ReadStore(),day.isoformat())
    games=defaultdict(list)
    for row in rows+quotes:
        games[matchup_key(row.get("Game"),e["engine_team_key"])].append(row)

    totals=Counter(); reasons=Counter(); stages=Counter(); examples=Counter()
    stats=defaultdict(Counter); distribution=Counter(); consensus_distribution=Counter()
    sources=Counter(); replay_sources=Counter(); ages=defaultdict(list)
    all_rows=rows+quotes
    for card in cards.values():
        totals["standard"]+=1
        stat=card.get("Stat","Unknown");stats[stat]["total"]+=1
        frozen=e["saved_prediction"](index,card) or {}
        result=frozen.get("result") or {}
        local=games[matchup_key(card.get("Game"),e["engine_team_key"])]
        info=e["consensus_edge_info"](card,result,local)
        market=info.get("market") or {}
        pins=[b for b in (market.get("books") or [market]) if isinstance(b,dict) and str(b.get("book","")).lower()=="pinnacle" and valid_pair(b)]
        matched=market.get("match_method")=="teams-time-player-stat-period-line" and bool(pins)
        p=info.get("best_probability")
        if p is not None:
            totals["sharp_54"]+=int(p>=.54);totals["sharp_535"]+=int(p>=.535)
        attached=card.get("Sportsbook Quotes") or []
        # Reproduce the effective market first; replay retained quotes separately.
        pool=all_rows+attached
        reason,passed,samples=trace(card,pool,e)
        for stage in passed:stages[stage]+=1
        if matched:
            totals["matched"]+=1;stats[stat]["matched"]+=1
            pin=pins[0]
            distribution[bucket(max(float(pin["more"]),float(pin["less"])))]+=1
            if p is not None:consensus_distribution[bucket(p)]+=1
            source_set=set()
            for source in ("The Odds API","OddsPapi (native ID inference)","Unknown"):
                candidates=[r for r in local+attached if str(r.get("Platform","")).lower()=="pinnacle" and provider(r)==source]
                replay=e["engine_no_vig"](dict(card,**{"Sportsbook Quotes":[]}),candidates+[r for r in local if str(r.get("Platform","")).lower()=="prizepicks"])
                if not replay:continue
                replay_sources[source]+=1
                for b in replay.get("books") or [replay]:
                    if all(b.get(k)==pin.get(k) for k in ("over_price","under_price","observed_at","captured_at")):
                        source_set.add(source)
            label=" + ".join(sorted(source_set)) or "Unattributed frozen pair"
            sources[label]+=1
            o,c=stamp(pin.get("observed_at")),stamp(pin.get("captured_at"))
            if o and c:ages[label].append((c-o).total_seconds()/60)
            print("MATCH",json.dumps(dict(player=card.get("Player"),stat=stat,line=card.get("Line"),source=label,market_source=info.get("source"),pin=pin,consensus_probability=p)),flush=True)
        else:
            reasons[reason]+=1;stats[stat]["unmatched"]+=1
            print("UNMATCHED",json.dumps(dict(id=e["identity"](card),player=card.get("Player"),stat=stat,line=card.get("Line"),game=card.get("Game"),reason=reason)),flush=True)
            if examples[reason]<5:
                examples[reason]+=1
                print("EXAMPLE",json.dumps(dict(reason=reason,card=evidence(card),quotes=[evidence(r) for r in samples])),flush=True)
    print("FUNNEL_SCOPE",json.dumps(dict(day=str(day),board_updated=data[0][1],saved_quotes=len(quotes),forecast_count=len(forecasts),note="Retained decoded quotes only; absent evidence is not proof of provider noncoverage. Raw stale quotes may have been discarded upstream. Replay stages may differ from frozen effective market.")))
    print("TOTALS",json.dumps(dict(totals)))
    print("RECONCILIATION",json.dumps(dict(expected=[679,234,445],actual=[totals["standard"],totals["matched"],sum(reasons.values())],matches_expected=[totals["standard"],totals["matched"],sum(reasons.values())]==[679,234,445])))
    print("REPLAY_FUNNEL",json.dumps(dict(stages)))
    print("PRIMARY_FAILURES",json.dumps(dict(reasons)))
    print("STAT_COVERAGE",json.dumps(stats))
    print("PINNACLE_DISTRIBUTION",json.dumps(dict(distribution)))
    print("CONSENSUS_DISTRIBUTION_MATCHED",json.dumps(dict(consensus_distribution)))
    print("MATCHED_PROVIDER_ATTRIBUTION",json.dumps(dict(sources)))
    print("MATCHED_PROVIDER_REPLAY_COVERAGE",json.dumps(dict(replay_sources)))
    print("QUOTE_AGE_MINUTES",json.dumps({k:dict(n=len(v),median=median(v),min=min(v),max=max(v)) for k,v in ages.items()}))
if __name__=="__main__":
    main()
