"""仅给临时 libzmq 副本增加 SUB 单管道的有界读空等待与诊断。

QM_RX_US 限定一次阻塞 recv 的等待上限，实际等待从首次空读开始。
QM_RX_DIAG=1 时按成功收帧序号过滤 [WARM, WARM+N)，只配对触发
activate_read 的空读与发布。V0 的覆盖率用于选时长，V5 的 gaps 仅含
需退回通知的样本。诊断关闭时累计整个进程的接收、尝试和命中以核实开关。
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HEADER = r"""#pragma once
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <string>

namespace qrx {
typedef unsigned long long ns;
inline ns now () {
    timespec t;
    if (clock_gettime (CLOCK_MONOTONIC, &t)) std::abort ();
    return ns (t.tv_sec) * 1000000000ULL + t.tv_nsec;
}
inline ns number (const char *name, ns fallback=0) {
    const char *p = std::getenv (name);
    return p ? std::strtoull (p, NULL, 10) : fallback;
}
// 仅用于单行情 SUB。Feed 单写接收计数，I/O 线程写发布计数。
struct report {
    ns us, skip, limit;
    bool diag, enabled;
    std::string path;
    ns done = 0, recv = 0, spins = 0, hits = 0, wait_ns = 0;
    struct send_t {
        std::atomic<ns> activate{0}, signals{0}, gaps{0}, le5{0}, le12{0};
    } tx;
    report () : us(number ("QM_RX_US")), skip(number ("QM_RX_WARM")),
                limit(number ("QM_RX_N", ~ns(0))), diag(number ("QM_RX_DIAG") == 1),
                enabled(false) {
        const char *role = std::getenv ("QZ_ROLE");
        const char *root = std::getenv ("QZ_DIR");
        if (!role || !root || root[0] != '/' || us > 100
            || (std::strcmp(role,"iso") && std::strcmp(role,"full"))) return;
        path = std::string(root) + "/rx.csv";
        enabled = true;
    }
    bool count () const {
        return !diag || (done >= skip && done - skip < limit);
    }
    ~report () {
        if (!enabled) return;
        FILE *out = std::fopen (path.c_str (), "wx");
        if (!out) return;
        std::fprintf (out, "rx_us,diag,recv,spins,hits,activate,signals,gaps,le5,le12,wait_ns\n"
            "%llu,%d,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%llu,%llu\n",
            us, int(diag), recv, spins, hits, tx.activate.load (), tx.signals.load (),
            tx.gaps.load (), tx.le5.load (), tx.le12.load (), wait_ns);
        std::fclose (out);
    }
};
inline report &stats () {
    static report s;
    return s;
}
struct ticket {
    ns deadline;
    bool armed, hit;
};
inline ticket *&current () {
    static thread_local ticket *t = NULL;
    return t;
}
inline bool &notify () {
    static thread_local bool v = false;
    return v;
}
inline void delivered (bool sub, bool hit) {
    if (!sub) return;
    report &s = stats ();
    if (!s.enabled) return;
    if (s.count ()) {
        ++s.recv;
        if (hit) ++s.hits;
    }
    ++s.done;
}
// 仅诊断组发布空读时间。读端原 CAS 先成功时，写端在恢复发布指针前
// 取走它。若写端先发布，读端 CAS 不会置空，取消该样本。
inline void before_publish (std::atomic<ns> &empty_ns) {
    const ns begin = empty_ns.load (std::memory_order_acquire);
    if (!begin) return;
    const ns delta = now () - begin;
    empty_ns.store (0, std::memory_order_relaxed);
    report::send_t &out = stats ().tx;
    ++out.gaps;
    if (delta <= 5000) ++out.le5;
    if (delta <= 12000) ++out.le12;
    notify () = true;
}
}
"""


def edits():
    return {
        "atomic_ptr.hpp": [
            (
                "    //  Perform atomic 'exchange pointers' operation.",
                """
    T *qrx_load () const ZMQ_NOEXCEPT
    {
#if defined ZMQ_ATOMIC_PTR_CXX11
        return _ptr.load (std::memory_order_acquire);
#else
#error Qbook experimental reader requires C++11 atomics
#endif
    }
    //  Perform atomic 'exchange pointers' operation.""",
            ),
        ],
        "ypipe.hpp": [
            (
                '#include "atomic_ptr.hpp"',
                '#include "atomic_ptr.hpp"\n#include "qrx.hpp"',
            ),
            (
                "    atomic_ptr_t<T> _c;",
                """    atomic_ptr_t<T> _c;
    std::atomic<qrx::ns> _qrx_empty{0};""",
            ),
            (
                "            _c.set (_f);",
                """            qrx::before_publish (_qrx_empty);
            _c.set (_f);""",
            ),
            (
                "        _r = _c.cas (&_queue.front (), NULL);",
                """        qrx::ticket *t = qrx::current ();
        bool paired = false, saw_new = false;
        if (t && t->armed) {
            t->armed = false;
            if (_c.qrx_load () == &_queue.front ()) {
                qrx::report &s = qrx::stats ();
                const qrx::ns start = qrx::now ();
                paired = s.diag && s.count ();
                if (start < t->deadline) {
                    if (s.count ()) ++s.spins;
                    qrx::ns last;
                    do {
                        __builtin_ia32_pause ();
                        T *p = _c.qrx_load ();
                        last = qrx::now ();
                        if (p != &_queue.front ()) {
                            saw_new = p && last <= t->deadline;
                            break;
                        }
                    } while (last < t->deadline);
                    if (paired) s.wait_ns += last - start;
                }
                if (paired) _qrx_empty.store (start, std::memory_order_release);
            }
        }
        // 无论预算耗尽或读到新指针都保留原 CAS，禁止直接跳过通知状态机。
        _r = _c.cas (&_queue.front (), NULL);
        if (_r != &_queue.front ()) {
            if (paired) _qrx_empty.store (0, std::memory_order_relaxed);
            if (saw_new && _r) t->hit = true;
        }""",
            ),
        ],
        "socket_base.cpp": [
            (
                '#include "socket_base.hpp"',
                '#include "socket_base.hpp"\n#include "qrx.hpp"',
            ),
            (
                "    //  Once every inbound_poll_rate messages check for signals and process",
                """
    const bool rx_sub = options.type == ZMQ_SUB && !options.conflate;
    qrx::ticket rx_ticket = {0, false, false};
    bool rx_watch = false;
    if (rx_sub && !_rcvmore) {
        qrx::report &s = qrx::stats ();
        if (s.enabled) {
            if (s.us && !(flags_ & ZMQ_DONTWAIT) && options.rcvtimeo != 0)
                rx_ticket.deadline = qrx::now () + 1000 * s.us;
            rx_watch = s.diag || rx_ticket.deadline;
        }
    }
    //  Once every inbound_poll_rate messages check for signals and process""",
            ),
            (
                "    int rc = xrecv (msg_);",
                """    if (rx_watch) qrx::current () = &rx_ticket;
    int rc = xrecv (msg_);
    if (rx_watch) qrx::current () = NULL;
    if (rc != 0) rx_ticket.hit = false;""",
            ),
            (
                "extract_flags (msg_);",
                "qrx::delivered (rx_sub, rx_ticket.hit); extract_flags (msg_);",
            ),
        ],
        "fq.cpp": [
            ('#include "fq.hpp"', '#include "fq.hpp"\n#include "qrx.hpp"'),
            (
                "        const bool fetched = _pipes[_current]->read (msg_);",
                """        qrx::ticket *rx = qrx::current ();
        if (rx) rx->armed = _pipes.size () == 1 && !_more;
        const bool fetched = _pipes[_current]->read (msg_);
        if (rx) qrx::current () = NULL;""",
            ),
        ],
        "pipe.cpp": [
            (
                "        if (!_in_pipe->read (msg_)) {",
                """        if (_state != active || _conflate) qrx::current () = NULL;
        if (!_in_pipe->read (msg_)) {""",
            ),
            (
                "    if (_out_pipe && !_out_pipe->flush ())\n        send_activate_read (_peer);",
                """    if (_out_pipe && !_out_pipe->flush ()) {
        send_activate_read (_peer);
        qrx::notify () = false;
    }""",
            ),
        ],
        "mailbox.cpp": [
            (
                "    if (!ok)\n        _signaler.send ();",
                """    if (!ok)
        _signaler.send ();
    if (cmd_.type == command_t::activate_read && qrx::notify ()) {
        ++qrx::stats ().tx.activate;
        if (!ok) ++qrx::stats ().tx.signals;
    }""",
            ),
        ],
    }


def apply(src: Path):
    """只在仓库外已应用 zmq_variants.py 的临时副本生成文件。"""
    src = Path(src).resolve(strict=True)
    if src.is_relative_to(ROOT) or not (src / "qz_policy.hpp").is_file():
        raise ValueError("必须指定已生成策略的临时 libzmq/src")
    updates = {}
    for name, operations in edits().items():
        path = src / name
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError(f"拒绝覆盖链接文件 {name}")
        body = path.read_text()
        for before, after in operations:
            if body.count(before) != (3 if before == "extract_flags (msg_);" else 1):
                raise ValueError(f"{name} 锚点失配 {before}")
            body = body.replace(before, after)
        updates[path] = body
    with (src / "qrx.hpp").open("x") as stream:
        stream.write(HEADER)
    for path, text in updates.items():
        path.write_text(text)
