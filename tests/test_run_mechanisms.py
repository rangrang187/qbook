"""机制筛查的对照边界、阈值计数和独立轮次契约。"""

import importlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
runner = importlib.import_module("run-mechanisms")
plan = {"warm": 1, "seconds": 4, "guard": 1}


class Mechanisms(unittest.TestCase):
    def test_two_factors(self):
        actual = [runner.policy(f"V{i}", 12, False, plan)[:2] for i in range(4)]
        self.assertEqual(
            actual,
            [("base", "block"), ("base", "spin"), ("both", "block"), ("both", "spin")],
        )

    def test_only_one_wait(self):
        for invalid in ("V1+V5", "stock+V3", "V3+V4", "V5+V5", "V0+V2", "V3+V2", "V7"):
            with self.assertRaises(ValueError):
                runner.policy(invalid, 5, True, plan)
        self.assertEqual(runner.policy("V4", 5, False, plan)[1], "hybrid")
        self.assertEqual(runner.policy("V4", 12, False, plan)[1], "hybrid12")
        io, feed, settings = runner.policy("V2+V5+V6", 12, False, plan)
        self.assertEqual((io, feed), ("both", "block"))
        self.assertEqual(settings("publish"), {"QT_TX": "on"})
        self.assertEqual(
            settings("service"),
            dict(
                QV_WAIT="block",
                QM_RX_US="12",
                QM_RX_DIAG="0",
                QM_RX_WARM="200000",
                QM_RX_N="400000",
            ),
        )
        self.assertEqual(
            runner.policy("V0", 5, True, plan)[2]("publish")["QT_TX"], "shadow"
        )

    def test_thresholds_use_actual_attempt_and_only_measured_cohort(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            starts = np.arange(120, dtype="<i8") * 2000000
            delta = np.array([999, 1000, 1000000, 1000001] * 30)
            np.column_stack((starts, starts + 1)).tofile(folder / "send.bin")
            (starts + delta).tofile(folder / "t10.bin")
            row = dict(rate=40, warm=1, n=40, phase="screen")
            result = dict(row=row, windows=[{} for _ in range(10)])
            with patch.object(runner.audit, "trace", return_value={}):
                runner.measure(result, folder, "stock", 5, "block")
            self.assertEqual(row["under1_pct"], 25)
            self.assertEqual(row["over1ms_ppm"], 250000)
            self.assertEqual(row["send_book_min_us"], 0.999)
            self.assertEqual(row["send_book_max_us"], 1000.001)
            self.assertEqual(row["over1ms_n"], 10)
