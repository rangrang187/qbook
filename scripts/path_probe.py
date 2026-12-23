"""同机 TCP 通信分段。仅在独立的诊断库中启用。"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def patch(src):
    if src.resolve().is_relative_to(ROOT) or not (src / "qz_delivery.hpp").exists():
        raise ValueError("只允许临时机制实验副本")
    mark = "qp_trace::T()."
    ops = {
        "msg.cpp": [
            (
                "int zmq::msg_t::init_buffer (const void *buf_, size_t size_)\n{\n    const int rc = init_size (size_);",
                "int zmq::msg_t::init_buffer (const void *buf_, size_t size_)\n{\n    "
                + mark
                + "Init(buf_,size_);\n    const int rc = init_size (size_);\n    "
                + mark
                + "Mark(1);",
            ),
            (
                "memcpy (data (), buf_, size_);",
                "memcpy (data (), buf_, size_);\n        " + mark + "Mark(2);",
            ),
        ],
        "dist.cpp": [
            (
                "        pipe_->flush ();",
                "        { " + mark + "Mark(3); pipe_->flush (); " + mark + "Mark(4); }",
            )
        ],
        "stream_engine_base.cpp": [
            (
                "_insize = static_cast<size_t> (rc);",
                "_insize = static_cast<size_t> (rc);\n        " + mark + "Read();",
            ),
            (
                "_encoder->load_msg (&_tx_msg);",
                mark + "Frame(_tx_msg,true);\n            _encoder->load_msg (&_tx_msg);",
            ),
            (
                "const int nbytes = requested ? write (_outpos, requested) : 0;",
                mark
                + "WriteBegin();\n    const int nbytes = requested ? write (_outpos, requested) : 0;\n    "
                + mark
                + "WriteEnd(nbytes);",
            ),
        ],
        "session_base.cpp": [
            (
                "if (_pipe && _pipe->write (msg_)) {",
                "if (_pipe && _pipe->write (msg_)) {\n        " + mark + "Frame(*msg_,false);",
            ),
            (
                "void zmq::session_base_t::flush ()\n{",
                "void zmq::session_base_t::flush ()\n{\n    " + mark + "Flush();",
            ),
        ],
    }
    for filename, replacements in ops.items():
        p = src / filename
        s = p.read_text()
        for a, b in replacements:
            if s.count(a) != 1:
                raise ValueError((filename, a, s.count(a)))
            s = s.replace(a, b)
        p.write_text(
            s.replace(
                '#include "precompiled.hpp"',
                '#include "precompiled.hpp"\n#include "PathTrace.h"',
                1,
            )
        )
    (src / "PathTrace.h").write_bytes((ROOT / "benchmarks/transport/PathTrace.h").read_bytes())


def summarize(d, row):
    """时间区间互斥，慢端各段取同一组序号，额外交叠指标只用于定位。"""
    import numpy as np
    from latency_analysis import check, stats
    from transport_analysis import tail_indices

    n = (row["warm"] + row["seconds"] + row["guard"]) * row["rate"]
    start = row["rate"] * row["warm"]
    ids = slice(start, start + row["n"])

    def load(name):
        return np.memmap(d / (name + ".bin"), dtype="<i8", mode="r")

    def trace(name):
        a = load("trace-" + name).reshape(-1, 6)
        check(len(a) == n + 100000 and a[0, 0] == 1 and (np.diff(a[:, 0]) == 1).all(), "帧序号")
        return a[100000:, 1:].T

    first, alloc, copy, pub, returned = trace("app")
    pulled, byte, write, sent, _ = trace("tx")
    read, decoded, marked, _, _ = trace("rx")
    ix = np.flatnonzero(marked)
    check(len(ix) and ix[-1] == n - 1, "缺少最后一次交付")
    flush = np.repeat(marked[ix], np.diff(ix, prepend=-1))
    start_ns, end = load("send").reshape(-1, 2).T
    recv = load("t2")
    check((returned >= pub).all() and (returned <= end).all(), "发送返回")
    check((sent >= write).all() and np.isin(np.diff(byte), [51, 67, 83]).all(), "字节位置")
    stamps = (start_ns, first, alloc, copy, pub, pulled, write, read, decoded, flush, recv)
    names = (
        "pre_init",
        "init_size",
        "payload_copy",
        "dispatch",
        "pub_handoff",
        "encode",
        "write_read",
        "decode",
        "rx_batch",
        "feed_handoff",
    )
    values = {}
    for name, a, b in zip(names, stamps[:-1], stamps[1:], strict=True):
        check((a <= b).all() and (np.diff(a) >= 0).all(), name + " 时序错误")
        values[name] = b[ids] - a[ids]
    total = recv[ids] - start_ns[ids]
    check((sum(values.values()) == total).all(), "拆分没有闭合")
    tail = tail_indices(total)
    values.update(
        total=total,
        flush_call=returned[ids] - pub[ids],
        post_flush_lower=np.maximum(0, pulled[ids] - returned[ids]),
        write_call=sent[ids] - write[ids],
        post_write_lower=np.maximum(0, read[ids] - sent[ids]),
    )
    result = []
    for name, v in values.items():
        st = stats(v)
        result.append(
            dict(
                trial=row["trial"],
                stage=name,
                additive=int(name in names),
                mean_us=st["mean"],
                p50_us=st["p50"],
                p99_us=st["p99"],
                slow_mean_us=float(np.mean(v[tail]) / 1000),
                n=len(v),
                tail_n=len(tail),
            )
        )
    return result


def notify(src):
    """只记录 XPUB 主线程。预填加预热后，再按 flush 序号切正式窗口。"""
    if src.resolve().is_relative_to(ROOT) or not (src / "qp7.hpp").is_file():
        raise ValueError("需要临时 V7 副本")
    p = src / "pipe.cpp"
    text = p.read_text()
    marker = "void zmq::pipe_t::flush ()\n{"
    insert = r"""
#include <sys/syscall.h>
#include <unistd.h>
#include <fstream>
namespace {
struct qp_notify {
    std::string path;
    uint64_t skip = 0, end = 0, count = 0, commands = 0, all = 0;
    qp_notify () {
        const char *dir = getenv ("QP_DIR"), *r = getenv ("QZ_ROLE");
        if (!r || strcmp (r, "pub") || !dir || syscall (SYS_gettid) != getpid ()) return;
        path = std::string(dir) + "/notify.csv";
        skip = qrx::number ("QP_SKIP");
        end = skip + qrx::number ("QP_N");
    }
    ~qp_notify () {
        if (!path.empty ()) {
            std::ofstream f(path.c_str());
            f << "flush_total,notify_total,notify_timed\n" << count << ',' << all
              << ',' << commands << '\n';
        }
    }
};
}
"""
    target = "        send_activate_read (_peer);"
    if text.count(marker) != 1 or text.count(target) != 1:
        raise ValueError("发布通知锚点失配")
    text = text.replace(
        marker, insert + marker + "\n    static thread_local qp_notify qp;\n    ++qp.count;"
    )
    p.write_text(
        text.replace(
            target,
            target
            + "\n        ++qp.all;\n        qp.commands += qp.count > qp.skip && qp.count <= qp.end;",
        )
    )
