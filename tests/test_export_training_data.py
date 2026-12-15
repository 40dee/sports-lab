import csv
import json
import unittest
from unittest.mock import mock_open, patch

from research import export_training_data


class TestTrainingExportSelection(unittest.TestCase):
    def test_only_explicitly_selectable_forecasts_are_written(self):
        cases = [
            ("Goblin", "LESS", {"selection_allowed": False}),
            ("Demon", "LESS", {"selection_allowed": False}),
            ("Goblin", "MORE", {}),
            ("Goblin", "MORE", {"selection_allowed": None}),
            ("Goblin", "MORE", {"selection_allowed": 1}),
            ("Goblin", "MORE", {"selection_allowed": "true"}),
            ("Goblin", "MORE", {"selection_allowed": True}),
            ("Demon", "MORE", {"selection_allowed": True}),
            ("Standard", "LESS", {"selection_allowed": True}),
        ]
        records = []
        for index, (tier, direction, flags) in enumerate(cases):
            forecast = {
                "created_at": "2026-12-10T20:00:00+00:00",
                "card": {
                    "Platform": "PrizePicks",
                    "Player": f"Test Player {index}",
                    "Game": "Los Angeles Lakers vs Boston Celtics",
                    "Stat": "Fantasy Score",
                    "Line": 20.5,
                    "Line Type": tier,
                    "Start (UTC)": "2026-12-11T01:00:00+00:00",
                },
                "result": {"direction": direction, **flags},
            }
            grade = {"actual": 25, "outcome": "WIN" if direction == "MORE" else "LOSS"}
            records.append((str(index), json.dumps(forecast), json.dumps(grade)))

        output = mock_open()
        with (
            patch.object(export_training_data, "pages", side_effect=(records, [])),
            patch.object(export_training_data, "find_anchor", return_value=None) as find_anchor,
            patch.object(export_training_data, "open", output, create=True),
            patch("builtins.print") as print_summary,
        ):
            export_training_data.main()

        rows = list(csv.DictReader(call.args[0] for call in output().write.call_args_list))
        self.assertEqual([(row["forecast_id"], row["outcome"]) for row in rows],
                         [("6", "WIN"), ("7", "WIN"), ("8", "LOSS")])
        self.assertEqual(json.loads(print_summary.call_args.args[1])["skipped"], {"selection_not_allowed": 6})
        for call in find_anchor.call_args_list:
            self.assertEqual(len(call.args[4]), len(cases))
