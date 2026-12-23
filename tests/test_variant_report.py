import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from variant_report import aggregate

spec = importlib.util.spec_from_file_location("variants", SCRIPTS / "run-variants.py")
variants = importlib.util.module_from_spec(spec)
spec.loader.exec_module(variants)


class VariantTests(unittest.TestCase):
    def test_fixed_matrix(self):
        pairs = list(variants.cases("screen", []))
        self.assertEqual(len(set(pairs)), 48)
        self.assertEqual(pairs, list(variants.cases("screen", [])))
        for variant, group, _ in pairs:
            if variant in ("shm", "native"):
                self.assertEqual(group, "iso")
        self.assertNotEqual(pairs[0][0], pairs[16][0])

    def test_exclude_unsupported_full_comparisons(self):
        for selected in (["native"], ["shm"], ["block", "block"], []):
            with self.assertRaises(ValueError):
                list(variants.cases("confirm", selected))

    def test_aggregate_keeps_independent_repeats(self):
        row = dict(phase="screen", variant="spin", group="full", n="400000", rate="100000",
                   status="OK", over100_count="15", p999_us="50", rep="1")
        a, b = list(aggregate([row, dict(row, rep="2", p999_us="20"),
                               dict(row, rep="3", p999_us="300"),
                               dict(row, phase="confirm", n="3000000"),
                               dict(row, phase="profile"), dict(row, status="OFF_TARGET")]))
        self.assertEqual(a["phase"], "confirm")
        self.assertEqual(b["p999_us"], 50)
        self.assertEqual(b["total_over100"], 45)
        self.assertEqual(b["worst_run_p999_us"], 300)
        self.assertEqual(b["repeats"], 3)
        self.assertEqual(b["send_book999_us"], "")
        with self.assertRaises(ValueError):
            list(aggregate([row, row]))
