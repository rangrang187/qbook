import importlib.util
from pathlib import Path
import sys
import unittest
import numpy as np

scripts = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(scripts))


def script(name):
    spec = importlib.util.spec_from_file_location(name, scripts / f"{name}.py")
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


run, verify = script("run-zmq"), script("check-zmq")


class ZmqTrial(unittest.TestCase):
    def test_clock(self):
        for b in (0, 100, 1000):
            np.testing.assert_array_equal(
                verify.scheduled(11, 100000, 1, 4, b),
                11 + run.due(np.arange(100000, 500000), 100000, b),
            )

    def test_bursts(self):
        positions, row = run.burst_profile(
            "test", np.array([1000, 2000, 2500, 21000]), 100000, 2
        )
        self.assertEqual(row["first95_us"], 2.5)
        self.assertEqual(row["last95_us"], 21)
        self.assertEqual(row["spill_pct"], 50)
        self.assertEqual(positions[-1]["position"], 2)
        with self.assertRaises(ValueError):
            run.burst_profile("x", np.array([2, 1]), 100000, 2)

    def test_matrix(self):
        self.assertEqual(run.unpack("both+first"), ("both", "first", 0))
        self.assertEqual(run.unpack("pub12+eight"), ("pub", "eight", 12))
        for invalid in ("pub+sub", "first+eight", "with", "base+sub", "pub+pub"):
            with self.assertRaises(ValueError):
                run.unpack(invalid)

    def test_pairing(self):
        baseline = dict(
            phase="final",
            group="full",
            rep=1,
            rate=100000,
            burst=100,
            trial="A",
            variant="base",
            plan_book99_us=10,
            status="OK",
        )
        candidate = dict(baseline, trial="B", variant="sub", plan_book99_us=8)
        (row,) = verify.paired([baseline, candidate])
        self.assertAlmostEqual(row["plan_book99_us_delta_pct"], -20)
        (row,) = verify.paired([baseline, dict(candidate, status="OFF_TARGET")])
        self.assertFalse(row["comparable"])
        self.assertEqual(row["plan_book99_us_delta_pct"], "")
        with self.assertRaises(ValueError):
            verify.paired([baseline, dict(candidate, burst=0)])
