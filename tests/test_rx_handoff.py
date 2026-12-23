"""V11 只修改临时副本。在完整构造链的非插桩和插桩版本上都要能正确拼接。"""

import ctypes
import errno
import importlib
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import mechanism_rx
import mechanism_tx
import path_buffers
import path_probe
import path_v7
import rx_handoff
import zmq_variants


class HandoffGeneratorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.src = Path(tmp.name) / "src"
        self.src.mkdir()
        files = {
            *mechanism_rx.edits(),
            *rx_handoff.edits(),
            "pipe.hpp",
            "session_base.hpp",
            "session_base.cpp",
            "epoll.cpp",
            "stream_engine_base.hpp",
            "stream_engine_base.cpp",
            "decoder_allocators.hpp",
            "decoder_allocators.cpp",
            "v2_decoder.cpp",
            "msg.cpp",
            "dist.cpp",
        }
        for name in files:
            shutil.copyfile(zmq_variants.ORIGIN / name, self.src / name)
        zmq_variants.generate(self.src.parent)
        mechanism_rx.apply(self.src)
        mechanism_tx.apply(self.src)
        path_v7.patch(self.src)
        path_buffers.patch(self.src)
        path_probe.notify(self.src)

    def test_preserves_readiness_state_and_original_fallback(self):
        rx_handoff.apply(self.src)
        fq = (self.src / "fq.cpp").read_text()
        empty = fq.index("if (qr_single && !_pipes[_current]->qp_ready ())")
        end = fq.index("break;", empty)
        self.assertLess(end, fq.index("const bool fetched"))
        self.assertLess(end, fq.index("_active--", empty))
        self.assertIn("_pipes.size () == 1 && !_more", fq[:empty])
        self.assertIn("qt_data_active ()", fq[:empty])
        socket = (self.src / "socket_base.cpp").read_text()
        self.assertIn("!_rcvmore && !_qr.fd", socket)
        self.assertIn("!rx_watch && (flags_ & ZMQ_DONTWAIT)", socket)
        self.assertIn("if (_ticks > 0) --_ticks;", socket)
        self.assertIn("_qr.gap + 1 < _qr.every", socket)
        self.assertEqual(socket.count("qr_fetch ();"), 2)
        self.assertIn("if (++_ticks == inbound_poll_rate)", socket)
        self.assertIn("_r = _c.cas (&_queue.front (), NULL)", (self.src / "ypipe.hpp").read_text())

    def test_works_after_trace_without_editing_trace(self):
        path_probe.patch(self.src)
        before = (self.src / "session_base.cpp").read_bytes()
        rx_handoff.apply(self.src)
        self.assertEqual((self.src / "session_base.cpp").read_bytes(), before)
        with self.assertRaises(ValueError):
            rx_handoff.apply(self.src)

    def test_refuses_origin_links_and_drift_before_writing(self):
        with self.assertRaises(ValueError):
            rx_handoff.apply(zmq_variants.ORIGIN)
        p = self.src / "fq.cpp"
        backup = p.rename(self.src / "copy.cpp")
        original = (self.src / "socket_base.cpp").read_bytes()
        for link in (p.symlink_to, p.hardlink_to):
            link(backup)
            with self.assertRaises(ValueError):
                rx_handoff.apply(self.src)
            p.unlink()
        p.write_text("different")
        with self.assertRaises(ValueError):
            rx_handoff.apply(self.src)
        self.assertEqual((self.src / "socket_base.cpp").read_bytes(), original)
        self.assertFalse((self.src / "qr11.hpp").exists())


def exercise_controls(lib, every):
    """独立于 V12、排除性能计时，用真实 TCP 检查消费者切换模式的边界。"""
    z = importlib.import_module("check-mechanism-rx")
    fd_option, events, dontwait = 14, 15, 1
    for case in ("fd_ready", "fd_empty", "shutdown_empty", "shutdown_stream"):
        p = z.Peer(lib, z.XPUB)
        s = z.Peer(lib, z.SUB)
        try:
            p.option(z.NODROP, 1)
            z.check(not p.z.zmq_bind(p.sock, b"tcp://127.0.0.1:*"), "监听失败")
            ep = p.get(z.LAST_ENDPOINT, ctypes.create_string_buffer(256))
            s.subscribe()
            z.check(not s.z.zmq_connect(s.sock, ep), "连接失败")
            z.check(p.read() == b"\x01", "未完成订阅")
            p.send(b"first")
            z.check(s.read() == b"first", "首帧错误")
            for _ in range(every + 1):
                z.check(
                    s.z.zmq_recv(s.sock, s.buf, len(s.buf), dontwait) == -1
                    and s.z.zmq_errno() == errno.EAGAIN,
                    "空轮询看到额外消息",
                )
            if case.startswith("fd_"):
                # 未经过 zmq_poll。测试消息在 ZMQ_FD 查询之前/之后发出。
                if case == "fd_ready":
                    p.send(b"only")
                    time.sleep(0.01)
                fd = s.get(fd_option, z.I())
                if case == "fd_empty":
                    p.send(b"only")
                    # 先等边沿，排除查询 EVENTS 顺带开启通知导致的假通过。
                    z.check(select.select([fd], [], [], 2)[0], "首次查询 FD 没有恢复通知")
                deadline = time.monotonic() + 2
                while not s.get(events, z.I()) & 1:
                    remaining = deadline - time.monotonic()
                    z.check(
                        remaining > 0 and select.select([fd], [], [], remaining)[0],
                        "直接切换 FD 没有被唤醒",
                    )
                z.check(s.read() == b"only", "直接切换后单帧丢失")
                continue

            if case == "shutdown_stream":
                for i in range(256):
                    p.send(i.to_bytes(4, "little"))
                # 确认第一帧已在接收端，测试有数据时命令仍能被处理。
                deadline = time.monotonic() + 2
                while not s.get(events, z.I()) & 1:
                    z.check(time.monotonic() < deadline, "未收到待关闭的数据")
            z.check(not s.z.zmq_ctx_shutdown(s.ctx), "无法关闭 context")
            received = 0
            # 新到的 stop 命令至多等一个空转预算和一个普通 100 次预算。
            for _ in range(every + 100):
                rc = s.z.zmq_recv(s.sock, s.buf, len(s.buf), dontwait)
                if rc < 0:
                    if s.z.zmq_errno() == z.ETERM:
                        break
                    z.check(s.z.zmq_errno() == errno.EAGAIN, "关停收到未知错误")
                    continue
                z.check(
                    case == "shutdown_stream"
                    and rc == 4
                    and s.buf[:rc] == received.to_bytes(4, "little"),
                    "停机前乱序",
                )
                received += 1
            else:
                raise AssertionError("控制检查超出轮询预算")
        finally:
            s.close()
            p.close()


class HandoffControlsTest(unittest.TestCase):
    @unittest.skipUnless(os.getenv("QR_HANDOFF_LIB"), "需要 V11 实验版 libzmq")
    def test_first_fd_and_pending_stop(self):
        lib = Path(os.environ["QR_HANDOFF_LIB"]).resolve(strict=True)
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("QR_", "QP_", "QZ_", "QT_", "QM_RX_"))
        }
        with tempfile.TemporaryDirectory() as d:
            for every in (1, 8, 32, 128):
                with self.subTest(every=every):
                    log = Path(d) / f"qr-{every}.json"
                    subprocess.run(
                        [sys.executable, "-B", __file__, "--exercise", lib, str(every)],
                        env=dict(env, QZ_ROLE="iso", QR_EVERY=str(every), QR_LOG=str(log)),
                        check=True,
                        timeout=12,
                    )
                    counts = json.loads(log.read_text())
                    self.assertEqual(counts["every"], every)
                    self.assertEqual(counts["fd"], 2)
                    self.assertGreater(counts["empty"], 0)
                    self.assertEqual(counts["max_skipped"], every - 1)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--exercise"]:
        exercise_controls(sys.argv[2], int(sys.argv[3]))
    else:
        unittest.main()
