"""Export saved engine predictions without recalculation or provider calls."""
import csv
import json
import math
from scripts import audit_export

FIELDS = """forecast_id engine_version player player_id event_id game platform market line direction projection forecast_created game_start raw_probability calibrated_probability raw_p_more raw_p_less simulated_probability p_more p_less p_push runs generated_at mean_minutes mean_box_score actual status outcome graded_at brier_probability brier_target brier_score""".split()

def read(sql):
    audit_export.SQL = sql
    return audit_export.read_rows()

def write(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print(path, len(rows), "rows")

def main():
    analytical, monte = [], []
    last = ""
    while True:
        # Keys originate from the database; quote them as SQL string literals.
        cursor = last.replace("'", "''")
        batch = read(f"""SELECT f.key,f.payload,g.payload,m.payload,a.payload
        FROM sports_records f
        LEFT JOIN sports_records g ON g.namespace='grade' AND g.key=f.key
        LEFT JOIN sports_records m ON m.namespace='monte_carlo_results' AND m.key='player-game-mc-v1:'||f.key
        LEFT JOIN sports_records a ON a.namespace='audit_error' AND a.key=f.key
        WHERE f.namespace='forecast' AND f.key>'{cursor}'
        ORDER BY f.key LIMIT 50""")
        if not batch:
            break
        for key, fp, gp, mp, ap in batch:
            f, g, m, a = [json.loads(p) if p else {} for p in (fp,gp,mp,ap)]
            if a.get("legacy_retired"):
                continue
            c, r = f.get("card") or {}, f.get("result") or {}
            outcome = g.get("outcome") or "PENDING"
            row = dict(forecast_id=key, engine_version=r.get("model_version") or r.get("engine_version") or r.get("version"),
                player=c.get("Player"), player_id=r.get("player_id"), event_id=f.get("event_id"),
                game=c.get("Game"), platform=c.get("Platform"), market=c.get("Stat"), line=c.get("Line"),
                direction=r.get("direction"), projection=r.get("projection"), forecast_created=f.get("created_at"),
                game_start=c.get("Start (UTC)"), raw_probability=r.get("estimated_hit_probability"),
                calibrated_probability=r.get("calibrated_probability"), raw_p_more=r.get("raw_p_more"),raw_p_less=r.get("raw_p_less"),
                actual=g.get("actual"),status=g.get("status") or ("IDENTITY_REVIEW" if a.get("incident_key") else "PENDING"),
                outcome=outcome,graded_at=g.get("graded_at"))
            def brier(row, p):
                if outcome in ("WIN","LOSS") and isinstance(p,(int,float)) and math.isfinite(p) and 0<=p<=1:
                    y=int(outcome=="WIN")
                    row.update(brier_probability=p,brier_target=y,brier_score=(p-y)**2)
                return row
            analytical.append(brier(row.copy(),row["calibrated_probability"]))
            if m.get("version")=="player-game-mc-v1" and m.get("forecast_id")==key:
                mc=dict(row,engine_version=m["version"],projection=None,raw_probability=None,calibrated_probability=None,raw_p_more=None,raw_p_less=None)
                for field in ("simulated_probability","p_more","p_less","p_push","runs","generated_at","mean_minutes"):
                    mc[field]=m.get(field)
                mc["mean_box_score"]=json.dumps(m.get("mean_box_score"))
                if m.get("direction")!=row["direction"]:
                    raise ValueError("MC direction mismatch: "+key)
                monte.append(brier(mc,m.get("simulated_probability")))
        last=batch[-1][0]
    write("analytical_engine.csv",analytical)
    write("monte_carlo_v1.csv",monte)

if __name__=="__main__":
    main()
