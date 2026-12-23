import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from variant_cpu import Observer, ROLES, placement, summarize_variant


class VariantCpuTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.pins = dict(zip(ROLES, [0, 1, 2, 3]))

    def test_sibling_changes_only_feed(self):
        with patch("os.sched_getaffinity", return_value={0, 1, 2, 3, 4}), \
             patch.object(Path, "read_text", side_effect=["0,4", "1", "2", "3", "0,4"] * 2):
            split = placement("split")
            sibling = placement("sibling")
        self.assertEqual(split, dict(pub=1, pub_io=2, sub_io=0, feed=3))
        self.assertEqual(sibling, dict(split, feed=4))

    def test_refuse_unsupported_topologies(self):
        with patch("os.sched_getaffinity", return_value={0, 1, 2, 3}), \
             patch.object(Path, "read_text", side_effect=["0", "1", "2", "3", "0,1"] * 2):
            with self.assertRaises(RuntimeError):
                placement("sibling")
        with patch("os.sched_getaffinity", return_value={0, 1}), \
             patch.object(Path, "read_text", return_value="0,1"):
            with self.assertRaises(RuntimeError):
                placement("split")

    def test_bind_once_after_generator_started(self):
        with patch("variant_cpu.placement", return_value=self.pins):
            observer = Observer("split")
        for i, role in enumerate((*ROLES, "book", "writer"), start=10):
            task = self.folder / str(i)
            task.mkdir()
            (task / "schedstat").write_text("99 33 44")
            (task / "sched").write_text("se.nr_migrations : 6\n")
            observer.tasks[role] = task
        with patch("transport_cpu.Sampler.sample"), patch("os.sched_setaffinity") as setter, \
             patch("os.sched_getaffinity", side_effect=lambda tid: {tid - 10}):
            observer.sample(self.folder, None, None)
            setter.assert_not_called()
            (self.folder / "origin").touch()
            for _ in range(2):
                observer.sample(self.folder, None, None)
        self.assertEqual(setter.call_args_list, [call(i + 10, {i}) for i in range(4)])
        self.assertEqual(len(observer.scheduling), 8)
        self.assertEqual(observer.scheduling[0][-2:], (33, 6))

    def test_free_native_no_io_or_affinity_calls(self):
        observer = Observer("free")
        observer.tasks = {"pub": self.folder / "100", "feed": self.folder / "200"}
        with patch("transport_cpu.Sampler.sample"), patch("os.sched_setaffinity") as setter, \
             patch("os.sched_getaffinity", return_value={0, 1}):
            observer.sample(self.folder, None, None)
            setter.assert_not_called()
        observer.save(self.folder)
        data = summarize_variant(self.folder, 0, 10**18, "free")
        self.assertEqual(data["affinity_ok"], 1)
        self.assertEqual(data["pub_io_cpu"], "")
        self.assertEqual(data["sub_io_migrations_s"], "")

    def archive(self, drift=False):
        with patch("variant_cpu.placement", return_value=self.pins):
            observer = Observer("split")
        for i, (role, pin) in enumerate(self.pins.items()):
            for t, counter in enumerate((0, 50, 51, 56, 100)):
                cpu = 0 if drift and role == "feed" and t == 2 else pin
                observer.scheduling.append((role, 10+i, t * 10**9, "split",
                                            pin, cpu, counter * 10**6, counter * 2))
        observer.save(self.folder)

    def test_uses_only_window_for_rates_but_checks_affinity_bounds(self):
        self.archive()
        data = summarize_variant(self.folder, 10**9, 4 * 10**9, "split")
        self.assertEqual(data["affinity_ok"], 1)
        self.assertEqual(data["feed_rq_ms_s"], 3)
        self.assertEqual(data["feed_migrations_s"], 6)
        self.assertEqual(data["pub_pin_cpu"], 0)
        for lo, hi in [(0, 4), (1, 5)]:
            data = summarize_variant(self.folder, lo * 10**9, hi * 10**9, "split")
            self.assertEqual(data["affinity_ok"], 0)

    def test_mask_changed_within_window(self):
        self.archive(drift=True)
        data = summarize_variant(self.folder, 10**9, 4 * 10**9, "split")
        self.assertEqual(data["affinity_ok"], 0)
