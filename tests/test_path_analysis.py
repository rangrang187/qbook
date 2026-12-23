"""不需要启动服务的窗口、分段、比较和归档校验。"""

import importlib
from pathlib import Path
import sys
import tempfile
import unittest
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import path_analysis as pa
import path_probe
from latency_analysis import stats


class PathAnalysis(unittest.TestCase):
    def test_exact_ranks_and_detect_tamper(self):
        x = np.r_[np.arange(1, 10000), 1000001].astype(np.int64)
        s = stats(x)
        pa.recheck(x[::-1], s)
        s["p9999"] = s["max"]
        with self.assertRaises(ValueError):
            pa.recheck(x, s)

    def test_compare_within_size_and_repeat(self):
        def row(variant, x, rep=1, burst=0, status="OK"):
            return dict(
                phase="screen",
                rate=100000,
                rep=rep,
                trial=variant + str(rep),
                n=400000,
                burst=burst,
                variant=variant,
                mean_us=x,
                status=status,
            )

        rows = [
            row("A", 10),
            row("D8", 8),
            row("A", 100, burst=100),
            row("D8", 4, rep=2, status="OFF_TARGET"),
        ]
        summary, pairs = pa.aggregate(rows)
        d = next(x for x in summary if x["variant"] == "D8")
        self.assertEqual((d["runs"], d["ok"], d["mean_us"]), (2, 1, 8))
        self.assertEqual(len(pairs), 1)
        self.assertAlmostEqual(pairs[0]["mean_us_change_pct"], -20)
        with self.assertRaises(ValueError):
            pa.aggregate(rows + rows[:1])

    def test_profiles(self):
        self.assertEqual(pa.run.options("D8+T8", "burst")["EVERY"], "8")
        self.assertEqual(pa.run.options("C12", "screen")["WAIT_US"], "12")
        for bad in ("A+D8", "D8+B", "P+L", "C2+C12"):
            with self.assertRaises(ValueError):
                pa.run.options(bad, "screen")

    def test_trace_overlap_order_and_identity(self):
        with tempfile.TemporaryDirectory() as root:
            d = Path(root)
            # 10 万条初始建簿，随后一条预热、两条测量、一条保护。
            row = dict(rate=1, warm=1, n=2, seconds=2, guard=1, trial="tiny")
            seq = np.arange(1, 100005, dtype=np.int64)
            start = seq * 1000

            def put(name, *fields):
                blank = [np.zeros_like(start)] * (5 - len(fields))
                np.column_stack([seq, *fields, *blank]).astype("<i8").tofile(
                    d / f"trace-{name}.bin"
                )

            put("app", start + 10, start + 20, start + 30, start + 40, start + 95)
            put("tx", start + 55, seq * 83, start + 60, start + 195)
            put("rx", start + 90, start + 97, start + 100)
            np.column_stack([start[-4:], start[-4:] + 110]).astype("<i8").tofile(d / "send.bin")
            (start[-4:] + [350, 150, 200, 350]).astype("<i8").tofile(d / "t2.bin")
            rows = path_probe.summarize(d, row)
            self.assertAlmostEqual(sum(r["mean_us"] for r in rows if r["additive"]), 0.175)
            self.assertEqual(
                next(r["mean_us"] for r in rows if r["stage"] == "post_write_lower"), 0
            )
            self.assertEqual(
                next(r["slow_mean_us"] for r in rows if r["stage"] == "total"), 0.2
            )
            seq[-1] -= 1
            put("tx", start + 55, seq * 83, start + 60, start + 195)
            with self.assertRaises(ValueError):
                path_probe.summarize(d, row)


if __name__ == "__main__":
    unittest.main()
