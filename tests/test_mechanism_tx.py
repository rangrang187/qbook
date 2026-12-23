"""发送端延后 EPOLLOUT 生成器的边界测试，真实传输由独立 TCP 测试验证。"""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import mechanism_tx
import zmq_variants


class MechanismTxTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.src = Path(work.name) / "src"
        self.src.mkdir()
        for name in (
            "epoll.cpp",
            "pipe.hpp",
            "session_base.hpp",
            "stream_engine_base.hpp",
            "stream_engine_base.cpp",
        ):
            shutil.copyfile(zmq_variants.ORIGIN / name, self.src / name)
        zmq_variants.generate(self.src.parent)

    def snapshot(self):
        return {f.name: f.read_bytes() for f in self.src.iterdir()}

    def test_refuse_vendor_and_links(self):
        with self.assertRaises(ValueError):
            mechanism_tx.apply(zmq_variants.ORIGIN)
        original = self.src / "pipe.hpp"
        moved = original.rename(self.src / "orig")
        original.hardlink_to(moved)
        with self.assertRaises(ValueError):
            mechanism_tx.apply(self.src)
        original.unlink()
        original.symlink_to(moved)
        with self.assertRaises(ValueError):
            mechanism_tx.apply(self.src)

    def test_anchor_drift_does_not_partially_apply(self):
        engine = self.src / "stream_engine_base.cpp"
        for suffix in ("", "\n    _outsize -= nbytes;"):
            engine.write_text(
                zmq_variants.stream(
                    (zmq_variants.ORIGIN / engine.name).read_text()
                ).replace(
                    "_outsize -= nbytes;",
                    "" if not suffix else "_outsize -= nbytes;" + suffix,
                )
            )
            before = self.snapshot()
            with self.assertRaises(ValueError):
                mechanism_tx.apply(self.src)
            self.assertEqual(self.snapshot(), before)

    def test_idle_restart_and_fallback_paths(self):
        mechanism_tx.apply(self.src)
        engine = (self.src / "stream_engine_base.cpp").read_text()
        self.assertIn("qz::deliver", engine)
        self.assertIn("_options.type == ZMQ_XPUB", engine)
        self.assertIn("_session->qt_data_active ()", engine)
        self.assertIn("_session->qt_data_empty ()", engine)
        self.assertIn("if (drained && !_outsize)", engine)
        self.assertIn("else if (deferred)", engine)
        self.assertIn("if (check_empty) ++_qt_tx.unsafe;", engine)
        self.assertIn("if (errno == ECONNRESET)\n                    return;", engine)
        self.assertLess(
            engine.index("_outsize -= nbytes;"), engine.index("++_qt_tx.skipped;")
        )
        before = self.snapshot()
        with self.assertRaises(ValueError):
            mechanism_tx.apply(self.src)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
