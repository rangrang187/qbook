"""完整服务实验的计时边界、轮次配对和表格验证。"""

import importlib.util
from pathlib import Path
import unittest

FILE = Path(__file__).resolve().parents[1] / "scripts/plot-mechanisms.py"
spec = importlib.util.spec_from_file_location("plot_mechanisms", FILE)
plot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plot)


def trial(i, v="V0", **fields):
    r = {k: "50" for k in plot.METRICS}
    r.update(
        trial=f"trial_{i}_{v}",
        phase="screen",
        rate="100000",
        burst="0",
        warm="1",
        seconds="4",
        guard="1",
        n="400000",
        status="OK",
        rep=str(i),
        variant=v,
        budget_us="12" if v in ("V4", "V5") else "0",
    )
    r.update(fields)
    return r


class MechanismPlots(unittest.TestCase):
    def test_group_and_exclusion(self):
        rows = [
            trial(1),
            trial(2, send_book99_us="20", feed_cpu=""),
            trial(3, status="OFF_TARGET"),
            trial(4, phase="diag"),
            trial(5, group="iso"),
            trial(6, burst="100"),
        ]
        base, burst = plot.summarize(plot.groups(rows))
        self.assertEqual((base["valid"], base["runs"], base[plot.P99]), (2, 3, 35))
        self.assertEqual(
            (base["best_" + plot.P99], base["worst_" + plot.P99]), (20, 50)
        )
        self.assertIsNone(base["feed_cpu"])
        self.assertEqual(burst["runs"], 1)

    def test_paired_against_matching_budget_and_rep(self):
        rows = [
            trial(1),
            trial(1, "V4", send_book99_us="40"),
            trial(1, "V5", send_book99_us="20"),
            trial(2, "V5"),
            trial(1, "V2", status="LATE"),
            trial(2, "V4", burst="100"),
        ]
        data = plot.pairs(plot.groups(rows))
        pair = {(r["variant"], r["baseline"]): r for r in data}
        self.assertEqual(len(data), 4)
        self.assertEqual(pair["V5", "V4"][plot.P99 + "_change_pct"], -50)
        self.assertEqual(pair["V5", "V4"]["plan_book99_us_change_pct"], 0)
        self.assertEqual(pair["V5", "V0"][plot.P99 + "_delta"], -30)
        self.assertIsNone(pair["V2", "V0"][plot.P99 + "_delta"])

    def test_combination_and_stock(self):
        rows = [trial(1, v, phase="confirm") for v in ("stock", "V3", "V6", "V3+V6")]
        data = plot.pairs(plot.groups(rows))
        refs = {r["baseline"] for r in data if r["variant"] == "V3+V6"}
        self.assertEqual(refs, {"V3", "V6", "stock"})

    def test_inner_combination(self):
        rows = [trial(2, v, phase="confirm") for v in ("V3", "V2+V5", "V2+V5+V6")]
        pairs = {(r["variant"], r["baseline"]) for r in plot.pairs(plot.groups(rows))}
        self.assertEqual(pairs, {("V2+V5", "V3"), ("V2+V5+V6", "V2+V5")})

    def test_invalid_identity_and_metrics(self):
        for r in (
            trial(1),
            trial(2, n=2),
            trial(2, send_book99_us="nan"),
            trial(2, under1_pct=""),
        ):
            with self.assertRaises(ValueError):
                plot.groups([trial(1), r])
        with self.assertRaises(ValueError):
            plot.pairs(plot.groups([trial(1, "V4"), trial(1, "V5", budget_us="5")]))

    def test_diagnostic_windows_and_stock_eligibility(self):
        rows = [
            trial(1, v, group="full", phase="diag", verified="700000")
            for v in ("V0", "V4", "V5", "V6")
        ]
        rx = [
            dict(
                trial=r["trial"],
                diag="1",
                recv="400000",
                gaps="120",
                le5="10",
                le12="90",
                activate="120",
                signals="100",
                rx_us="0",
                spins="0",
                hits="0",
            )
            for r in rows
        ]
        rx[2].update(rx_us="12", spins="500", hits="250")
        tx = [
            dict(
                trial=r["trial"],
                mode="shadow",
                candidates="1000",
                skipped="0",
                ctl_add="700",
                ctl_del="700",
                delay_ns="100",
                delay_n="5",
            )
            for r in rows
        ]
        tx[3].update(mode="diag", skipped="992")
        base, outer, inner, sender = plot.diagnostics(rows, rx[::-1], tx)
        self.assertEqual(base["base_le12_pct"], 75)
        self.assertEqual(base["signals_10k"], 2.5)
        self.assertEqual(base["ctl_set_10k"], 10)
        self.assertIsNone(outer["inner_attempts"])
        self.assertIsNone(outer["hit_pct"])
        self.assertIsNone(inner["base_le12_pct"])
        self.assertEqual(inner["hit_pct"], 50)
        self.assertEqual(sender["skipped"], 992)
        with self.assertRaises(ValueError):
            plot.diagnostics(rows, rx + rx, tx)
        rx[0]["recv"] = "300000"
        with self.assertRaises(ValueError):
            plot.diagnostics(rows, rx, tx)
