"""Regression checks for the MC V2 shadow anchor source."""
from copy import deepcopy
from unittest.mock import Mock, patch
import unittest

import pandas as pd

from power_devig import power_devig
from scripts.mc_v2_oddspapi import pinnacle_rows
from scripts.shadow_mc_v2 import MC_V2_ANCHOR_SOURCE, choose_anchors, oddspapi_anchors


class OddsPapiAnchorsTests(unittest.TestCase):
    def setUp(self):
        self.card = {"Player": "Example Player", "Game": "LAL vs BOS",
                     "Start (UTC)": "2026-12-09T02:00:00Z", "Period": "result"}
        self.snapshot = pd.Timestamp("2026-12-09T01:00:00Z")
        self.fixture = dict(self.card, **{"Fixture ID": "fixture"})
        self.catalog = {}
        self.markets = {}
        for i, stat in enumerate(("points", "rebounds", "assists")):
            self.catalog[str(i)] = {"marketType": stat, "period": "result", "playerProp": True,
                                    "handicap": 10.5, "outcomes": [
                                        {"outcomeId": "1", "outcomeName": "Over"},
                                        {"outcomeId": "2", "outcomeName": "Under"},
                                    ]}
            self.markets[str(i)] = {"marketActive": True, "outcomes": {
                side: {"players": {"7": {"playerName": "Example Player", "active": True,
                                         "mainLine": False, "priceAmerican": price,
                                         "changedAt": "2026-12-09T00:53:00Z",
                                         "bookmakerChangedAt": "2026-12-09T00:52:00Z"}}}
                for side, price in (("1", "-150"), ("2", "+130"))
            }}
        self.payload = {"fixtureId": "fixture", "statusId": 0, "startTime": self.card["Start (UTC)"],
                        "bookmakerOdds": {"pinnacle": {"bookmakerIsActive": True, "suspended": False,
                                                      "markets": self.markets}}}

    def quotes(self):
        return pinnacle_rows(self.payload, self.fixture, self.catalog, self.snapshot)

    def select(self, live, cached, cutoff=None):
        return choose_anchors(self.card, live_quotes=live, cached_quotes=cached,
                              shadow_cutoff=lambda: cutoff or self.snapshot,
                              forecast_cutoff=self.snapshot, forecast_names={}, source="oddspapi")

    def test_odds_papi_takes_priority_and_devigs_raw_prices_only_once(self):
        self.assertEqual(MC_V2_ANCHOR_SOURCE, "oddspapi")
        direct = Mock(return_value=self.quotes())
        cached = Mock(return_value=[dict(row, Line=11.5) for row in self.quotes()])
        with patch("market_compare.power_devig", wraps=power_devig) as devig:
            result, source = self.select(direct, cached)
        self.assertEqual(source, "oddspapi")
        cached.assert_not_called()
        self.assertEqual(devig.call_count, 3)
        for call in devig.call_args_list:
            self.assertEqual(call.args, (-150.0, 130.0))
        self.assertEqual(result, dict.fromkeys(("PTS", "REB", "AST"), (10.5, power_devig(-150, 130)[0])))

    def test_market_inactive_flag_allows_valid_two_sided_quotes(self):
        for market in self.markets.values():
            market["marketActive"] = False
        result, source = self.select(self.quotes, Mock())
        self.assertEqual(source, "oddspapi")
        self.assertEqual(set(result), {"PTS", "REB", "AST"})

    def test_inactive_quotes_still_require_valid_prices_on_both_sides(self):
        for market in self.markets.values():
            market["marketActive"] = False
            for outcome in market["outcomes"].values():
                outcome["players"]["7"]["active"] = False
        cached = Mock()
        result, source = self.select(self.quotes, cached)
        self.assertEqual(source, "oddspapi")
        self.assertEqual(set(result), {"PTS", "REB", "AST"})
        cached.assert_not_called()

        under = self.markets["0"]["outcomes"]["2"]["players"]["7"]
        for missing_price in (None, 0, "NaN"):
            with self.subTest(price=missing_price):
                under["priceAmerican"] = missing_price
                with self.assertRaisesRegex(ValueError, "PTS anchor"):
                    oddspapi_anchors(self.card, self.quotes(), self.snapshot)

    def test_conflicting_provider_timestamp_falls_back_for_complete_set(self):
        cached_rows = [dict(row, Line=11.5) for row in self.quotes()]
        quote = self.markets["0"]["outcomes"]["2"]["players"]["7"]
        quote["bookmakerChangedAt"] = "2026-12-09T01:01:00Z"
        result, source = self.select(self.quotes, lambda: cached_rows)
        self.assertEqual(source, "the_odds_api")
        self.assertEqual(result, dict.fromkeys(("PTS", "REB", "AST"), (11.5, power_devig(-150, 130)[0])))

    def test_timestamp_conflict_cannot_pair_sides_across_responses(self):
        rows = deepcopy(self.quotes())
        for row in rows:
            if row["Stat Key"] == "PTS" and row["Direction"] == "LESS":
                row["Provider fetched at"] = "2026-12-09T00:59:00Z"
        with self.assertRaisesRegex(ValueError, "PTS anchor"):
            oddspapi_anchors(self.card, rows, self.snapshot)

    def test_snapshot_after_shadow_cutoff_falls_back(self):
        direct = self.quotes()
        earlier = self.snapshot - pd.Timedelta(minutes=1)
        cached = [dict(row, Line=11.5) for row in direct]
        result, source = self.select(lambda: direct, lambda: cached, cutoff=earlier)
        self.assertEqual(source, "the_odds_api")
        self.assertEqual(result["PTS"][0], 11.5)

    def test_ambiguous_active_lines_fall_back(self):
        rows = self.quotes()
        alternate = [dict(row, Line=11.5) for row in rows if row["Stat Key"] == "PTS"]
        result, source = self.select(lambda: rows + alternate, lambda: rows)
        self.assertEqual(source, "the_odds_api")
        self.assertEqual(result["PTS"][0], 10.5)
