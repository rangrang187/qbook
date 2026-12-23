"""ZeroMQ 图表的独立轮次、负载隔离和逐位置对齐。"""

import importlib.util
import unittest
from pathlib import Path

file = Path(__file__).resolve().parents[1] / "scripts/plot-zmq.py"
spec = importlib.util.spec_from_file_location("plot_zmq", file)
plot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plot)


def trial(i, **updates):
    row = dict(
        trial=str(i),
        phase="final",
        group="full",
        rate="100000",
        burst="0",
        rep=str(i),
        status="OK",
        variant="base",
        plan_book99_us="10",
        plan_book999_us="25",
        total_cpu="304",
    )
    row.update(updates)
    return row


class ZmqReportTests(unittest.TestCase):
    def test_policy_labels(self):
        self.assertEqual(plot.label("base"), "Default")
        self.assertEqual(plot.label("original"), "Stock")
        self.assertEqual(plot.label("both+first"), "Poll both + First early")
        self.assertEqual(plot.label("pub12"), "TX 12 µs")

    def test_separate_loads_modes_and_diagnostic_runs(self):
        rows = [
            trial(1),
            trial(2, plan_book99_us="70", plan_book999_us="1500", total_cpu=""),
            trial(3, status="LATE", plan_book99_us="999"),
            trial(4, burst="1000"),
            trial(5, phase="diagnose"),
            trial(6, rate="1000"),
            trial(7, group="iso"),
            trial(8, variant="pub+first"),
            trial(9, status="LATE", burst="100"),
        ]
        groups = plot.summarize(rows)
        self.assertEqual(len(groups), 7)
        (r,) = [r for r in groups if r["runs"] == 3]
        self.assertEqual((r["valid"], r["plan_book99_us"]), (2, 40))
        self.assertEqual(r["max_run_plan_book999_us"], 1500)
        self.assertIsNone(r["total_cpu"])
        (invalid,) = [r for r in groups if not r["valid"]]
        self.assertIsNone(invalid["plan_book99_us"])

    def test_repeated_trial(self):
        with self.assertRaises(ValueError):
            plot.summarize([trial(1), trial(1)])

    def test_position_requires_every_run_and_message(self):
        trials = [trial(1, burst="2"), trial(2, burst="2")]
        positions = [
            dict(
                trial=r["trial"],
                position=str(i),
                p50_us="10",
                p95_us=str(i + int(r["trial"])),
            )
            for r in trials
            for i in (1, 2)
        ]
        profiles = plot.profiles(trials, positions[::-1])
        self.assertEqual(next(iter(profiles.values()))["base"], [2.5, 3.5])
        self.assertFalse(plot.profiles(trials, []))
        with self.assertRaises(ValueError):
            plot.profiles(trials, positions[:-1])
        with self.assertRaises(ValueError):
            plot.profiles(trials, positions + [positions[0]])
