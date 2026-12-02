"""Inspect one public ESPN event without database or paid-provider access."""
import json
import requests

def main():
    event="401909324"
    response=requests.get("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary",
                          params={"event":event},timeout=30)
    response.raise_for_status()
    data=response.json()
    header=data.get("header",{})
    if str(header.get("id"))!=event:
        raise ValueError("Event identity mismatch")
    rows=[]
    for group in data.get("boxscore",{}).get("players",[]):
        for section in group.get("statistics",[]):
            for row in section.get("athletes",[]):
                athlete=row.get("athlete",{})
                if str(athlete.get("id"))=="3064440" or "lavine" in athlete.get("displayName","").lower():
                    rows.append({"team":group.get("team",{}).get("displayName"),"athlete":athlete,
                                 "didNotPlay":row.get("didNotPlay"),"labels":section.get("labels"),"stats":row.get("stats")})
    result={"event":event,"competitions":header.get("competitions"),"matches":rows,
            "injuries":data.get("injuries",[])}
    with open("lavine_evidence.json","w") as out:
        json.dump(result,out,indent=2)
    print("LAVINE_SUMMARY",json.dumps({"event":event,"matches":rows,
        "status":[c.get("status",{}).get("type") for c in header.get("competitions",[])],
        "teams":[c.get("team",{}).get("displayName") for game in header.get("competitions",[]) for c in game.get("competitors",[])]}))
if __name__=="__main__":
    main()
