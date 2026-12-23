import sys
import unittest
from pathlib import Path
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from latency_analysis import due, stats, distribution


class LatencyTest(unittest.TestCase):
    def test_minimum_and_tail(self):
        m = stats(np.arange(1, 10001, dtype=np.int64))
        self.assertEqual(
            (m["min"], m["p1"], m["p99"], m["p999"], m["p9999"], m["max"]),
            (0.001, 0.1, 9.9, 9.99, 9.999, 10),
        )

    def test_zero_and_negative(self):
        self.assertEqual(stats(np.array([0]))["min"], 0)
        with self.assertRaises(ValueError):
            stats(np.array([0, -1]))

    def test_insufficient_tail(self):
        self.assertIsNone(stats(np.arange(200))["p999"])
        self.assertIsNone(stats(np.arange(9999))["p9999"])

    def test_absolute_bursts(self):
        self.assertEqual(
            due(np.array([99, 100, 999, 1000]), 1000, 100).tolist(),
            [0, 100000000, 900000000, 1000000000],
        )
        self.assertEqual(
            due(np.array([899, 999, 1000]), 1000, 300).tolist(),
            [600000000, 900000000, 1000000000],
        )

    def test_compact(self):
        a = np.array([0, 432, 16000, 2500000])
        h, c = distribution(a)
        self.assertEqual(sum(h["counts"]), len(a))
        self.assertEqual([c["x"][0], c["x"][-1]], [0, 2500])
