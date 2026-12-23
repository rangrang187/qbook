"""V8/V9 生成器及消费者仍持有消息时的块重用测试。

设置 QP_ZMQ_CONFIG 为临时 libzmq 构建产出的 platform.hpp 所在目录，
可同时运行 C++ 生命周期检查，所有可执行文件随测试目录移除。
"""

import csv
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import mechanism_tx
import path_buffers
import zmq_variants

ORIGIN = zmq_variants.ORIGIN

LIFETIME = r"""
#include "precompiled.hpp"
#include "decoder_allocators.hpp"
#include <cassert>
#include <sys/prctl.h>

int main () {
    assert (!prctl (PR_SET_NAME, "ZMQbg/IO/0"));
    typedef zmq::shared_message_memory_allocator alloc;
    unsigned char *one, *two, *three, *four;
    unsigned char *h1, *h2, *h3, *h4;
    {
        alloc a (8192);
        one = a.allocate (); h1 = a.buffer (); *one = 1;
        assert (a.allocate () == one);
        a.inc_ref ();
        two = a.allocate (); h2 = a.buffer (); *two = 2;
        a.inc_ref ();
        assert (two != one && *one == 1);
        alloc::call_dec_ref (nullptr, h1);
        // 第一块已释放外部引用，第二块仍占用。只允许命中第一块。
        assert (a.allocate () == one);
        a.inc_ref ();
        three = a.allocate (); h3 = a.buffer (); *three = 3;
        a.inc_ref ();
        // 备用池和当前块均被借用，新分配不能覆盖任何进行中的消息。
        four = a.allocate (); h4 = a.buffer (); *four = 4;
        a.inc_ref ();
        assert (a.qp9.hits == 1 && a.qp9.fallback == 1 && a.qp9.allocs == 4);
    }
    // 外部引用的寿命长于 decoder。释放 allocator 后仍须保持数据完整。
    assert (*one == 1 && *two == 2 && *three == 3 && *four == 4);
    for (auto p : {h1, h2, h3, h4}) alloc::call_dec_ref (nullptr, p);
    assert (!prctl (PR_SET_NAME, "other/IO/0"));
    alloc other (8192);
    assert (!other.qp9.limit && !other.qp9.diag);
}
"""


class BuffersTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.src = self.work / "src"
        self.src.mkdir()
        for name in (
            "epoll.cpp",
            "pipe.hpp",
            "session_base.hpp",
            "stream_engine_base.hpp",
            "stream_engine_base.cpp",
            "decoder_allocators.hpp",
            "decoder_allocators.cpp",
            "v2_decoder.cpp",
        ):
            shutil.copyfile(ORIGIN / name, self.src / name)
        zmq_variants.generate(self.work)
        mechanism_tx.apply(self.src)

    def test_refuse_origin_links_and_anchor_drift(self):
        with self.assertRaises(ValueError):
            path_buffers.patch(ORIGIN)
        p = self.src / "v2_decoder.cpp"
        p.unlink()
        p.symlink_to(ORIGIN / p.name)
        with self.assertRaises(ValueError):
            path_buffers.patch(self.src)
        p.unlink()
        p.write_text("invalid anchor")
        with self.assertRaises(ValueError):
            path_buffers.patch(self.src)
        self.assertNotIn("qp_limit", (self.src / "qtx.hpp").read_text())

    def test_first_write_only_and_no_fake_drain(self):
        path_buffers.patch(self.src)
        engine = (self.src / "stream_engine_base.cpp").read_text()
        a = engine.index("if (normal && frames == _qt_tx.qp_limit")
        b = engine.index("break;", a)
        self.assertLess(engine.index("_outsize += n;"), a)
        self.assertNotIn("saw_empty =", engine[a:b])
        self.assertIn("drained = normal && saw_empty", engine[b:])
        self.assertIn("else if (deferred)", engine[b:])
        with self.assertRaises(ValueError):
            path_buffers.patch(self.src)

    @unittest.skipUnless(os.getenv("QP_ZMQ_CONFIG"), "需要构建的 platform.hpp")
    def test_cpp_refs_across_decoder_shutdown(self):
        path_buffers.patch(self.src)
        source = self.work / "lifetime.cpp"
        source.write_text(LIFETIME)
        exe = self.work / "lifetime"
        subprocess.run(
            [
                "c++",
                "-std=c++23",
                "-DZMQ_CUSTOM_PLATFORM_HPP",
                "-D_GNU_SOURCE",
                "-D_REENTRANT",
                "-D_THREAD_SAFE",
                "-I" + str(self.src),
                "-I" + str(ORIGIN),
                "-I" + str(ORIGIN.parent / "include"),
                "-I" + os.environ["QP_ZMQ_CONFIG"],
                source,
                self.src / "decoder_allocators.cpp",
                ORIGIN / "err.cpp",
                "-o",
                exe,
            ],
            check=True,
        )
        for diag in ("0", "1"):
            subprocess.run(
                [exe],
                check=True,
                env=dict(
                    os.environ,
                    QP_DIR=str(self.work),
                    QZ_ROLE="iso",
                    QP_V9="2",
                    QP_DIAG=diag,
                ),
            )
        with (self.work / "v9.csv").open() as f:
            records = list(csv.DictReader(f))
        self.assertEqual(len(records), 2)
        for row in records:
            self.assertEqual(
                [row[k] for k in ("calls", "hits", "reuse", "allocs", "fallback")],
                ["6", "1", "1", "4", "1"],
            )
        self.assertEqual(records[0]["elapsed_ns"], "0")
        self.assertGreater(int(records[1]["elapsed_ns"]), 0)


if __name__ == "__main__":
    unittest.main()
