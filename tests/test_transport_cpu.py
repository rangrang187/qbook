import csv
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from transport_cpu import Sampler, summarize


class TransportCpuTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def task(self, pid, tid, name):
        base = self.folder / str(pid) / "task" / str(tid)
        base.mkdir(parents=True)
        # libzmq 的 16 字节名字缓冲包含末尾的 NUL。
        (base / "comm").write_text(name[:15] + "\n")
        (base / "stat").write_text(f"{tid} ({name}) S " + "0 " * 10 + "15 2\n")
        (base / "status").write_text(
            "voluntary_ctxt_switches: 10\nnonvoluntary_ctxt_switches: 2\n"
        )

    def collect(self, feed_tid):
        (self.folder / "tid-feed").write_text(str(feed_tid))
        self.task(100, 100, "publisher")
        self.task(100, 101, "ZMQbg/IO/0")
        self.task(200, feed_tid, "feed")
        sampler = Sampler()
        with patch("transport_cpu.Path", return_value=self.folder):
            sampler.sample(self.folder, SimpleNamespace(pid=100), SimpleNamespace(pid=200))
        sampler.save(self.folder)
        with (self.folder / "cpu.csv").open() as f:
            return {row["role"]: row for row in csv.DictReader(f)}

    def test_ambiguous_io_threads_are_not_guessed(self):
        self.task(200, 201, "ZMQbg/IO/0")
        self.task(200, 202, "ZMQbg/IO/0")
        self.assertNotIn("sub_io", self.collect(200))

    def test_full_service_selects_only_prefixed_feed_io(self):
        self.task(200, 201, "ZMQbg/IO/0")
        self.task(200, 202, "7/ZMQbg/IO/0")
        self.task(200, 203, "7/ZMQbg/Reaper")
        rows = self.collect(210)
        self.assertEqual(rows["sub_io"]["tid"], "202")
        self.assertEqual(rows["sub_io"]["name"], "7/ZMQbg/IO/0")
        self.assertEqual(rows["pub_io"]["tid"], "101")
        self.assertEqual(rows["pub"]["ticks"], "17")

    def test_full_service_does_not_substitute_metrics_for_truncated_name(self):
        self.task(200, 201, "ZMQbg/IO/0")
        self.task(200, 202, "1234567/ZMQbg/IO/0")
        self.assertNotIn("sub_io", self.collect(210))

    def test_summary_uses_only_samples_inside_half_open_window(self):
        sampler = Sampler()
        for second, runtime in enumerate([0, 10, 15, 60, 150]):
            sampler.rows.append(("feed", 200, "feed", second * 10**9, runtime * 10**7,
                                 0, 100, second * 11, second * 3))
        sampler.save(self.folder)
        result = summarize(self.folder, 10**9, 4 * 10**9)
        self.assertEqual(result["feed_span_s"], 2)
        self.assertEqual(result["feed_cpu"], 25)
        self.assertEqual(result["feed_source"], "schedstat")
        self.assertEqual(result["feed_voluntary_s"], 11)
        self.assertEqual(result["feed_involuntary_s"], 3)
        self.assertEqual(result["spin_cpu"], "")

    def test_tick_fallback_and_missing_data(self):
        sampler = Sampler()
        for i in range(2):
            args = (i * 10**9, "", 7 + i * 20, 100, 0, 0)
            sampler.rows.append(("feed", 200, "feed", *args))
            sampler.rows.append(("pub_io", 101 + i, "ZMQbg/IO/0", *args))
        sampler.rows.append(("sub_io", 201, "ZMQbg/IO/0", *args))
        sampler.save(self.folder)
        result = summarize(self.folder, 0, 2 * 10**9)
        self.assertEqual(result["feed_cpu"], 20)
        self.assertEqual(result["feed_source"], "stat")
        self.assertEqual(result["pub_io_cpu"], "")
        self.assertEqual(result["sub_io_cpu"], "")
