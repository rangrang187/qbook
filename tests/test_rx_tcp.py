"""V12 生成器边界。真实的停机、多连接、背压检查由接收集成测试负责。"""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import mechanism_rx
import mechanism_tx
import path_buffers
import path_probe
import path_v7
import rx_tcp
import zmq_variants


class ReceiveTcpPatching(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.src = Path(work.name) / "src"
        self.src.mkdir()
        names = set(mechanism_rx.edits()) | {
            "epoll.cpp",
            "msg.cpp",
            "dist.cpp",
            "session_base.cpp",
            "session_base.hpp",
            "pipe.hpp",
            "decoder_allocators.hpp",
            "decoder_allocators.cpp",
            "v2_decoder.cpp",
            "stream_engine_base.cpp",
            "stream_engine_base.hpp",
        }
        for name in names:
            shutil.copyfile(zmq_variants.ORIGIN / name, self.src / name)
        zmq_variants.generate(self.src.parent)
        mechanism_rx.apply(self.src)
        mechanism_tx.apply(self.src)
        path_v7.patch(self.src)
        path_buffers.patch(self.src)
        path_probe.notify(self.src)

    def test_probe_and_patch_order_produce_identical_sources(self):
        # 同一条业务消息无论是否由试读发现，都必须继续走原探针。
        other = self.src.parent / "copy" / "src"
        shutil.copytree(self.src, other)
        path_probe.patch(self.src)
        rx_tcp.apply(self.src)
        rx_tcp.apply(other)
        path_probe.patch(other)
        for name in ("epoll.cpp", "stream_engine_base.cpp", "q12.hpp"):
            self.assertEqual((self.src / name).read_bytes(), (other / name).read_bytes())
        engine = (other / "stream_engine_base.cpp").read_text()
        points = [
            "// Q12_READ_BEGIN",
            "rc = read (_inpos, bufsize);",
            "// Q12_READ_DONE",
            "_insize = static_cast<size_t> (rc);",
            "qp_trace::T().Read();",
            "_decoder->resize_buffer (_insize);",
        ]
        self.assertTrue(all(engine.count(p) == 1 for p in points))
        indices = [engine.index(p) for p in points]
        self.assertEqual(indices, sorted(indices))

    def test_refuse_links_drift_and_production_sources(self):
        with self.assertRaises(ValueError):
            rx_tcp.apply(zmq_variants.ORIGIN)
        engine = self.src / "stream_engine_base.cpp"
        other = self.src.parent / "linked.cpp"
        engine.rename(other)
        original = (self.src / "epoll.cpp").read_bytes()
        for link in (engine.symlink_to, engine.hardlink_to):
            link(other)
            with self.assertRaises(ValueError):
                rx_tcp.apply(self.src)
            engine.unlink()
        engine.write_text(other.read_text().replace("read (_inpos, bufsize)", "broken"))
        with self.assertRaises(ValueError):
            rx_tcp.apply(self.src)
        self.assertEqual((self.src / "epoll.cpp").read_bytes(), original)
        self.assertFalse((self.src / "q12.hpp").exists())
