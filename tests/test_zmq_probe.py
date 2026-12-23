import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from zmq_probe import patch, summarize


class ProbeTest(unittest.TestCase):
    def test_reject_project(self):
        with self.assertRaises(ValueError):
            patch(ROOT / "third_party/libzmq")

    def test_measured_edges(self):
        # 三条消息合并读取，其中首条提前交付；末一条单独读取。
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            a = np.zeros((100004, 4), dtype="<i8")
            a[:, 0] = np.arange(1, len(a) + 1)
            a[-4:, 2] = [5, 6, 7, 8]
            a[-4:, 3] = [0, 0, 10, 11]
            a.tofile(base / "qz-pub.bin")
            a[-4:, 1] = [12, 12, 12, 20]
            a[-4:, 2] = [13, 15, 16, 22]
            a[-4:, 3] = [14, 0, 17, 23]
            a.tofile(base / "qz-iso.bin")
            np.array([1, 1, 2, 2, 3, 3, 4, 4], dtype="<i8").tofile(base / "send.bin")
            np.array([15, 18, 19, 24], dtype="<i8").tofile(base / "t2.bin")
            result = summarize(base, 1, 4, 0, 1)
            self.assertEqual(result["read_n"], 2)
            self.assertEqual(result["flush_n"], 3)
            self.assertEqual(result["multi_frame_pct"], 75)
            self.assertEqual(result["multi_read_pct"], 50)
            self.assertAlmostEqual(result["decode_flush_us"], 0.00125)
            stages = [
                "send_pull",
                "pull_write",
                "write_read",
                "read_decode",
                "decode_flush",
                "flush_recv",
            ]
            self.assertAlmostEqual(sum(result[k + "_tail_us"] for k in stages), 0.020)
            self.assertAlmostEqual(sum(result[k + "_us"] for k in stages), 0.0165)
            for field, bad in [(3, 0), (0, 42), (1, 1)]:
                broken = a.copy()
                broken[-1, field] = bad
                broken.tofile(base / "qz-iso.bin")
                with self.assertRaises(ValueError):
                    summarize(base, 1, 4, 0, 1)
