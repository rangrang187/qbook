"""验证实验生成器拒绝污染固定依赖，并在临时目录核对轮询和发布策略。"""

import csv
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from zmq_variants import ORIGIN, generate


class ZmqVariantTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.src = self.work / "src"
        self.src.mkdir()
        for name in ("epoll.cpp", "stream_engine_base.cpp"):
            shutil.copyfile(ORIGIN / name, self.src / name)

    def test_refuse_original_and_changed_sources(self):
        with self.assertRaises(ValueError):
            generate(ORIGIN.parent)
        (self.src / "stream_engine_base.cpp").write_text("drift")
        with self.assertRaises(ValueError):
            generate(self.work)
        self.assertEqual(
            (self.src / "epoll.cpp").read_bytes(), (ORIGIN / "epoll.cpp").read_bytes()
        )
        self.assertFalse((self.src / "qz_policy.hpp").exists())

    def test_reject_link_and_rerun(self):
        path = self.src / "epoll.cpp"
        backup = path.rename(self.src / "backup")
        path.hardlink_to(backup)
        with self.assertRaises(ValueError):
            generate(self.work)
        path.unlink()
        backup.rename(path)
        generate(self.work)
        with self.assertRaises(ValueError):
            generate(self.work)

    @unittest.skipUnless(
        shutil.which("g++") and sys.platform.startswith("linux"), "Linux g++"
    )
    def test_backpressure_does_not_count_retries(self):
        # 复用生成出的真实两段提交代码。模拟首次 push 被拒、两次重试被拒后成功。
        generate(self.work)
        stream = (self.src / "stream_engine_base.cpp").read_text()
        initial = stream.split("    const bool qz_data =", 1)[1].split(
            "int zmq::stream_engine_base_t::pull_msg_from_session", 1
        )[0]
        (self.src / "session_base.hpp").write_text("""
        #include <cstddef>
        #include <cerrno>
        namespace zmq {
        struct msg_t {
            enum { more=1, command=2, credential=32, routing_id=64 };
            int flags() {return 0;}
        };
        struct session_base_t {
            int attempts=0, calls=0;
            void flush() {++calls;}
            int push_msg(msg_t*) {
                if (++attempts > 3) return 0;
                errno=EAGAIN;
                return -1;
            }
        };
        struct stream_engine_base_t {
            session_base_t *_session;
            size_t _insize=200;
            int decode_and_push(msg_t*);
            int push_one_then_decode_and_push(msg_t*);
            int (stream_engine_base_t::*_process_msg)(msg_t*)=&stream_engine_base_t::decode_and_push;
        };
        }
        """)
        (self.src / "retry.cpp").write_text(
            """
        #include "qz_delivery.hpp"
        #include <cassert>
        int zmq::stream_engine_base_t::decode_and_push(msg_t *msg_) {
            const bool qz_data ="""
            + initial
            + """
        int main() {
            qz::local().delivery=8;
            qz::local().complete=7;
            zmq::session_base_t session;
            zmq::stream_engine_base_t io{&session};
            zmq::msg_t msg;
            for (int i=0; i<3; ++i) {
                assert((io.*io._process_msg)(&msg)==-1);
                assert(qz::local().complete==7 && session.calls==0);
            }
            assert((io.*io._process_msg)(&msg)==0);
            assert(qz::local().complete==8 && session.calls==1);
            assert(io._process_msg==&zmq::stream_engine_base_t::decode_and_push);
        }
        """
        )
        program = self.work / "retry"
        subprocess.run(
            ["g++", "-std=c++17", str(self.src / "retry.cpp"), "-o", str(program)],
            check=True,
        )
        subprocess.run([program], cwd=self.work, check=True)

    @unittest.skipUnless(
        shutil.which("g++") and sys.platform.startswith("linux"), "Linux g++"
    )
    def test_target_thread_and_delivery(self):
        # 独立验证策略接口。实际 TCP、握手和停机由双进程实验另外验证。
        generate(self.work)
        (self.src / "session_base.hpp").write_text("""
        #include <cstdlib>
        #include <cstring>
        #include <unistd.h>
        namespace zmq {
        struct session_base_t { unsigned calls=0; void flush() {++calls;} };
        struct msg_t {
            enum { more=1, command=2, credential=32, routing_id=64 };
            int bits=0;
            int flags() {return bits;}
        };
        }
        """)
        (self.src / "check.cpp").write_text("""
        #include "qz_policy.hpp"
        #include <cassert>
        int main(int argc, char **argv) {
            assert(!prctl(PR_SET_NAME, argv[1]));
            qz::policy_t p;
            assert(p.poll() == !!atoi(argv[2]));
            p.after(1);
            assert(p.poll() == !!atoi(argv[3]));
            zmq::msg_t msg;
            for(int f : {1,2,32,64}) {
                msg.bits=f;
                assert(!qz::eligible(&msg));
            }
            msg.bits=0;
            zmq::session_base_t session;
            for (int batch=0; batch<2; ++batch) {
                qz::restart();
                for (int i=1; i<=24; ++i)
                    if (qz::eligible(&msg))
                        qz::deliver(&session, 24-i);
            }
            assert(session.calls == (unsigned)atoi(argv[4]));
        }
        """)
        program = self.work / "check"
        subprocess.run(
            ["g++", "-std=c++17", str(self.src / "check.cpp"), "-o", str(program)],
            check=True,
        )
        for i, (role, name, wait, us, batch, initial, active, early) in enumerate(
            (
                ("full", "ZMQbg/IO/0", "both", 0, "first", 0, 0, 0),
                ("pub", "ZMQbg/Reaper", "both", 0, "first", 0, 0, 0),
                ("full", "7/ZMQbg/IO/0", "sub", 0, "first", 1, 1, 2),
                ("iso", "ZMQbg/IO/0", "pub", 0, "eight", 0, 0, 4),
                ("pub", "ZMQbg/IO/0", "both", 500000, "eight", 0, 1, 0),
                ("iso", "ZMQbg/IO/0", "base", 0, "base", 0, 0, 0),
                ("", "ZMQbg/IO/0", "both", 0, "first", 0, 0, 0),
            )
        ):
            folder = self.work / str(i)
            folder.mkdir()
            env = dict(
                os.environ,
                QZ_ROLE=role,
                QZ_DIR=str(folder),
                QZ_WAIT=wait,
                QZ_SPIN_US=str(us),
                QZ_DELIVERY=batch,
            )
            subprocess.run(
                [program, name, str(initial), str(active), str(early)],
                env=env,
                check=True,
                cwd=folder,
            )
            if i in (0, 1, 6):
                self.assertFalse(list(folder.iterdir()))
            else:
                with (folder / f"{role}-counts.csv").open() as f:
                    (row,) = csv.DictReader(f)
                self.assertEqual(int(row["early_flush"]), early)
                self.assertGreater(int(row["tid"]), 0)
