import unittest
from collections import Counter
from scripts.backtest_mc_v2 import cols,base_name,anchors,stamp

class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.card={"Player":"Example Player Jr.","Game":"LAL vs BOS","Start (UTC)":"2026-12-02T02:00:00Z","Period":"fullgame"}
        self.cutoff=stamp("2026-12-02T01:00:00Z")
        self.rows=[dict(self.card,**{"Player":"Example Player","Platform":"pinnacle","Stat Key":s,"Line":10.5,"Odds":-110,"Direction":d,"Fixture ID":"fixture","Market ID":"player_"+s,"Provider fetched at":"2026-12-02T00:50:00Z","Odds checked (UTC)":"2026-12-02T00:49:00Z"}) for s in ("points","rebounds","assists") for d in ("MORE","LESS")]
    def test_points(self): self.assertEqual(cols({"Stat Key":"points"}),("PTS",))
    def test_rebounds(self): self.assertEqual(cols({"Stat Key":"rebounds"}),("REB",))
    def test_assists(self): self.assertEqual(cols({"Stat Key":"assists"}),("AST",))
    def test_abbreviations(self):
        for raw,expected in [("PTS","PTS"),("REB","REB"),("AST","AST"),("steals","STL"),("blocks","BLK"),("turnovers","TOV"),("three_point_fg","3PM"),("FG3M","3PM")]:
            self.assertEqual(cols({"Stat Key":raw}),(expected,))
    def test_combined(self): self.assertNotEqual(cols({"Stat Key":"points_assists_rebounds"}),("PTS",))
    def test_player(self):
        with self.assertRaisesRegex(ValueError,"player"): anchors(dict(self.card,Player="Other Player"),self.rows,self.cutoff)
    def test_game(self):
        with self.assertRaisesRegex(ValueError,"game"): anchors(dict(self.card,Game="LAL vs NYK"),self.rows,self.cutoff)
    def test_future(self):
        with self.assertRaisesRegex(ValueError,"timestamp"): anchors(self.card,[dict(q,**{"Provider fetched at":"2026-12-02T01:01:00Z"}) for q in self.rows],self.cutoff)
    def test_stale(self):
        with self.assertRaisesRegex(ValueError,"timestamp"): anchors(self.card,[dict(q,**{"Provider fetched at":"2026-12-02T00:20:00Z","Odds checked (UTC)":"2026-12-02T00:19:00Z"}) for q in self.rows],self.cutoff)
    def test_snapshot(self):
        rows=[dict(q,**{"Provider fetched at":"2026-12-02T00:51:00Z"}) if q["Direction"]=="LESS" else q for q in self.rows]
        with self.assertRaisesRegex(ValueError,"PTS anchor"): anchors(self.card,rows,self.cutoff)
    def test_ambiguous_line(self):
        with self.assertRaisesRegex(ValueError,"PTS anchor"): anchors(self.card,self.rows+[dict(q,Line=11.5) for q in self.rows if q["Stat Key"]=="points"],self.cutoff)
    def test_missing_market(self):
        with self.assertRaisesRegex(ValueError,"AST anchor"): anchors(self.card,[q for q in self.rows if q["Stat Key"]!="assists"],self.cutoff)
    def test_suffix(self):
        for suffix in ("Jr.","Sr.","II","III","IV","V"): self.assertEqual(base_name("Example Player "+suffix),"exampleplayer")
        self.assertEqual(set(anchors(self.card,self.rows,self.cutoff)),{"PTS","REB","AST"})
        with self.assertRaisesRegex(ValueError,"ambiguous"): anchors(self.card,self.rows+[dict(self.rows[0],Player="Example Player Sr.")],self.cutoff)
        with self.assertRaisesRegex(ValueError,"conflicting"): anchors(self.card,[dict(q,Player="Example Player Sr.") for q in self.rows],self.cutoff)
        with self.assertRaisesRegex(ValueError,"ambiguous"): anchors(self.card,self.rows,self.cutoff,forecast_names={"exampleplayer":{"exampleplayerjr","exampleplayersr"}})

if __name__=="__main__": unittest.main()
