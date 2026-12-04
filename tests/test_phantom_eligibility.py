import ast
import unittest
from pathlib import Path

tree = ast.parse((Path(__file__).resolve().parents[1] / "app.py").read_text())
env = {}
for node in tree.body:
    if isinstance(node, ast.FunctionDef) and node.name in ("pick_offered_sides", "pick_is_selectable"):
        exec(compile(ast.Module(body=[node], type_ignores=[]), "app.py", "exec"), env)
workflow = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Workflow")
calculate = next(n for n in workflow.body if isinstance(n, ast.FunctionDef) and n.name == "calculate")
exec(compile(ast.Module(body=[calculate], type_ignores=[]), "app.py", "exec"), env)

class PhantomEligibilityTests(unittest.TestCase):
    def test_policy_matrix(self):
        for tier, sides, expected in [
            ("Standard", ["MORE", "LESS"], (True, True)),
            ("Regular", ["LESS"], (False, True)),
            ("Goblin", ["MORE", "LESS"], (True, False)),
            ("Goblin", ["LESS"], (False, False)),
            ("Demon", ["MORE", "LESS"], (False, False)),
            ("Unknown", ["MORE", "LESS"], (False, False)),
            ("Standard", None, (False, False)),
            ("Goblin", None, (False, False)),
        ]:
            with self.subTest(tier=tier, sides=sides):
                card = {"Platform": "prizepicks", "Line Type": tier}
                if sides is not None:
                    card["Available Sides"] = sides
                self.assertEqual(tuple(env["pick_is_selectable"](card, {"direction": d}) for d in ("MORE", "LESS")), expected)
                self.assertFalse(env["pick_is_selectable"](card, {"direction": "PASS"}))

    def test_demon_rejected_before_event_lookup(self):
        class NoCalls:
            def event_for(self, card):
                raise AssertionError("Unexpected API path")
        with self.assertRaisesRegex(ValueError, "PASS"):
            env["calculate"](NoCalls(), {"Platform": "prizepicks", "Line Type": "Demon", "Available Sides": ["MORE"]}, "season")
