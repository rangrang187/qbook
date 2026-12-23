"""验证接收端对照实验的配对、拒绝条件与计时归属。"""

import importlib
import itertools
import sys
from pathlib import Path
import unittest
import tempfile
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import rx_decision as rd
import rx_results as rr
import rx_probe
import rx_audit

run = importlib.import_module("run-receive")


class ReceiveComparison(unittest.TestCase):
    def test_budget_and_rotation(self):
        self.assertEqual(run.budgets("C32+T4"), (32, 4, 0))
        self.assertEqual(run.budgets("B+F1"), (1, 0, 1))
        for bad in ["B+C32", "D128+T4", "T1+T4", "T4+F1", "C32+B+T4"]:
            with self.assertRaises(ValueError):
                run.budgets(bad)
        names = ["D128", "C8", "T1", "C8+T1"]
        order = [run.sequence("confirm", names, i, 0) for i in range(1, 5)]
        for column in zip(*order):
            self.assertEqual(set(column), set(names))
        self.assertCountEqual(
            [x for group in order for x in itertools.pairwise(group)],
            itertools.permutations(names, 2),
        )

    @staticmethod
    def row(phase, rep, name, x):
        return dict(
            phase=phase,
            burst=0,
            variant=name,
            rep=rep,
            status="OK",
            n=20000,
            trial=f"{phase}/{rep}/{name}",
            over1ms_n=0,
            total_cpu=515,
            **{k: x for k in rd.METRICS},
        )

    def test_noise_and_repeated_blocks(self):
        rows = [
            self.row("aa", i, v, x) for i in range(1, 4) for v, x in [("D128", 100), ("AA", 102)]
        ]
        for i in range(1, 5):
            rows.extend(
                self.row("confirm", i, v, x)
                for v, x in [("D128", 100), ("B", 88), ("T1", 97), ("B+T1", 84)]
            )
        a = rd.contrasts(rows)
        self.assertEqual(len(a), 8)
        self.assertEqual(a[0]["interaction_us"], -1)
        self.assertAlmostEqual(rd.noise(rows)[0]["threshold_pct"], 2)
        self.assertEqual(rd.decisions(rows, run.CFG)[0]["verdict"], "improved")
        one = self.row("aa", 1, "D128", 10)
        with self.assertRaises(ValueError):
            rr.aggregate([one, one])

    def test_invalid_and_burst_do_not_pair(self):
        r = [self.row("screen", 1, v, x) for v, x in [("D128", 10), ("B", 20), ("T4", 1)]]
        r[-1]["status"] = "OFF_TARGET"
        r[1]["burst"] = 100
        summary, pairs = rr.aggregate(r)
        self.assertEqual(pairs, [])
        self.assertEqual(summary[-1]["ok"], 0)

    def test_pool_and_locator_isolation(self):
        self.assertEqual(run.budgets("Pool2"), run.budgets("C128+T1"))
        with self.assertRaises(ValueError):
            run.sequence("confirm", ["D128", "Pool2", "T1", "Pool2+T1"], 1, 0)
        rows = [
            self.row("parts", 1, "D128", 55),
            self.row("parts", 4, "D128", 44),
            self.row("parts", 4, "T1", 40),
            self.row("pool", 1, "C128+T1", 30),
            self.row("pool", 1, "Pool2", 33),
        ]
        summary, pairs = rr.aggregate(rows)
        self.assertEqual(
            [r["phase"] for r in summary], ["locator", "parts", "parts", "pool", "pool"]
        )
        self.assertEqual([r["reference"] for r in pairs], ["D128", "C128+T1"])
        self.assertAlmostEqual(pairs[1]["mean_us_pct"], 10)

    def test_perf_thread_alignment(self):
        counters = [
            dict(role=name, tid=str(i), samples="7") for i, name in enumerate(rx_audit.ROLES, 1)
        ]
        leaves = [dict(r, total="7", samples=str(n)) for r in counters for n in (3, 4)]
        rx_audit.verify_perf(counters, leaves)
        leaves[0]["samples"] = "4"
        leaves[3]["samples"] = "3"
        with self.assertRaises(ValueError):
            rx_audit.verify_perf(counters, leaves)

    def test_same_slow_messages_and_non_overlapping_means(self):
        rows = [self.row("burst", i, "D128", 1) for i in (1, 2)]
        d = [
            dict(
                trial=r["trial"],
                slow_n="20",
                late_send_slow_mean_us=0.5 + i,
                transport_slow_mean_us=0.7,
                market_slow_mean_us=0.8,
                total_slow_mean_us=2 + i,
            )
            for i, r in enumerate(rows)
        ]
        (result,) = list(rd.burst_tail(rows, d))
        self.assertEqual(result["n"], 40)
        self.assertEqual(result["total_us"], 2.5)
        self.assertEqual(result["before_send_pct"], 40)
        d[0]["total_slow_mean_us"] = 12
        with self.assertRaises(ValueError):
            list(rd.burst_tail(rows, d))

    def test_probe_overlap_and_order(self):
        # 同一读返回两帧，读开始早于第二帧写入，不能把写和读相加。
        n = 100000 + 20000
        with tempfile.TemporaryDirectory() as root:
            d = Path(root)
            t = (np.arange(n) // 2) * 1000 + 1000
            seq = np.arange(1, n + 1)
            zero = np.zeros(n, dtype=np.int64)

            def trace(name, *cols):
                np.column_stack([seq, *cols, *([zero] * (5 - len(cols)))]).astype("<i8").tofile(
                    d / ("trace-" + name + ".bin")
                )

            trace("rx", t + 200, t + 210, np.where(seq % 2 == 0, t + 220, 0))
            trace("feed", t + 240)
            trace("block", t + 30, t + 10, zero + 1, zero + 102, t + 200)
            trace("tx", t + 1, seq * 51, t + np.where(seq % 2 == 0, 100, 20), t + 250, zero + 51)
            np.column_stack([t[100000:], t[100000:] + 10]).tofile(d / "send.bin")
            (t[100000:] + 260).tofile(d / "t2.bin")
            obj = {
                "row": dict(
                    trial="test",
                    n=n - 100000,
                    verified=n,
                    warm=0,
                    rate=100000,
                    attempt=0,
                    drain=0,
                    burst=100,
                )
            }
            rx_probe.summarize(d, obj)
            self.assertEqual(obj["reads"][0]["frames_per_read"], 2)
            self.assertEqual(obj["reads"][0]["overlap_pct"], 100)
            self.assertEqual(obj["reads"][0]["epoll_before_write_pct"], 100)
            self.assertEqual(obj["reads"][0]["reads_per_burst"], 50)
            trace("feed", t + 100)
            with self.assertRaises(ValueError):
                rx_probe.summarize(d, obj)


if __name__ == "__main__":
    unittest.main()
