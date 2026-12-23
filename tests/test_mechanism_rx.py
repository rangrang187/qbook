"""检查临时生成器的作用域、原 CAS 后备路径和源文件保护。真实 TCP 见 check-mechanism-rx.py。"""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import mechanism_rx
from zmq_variants import ORIGIN


class RxGeneratorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = Path(tmp.name)
        for name in mechanism_rx.edits():
            shutil.copyfile(ORIGIN / name, self.src / name)
        (self.src / "qz_policy.hpp").touch()

    def test_options_and_budget_scope(self):
        mechanism_rx.apply(self.src)
        socket = (self.src / "socket_base.cpp").read_text()
        self.assertIn("options.type == ZMQ_SUB && !options.conflate", socket)
        self.assertIn("!(flags_ & ZMQ_DONTWAIT) && options.rcvtimeo != 0", socket)
        self.assertEqual(socket.count("qrx::current () = &rx_ticket"), 1)
        self.assertEqual(socket.count("qrx::delivered"), 3)
        self.assertIn(
            "_pipes.size () == 1 && !_more", (self.src / "fq.cpp").read_text()
        )
        self.assertIn(
            "_state != active || _conflate", (self.src / "pipe.cpp").read_text()
        )

    def test_original_cas_and_signal_still_follow_poll(self):
        mechanism_rx.apply(self.src)
        body = (self.src / "ypipe.hpp").read_text()
        cas = "_r = _c.cas (&_queue.front (), NULL);"
        self.assertEqual(body.count(cas), 1)
        self.assertLess(body.index("_c.qrx_load"), body.index(cas))
        self.assertIn("last < t->deadline", body)
        self.assertIn("memory_order_acquire", (self.src / "atomic_ptr.hpp").read_text())
        self.assertIn(
            "send_activate_read (_peer);", (self.src / "pipe.cpp").read_text()
        )
        mailbox = (self.src / "mailbox.cpp").read_text()
        self.assertLess(
            mailbox.index("_signaler.send ();"), mailbox.index("tx.signals")
        )

    def test_refuse_in_tree_drift_and_rerun(self):
        with self.assertRaises(ValueError):
            mechanism_rx.apply(ORIGIN)
        before = (self.src / "ypipe.hpp").read_bytes()
        path = self.src / "mailbox.cpp"
        path.write_text("different")
        with self.assertRaises(ValueError):
            mechanism_rx.apply(self.src)
        self.assertEqual((self.src / "ypipe.hpp").read_bytes(), before)
        self.assertFalse((self.src / "qrx.hpp").exists())
        shutil.copyfile(ORIGIN / path.name, path)
        mechanism_rx.apply(self.src)
        with self.assertRaises(ValueError):
            mechanism_rx.apply(self.src)

    def test_refuse_links(self):
        path = self.src / "ypipe.hpp"
        backup = path.rename(self.src / "backup")
        path.hardlink_to(backup)
        with self.assertRaises(ValueError):
            mechanism_rx.apply(self.src)
        path.unlink()
        path.symlink_to(backup)
        with self.assertRaises(ValueError):
            mechanism_rx.apply(self.src)
        self.assertEqual(backup.read_bytes(), (ORIGIN / path.name).read_bytes())


if __name__ == "__main__":
    unittest.main()
