import unittest
from team_normalization import normalize_team
from market_compare import compare_no_vig, matchup_key

class TeamNormalizationTests(unittest.TestCase):
    def test_all_30_teams(self):
        cases = [["ATL","Atlanta Hawks","Atlanta","Hawks"],["BOS","Boston Celtics","Boston","Celtics"],["BKN","Brooklyn Nets","Brooklyn","Nets","BRK"],["CHA","Charlotte Hornets","Charlotte","Hornets","CHO"],["CHI","Chicago Bulls","Chicago","Bulls"],["CLE","Cleveland Cavaliers","Cleveland","Cavaliers","Cavs"],["DAL","Dallas Mavericks","Dallas","Mavericks","Mavs"],["DEN","Denver Nuggets","Denver","Nuggets"],["DET","Detroit Pistons","Detroit","Pistons"],["GSW","Golden State Warriors","Golden State","Warriors","GS"],["HOU","Houston Rockets","Houston","Rockets"],["IND","Indiana Pacers","Indiana","Pacers"],["LAC","Los Angeles Clippers","LA Clippers","Clippers"],["LAL","Los Angeles Lakers","LA Lakers","Lakers"],["MEM","Memphis Grizzlies","Memphis","Grizzlies"],["MIA","Miami Heat","Miami","Heat"],["MIL","Milwaukee Bucks","Milwaukee","Bucks"],["MIN","Minnesota Timberwolves","Minnesota","Timberwolves","Wolves"],["NOP","New Orleans Pelicans","New Orleans","Pelicans","NO","NOLA"],["NYK","New York Knicks","New York","Knicks","NY"],["OKC","Oklahoma City Thunder","Oklahoma City","Thunder"],["ORL","Orlando Magic","Orlando","Magic"],["PHI","Philadelphia 76ers","Philadelphia","76ers","Sixers"],["PHX","Phoenix Suns","Phoenix","Suns","PHO"],["POR","Portland Trail Blazers","Portland","Trail Blazers","Blazers"],["SAC","Sacramento Kings","Sacramento","Kings"],["SAS","San Antonio Spurs","San Antonio","Spurs","SA"],["TOR","Toronto Raptors","Toronto","Raptors"],["UTA","Utah Jazz","Utah","Jazz","UTAH"],["WAS","Washington Wizards","Washington","Wizards","WSH"]]
        self.assertEqual(len(cases), 30)
        for code, *aliases in cases:
            for alias in [code, *aliases]:
                with self.subTest(code=code, alias=alias):
                    self.assertEqual(normalize_team(alias), code)
                    self.assertEqual(normalize_team(alias.lower()), code)
    def test_unknown_and_ambiguous(self):
        for alias in ("LA", "Los Angeles", "", None, "Unknown"):
            self.assertEqual(normalize_team(alias), "")
        self.assertIsNone(matchup_key("LA vs Nets", normalize_team))
        self.assertIsNone(matchup_key("BKN vs Nets", normalize_team))
    def test_cross_provider_market(self):
        card = {"Game":"Nets vs Lakers","Start (UTC)":"2026-12-10T03:00:00Z","Player":"Test Player","Period":"result","Line":20.5}
        rows = [dict(card, Game="LAL vs BKN", Platform="pinnacle", Direction=side, Odds=-110) for side in ("MORE","LESS")]
        args = (lambda x: str(x).lower(), lambda x: x, lambda c: ["PTS"], lambda c: None)
        self.assertIsNotNone(compare_no_vig(card, rows, *args))
        self.assertIsNone(compare_no_vig(dict(card, Game="LA vs Nets"), rows, *args))
        self.assertIsNone(compare_no_vig(dict(card, Game="Clippers vs Nets"), rows, *args))
