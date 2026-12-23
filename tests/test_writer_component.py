"""Writer 统计、归档保护和调用栈测试。"""

from pathlib import Path
import sys, tempfile, unittest
from xml.etree import ElementTree
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import writer_analysis as metrics
from writer_profile import collapse
from writer_plot import flame, preview


class WriterTests(unittest.TestCase):
    def test_quantiles(self):
        x = np.arange(1, 1001, dtype=np.int64) * 1000
        q = metrics.stats(x)
        self.assertEqual(
            [q[k] for k in ("mean", "p50", "p95", "p99", "p999", "max")],
            [500.5, 500, 950, 990, 999, 1000],
        )
        self.assertEqual(sum(q["counts"]), len(x))
        self.assertEqual(metrics.stats(np.zeros(10, dtype=np.int64))["max"], 0)
        with self.assertRaises(ValueError):
            metrics.stats(-x)

    def test_corrupt_archive(self):
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            (d / "stats.json").write_text("{}")
            (d / "stats.sha256").write_text("tampered")
            with self.assertRaises(ValueError):
                metrics.archive(d, True)

    def test_corrupt_trace(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "times.zst"
            file.write_bytes(bytes(16))
            with self.assertRaises(ValueError):
                metrics.read_times(file, 1)

    def test_stack_order(self):
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            (d / "perf.report").write_text("# Total Lost Samples: 0")
            (d / "perf.script").write_text(
                "writer 1 cycles:u:\n   111 [unknown] (/lib/libzstd.so)\n   abc qbook::ParquetWriter::Flush(int)+0x12 (/tmp/a)\n\n"
            )
            result = collapse(d)
            self.assertEqual(result["samples"], 1)
            self.assertEqual(result["inclusive_and_leaf"]["flush"], 1)
            self.assertEqual(result["inclusive_and_leaf"]["zstd_leaf"], 1)
            self.assertTrue(
                (d / "stacks.folded")
                .read_text()
                .startswith("qbook::ParquetWriter::Flush(int);")
            )
            flame(d)
            ElementTree.parse(d / "flame.svg")

    def test_missing_stack_keeps_ip(self):
        with tempfile.TemporaryDirectory() as folder:
            d = Path(folder)
            (d / "perf.report").write_text("# Total Lost Samples: 0")
            (d / "perf.script").write_text(
                "writer 1 12.0: 2 cycles:u: \n\nwriter 1 12.1: 2 cycles:u: \n   112 main (/app)\n\n"
            )
            (d / "perf.ip").write_text(
                "12.0: 111 malloc (/lib/libc.so.6)\n12.1: 112 main (/app)\n"
            )
            result = collapse(d)
            self.assertEqual(result["ip_only"], 1)
            self.assertEqual(result["samples"], 2)
            self.assertEqual(result["leaf_symbols"]["malloc"], 1)
            (d / "perf.ip").write_text("12.0: 111 malloc (/lib/libc.so.6)\n")
            with self.assertRaises(ValueError):
                collapse(d)

    def test_preview(self):
        ElementTree.fromstring(
            preview(dict(trial="x", status="VALID", added=100000, with_close=90000))
        )


if __name__ == "__main__":
    unittest.main()
