"""固定发送端实验的配对、时钟口径和负向校验，不启动负载。"""

import importlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
a = importlib.import_module("audit-gate")
g = a.gate


class GateTests(unittest.TestCase):
    def test_environment_isolation(self):
        class Stop(Exception):
            pass

        def run(*args, child_env, **kwargs):
            pub = child_env("publish")
            sub = child_env("service")
            self.assertEqual(pub["LD_PRELOAD"], "/tmp/example/original/libzmq.so.5")
            self.assertEqual(sub["LD_PRELOAD"], "/tmp/example/rx/libzmq.so.5")
            self.assertFalse(
                any(k.startswith(("QP_", "QT_", "QR_", "QZ_", "QM_")) for k in pub)
            )
            self.assertNotIn("QT_TX", sub)
            self.assertEqual(sub["QT_TRY"], "1")
            self.assertEqual(sub["QR_EVERY"], "128")
            self.assertEqual(sub["QZ_WAIT"], "sub")
            self.assertEqual(sub["QV_WAIT"], "spin")
            raise Stop()

        with patch.dict(
            g.os.environ,
            dict(
                QT_TX="on",
                QP_V7="D",
                QZ_WAIT="both",
                QR_EVERY="1",
                QV_WAIT="spin",
                LD_PRELOAD="bad",
            ),
        ), patch.object(g.q.runner, "run", run):
            with self.assertRaises(Stop):
                g.run(
                    Path("/tmp/example"),
                    Path("normal-full-100000-1"),
                    "V3",
                    100000,
                    1,
                    dict(warm=1, seconds=6, guard=1),
                )

    def test_receiver_controls(self):
        plan = dict(warm=1, seconds=3, guard=1)
        self.assertEqual(
            g.rx.policy("Baseline", Path("."), 1000, plan),
            dict(QV_WAIT="block", QV_PATH="tcp"),
        )
        self.assertEqual(
            g.rx.policy("V1", Path("."), 1000, plan),
            dict(QV_WAIT="spin", QV_PATH="tcp"),
        )
        v = g.rx.policy("V2", Path("."), 1000, plan)
        self.assertEqual(v["QT_TRY"], "0")
        self.assertEqual(g.rx.policy("V3", Path("."), 1000, plan), dict(v, QT_TRY="1"))

    def test_separate_cpu(self):
        probe = g.Monitor(None, None)
        probe.hz = 100
        probe.checked = {123, 456}
        probe.ticks = [(0, 0, 0), (15 * 10**8, 75, 300), (2 * 10**9, 50, 400)]
        usage = probe.cpu(0, 2 * 10**9)
        self.assertEqual(
            (usage["sender_cpu"], usage["receiver_cpu"], usage["total_cpu"]),
            (50, 200, 250),
        )

    def test_order(self):
        names = [x[0] for x in a.expected()]
        self.assertEqual(len(set(names)), len(names))
        for order in g.ORDER:
            self.assertEqual(sorted(order), list("0123"))
        self.assertTrue(all(len(set(x)) == 4 for x in zip(*g.ORDER)))

    def test_omit_unmatched_pairs(self):
        def item(name, rep, delay, status):
            return dict(
                variant=name,
                rep=str(rep),
                phase="normal",
                rate="100000",
                seconds="6",
                burst="1",
                status=status,
                over1ms_n="0",
                n="600000",
                send_book_max_us="100",
                **dict.fromkeys(a.metrics, str(delay))
            )

        with tempfile.TemporaryDirectory() as work:
            out = Path(work)
            a.summarize(
                out,
                [
                    item("Baseline", 1, 16, "ok"),
                    item("V3", 1, 10, "ok"),
                    item("Baseline", 2, 8, "off_target"),
                    item("V3", 2, 10, "ok"),
                ],
            )
            (pair,) = a.read(out / "paired.csv")
            self.assertEqual(pair["rep"], "1")
            self.assertEqual(float(pair["mean_us_reduction_pct"]), 37.5)


if __name__ == "__main__":
    unittest.main()
