"""V11/V12 诊断库专用时间戳。按每帧最后一个字节所在读写匹配，不给普通库添加时钟。"""

from pathlib import Path
import numpy as np
from latency_analysis import check, stats
from transport_analysis import tail_indices
from zmq_variants import replace

ROOT = Path(__file__).resolve().parents[1]


def apply(src):
    src = src.resolve()
    check(
        not src.is_relative_to(ROOT)
        and (src / "PathTrace.h").is_file()
        and (src / "q12.hpp").is_file(),
        "须为独立临时诊断副本",
    )

    def add(name, before, after):
        p = src / name
        check(p.resolve() == p and p.stat().st_nlink == 1, "链接")
        p.write_text(replace(p.read_text(), before, after))

    for name in ["fq.cpp", "epoll.cpp"]:
        add(
            name, '#include "precompiled.hpp"', '#include "precompiled.hpp"\n#include "PathTrace.h"'
        )
    add(
        "epoll.cpp",
        "// Q12_EPOLL_RETURN",
        "if (n>0 && rx12.active) qp_trace::T().ready = qp_trace::Now();",
    )
    add(
        "stream_engine_base.cpp",
        "// Q12_READ_BEGIN",
        "if (observed) qp_trace::T().read_begin = qp_trace::Now();",
    )
    add(
        "stream_engine_base.cpp",
        "// Q12_READ_DONE",
        "if (rc>0) qp_trace::T().Read(q12_source, rc);",
    )
    add("stream_engine_base.cpp", "        qp_trace::T().Read();", "")
    add(
        "fq.cpp",
        "        if (fetched) {",
        "        if (fetched) {\n            qp_trace::T().Fetched(*msg_);",
    )
    add(
        "PathTrace.h",
        "    void Read() { if (!pub) last_read = Now(); }",
        """
    I read_begin = 0, ready = 0, via = 0, block_size = 0;
    std::vector<Event> blocks;
    void Read(unsigned source, int n) {
        if (pub) return;
        last_read = Now();
        via = source;
        block_size = n;
    }
    void Fetched(zmq::msg_t &m) {
        if (!enabled || pub) return;
        const I now = Now();
        const I seq = Seq(m.data(), m.size());
        if (seq) Next(seq, "feed.bin").a = now;
    }""",
    )
    add(
        "PathTrace.h",
        "        } else e.b = Now();",
        """        } else {
            e.b = Now();
            if (blocks.empty()) blocks.resize(entries.size());
            blocks[count-1] = Event{seq, read_begin, via==1 ? ready : 0, via, block_size, last_read};
        }""",
    )
    add(
        "PathTrace.h",
        "            entries[edge].c = begin;",
        """            entries[edge].e = n;
            entries[edge].c = begin;""",
    )
    add(
        "PathTrace.h",
        '        FILE *f = fopen(path.c_str(), "wb");',
        """        if (!blocks.empty()) {
            const std::string dest = std::string(getenv("QZ_DIR")) + "/trace-block.bin";
            FILE *b = fopen(dest.c_str(), "wb");
            if (!b || fwrite(blocks.data(),sizeof(Event),count,b)!=count || fclose(b)) abort();
        }
        FILE *f = fopen(path.c_str(), "wb");""",
    )


def summarize(d, obj):
    row = obj["row"]
    key = row["trial"]
    offset = row["warm"] * row["rate"]
    n = row["n"]

    def trace(name):
        m = np.memmap(d / ("trace-" + name + ".bin"), dtype="<i8", mode="r").reshape(-1, 6)
        check(
            len(m) == row["verified"] and m[0, 0] == 1 and np.all(np.diff(m[:, 0]) == 1), "分段帧序"
        )
        return m[100000:, 1:].T

    r0, e, via, read_bytes, r1 = trace("block")
    read, decoded, marked, _, _ = trace("rx")
    fetched = trace("feed")[0]
    _, byte, w0, w1, write_bytes = trace("tx")
    ix = np.flatnonzero(marked)
    flush = np.repeat(marked[ix], np.diff(ix, prepend=-1))
    recv = np.memmap(d / "t2.bin", dtype="<i8", mode="r")
    start = np.memmap(d / "send.bin", dtype="<i8", mode="r").reshape(-1, 2)[:, 0]
    check(
        np.all(
            (w0 <= w1)
            & (w0 <= r1)
            & (r1 == read)
            & (r0 > 0)
            & (r0 <= r1)
            & (e <= r0)
            & (r1 <= decoded)
            & (decoded <= flush)
            & (flush <= fetched)
            & (fetched <= recv)
        ),
        "互斥区间倒退",
    )
    check(
        np.isin(via, [0, 1, 2, 3]).all()
        and ((via == 1) == (e > 0)).all()
        and np.all((read_bytes > 0) & (write_bytes > 0)),
        "读写来源",
    )
    check(
        (row["attempt"] or not np.any(via == 2)) and (row["drain"] or not np.any(via == 3)),
        "未启用的读分支被触发",
    )
    ids = slice(offset, offset + n)
    slow = tail_indices((recv - start)[ids])
    more = []
    for name, values in dict(
        flush_fetch=fetched - flush,
        fetch_feed=recv - fetched,
        write_span=w1 - w0,
        read_span=r1 - r0,
        post_write_read_lower=np.maximum(r0 - w1, 0),
        write_before_read=np.maximum(0, r0 - w0),
        read_overlap=np.maximum(0, np.minimum(r1, w1) - np.maximum(r0, w0)),
        remaining_read=r1 - np.maximum(r0, w0),
    ).items():
        v = values[ids]
        s = stats(v)
        more.append(
            dict(
                trial=key,
                stage=name,
                n=n,
                mean_us=s["mean"],
                p50_us=s["p50"],
                p99_us=s["p99"],
                slow_mean_us=float(v[slow].mean() / 1000),
            )
        )
    check(np.all(np.maximum(0, r0 - w0) + r1 - np.maximum(r0, w0) == r1 - w0), "TCP 拆分未闭合")
    obj["detail"] = more
    reads = []
    for source in [-1, 0, 1, 2, 3]:
        sel = np.arange(offset, offset + n)
        if source != -1:
            sel = sel[via[ids] == source]
        if not len(sel):
            continue
        events = sel[via[sel] == 1]
        dist = stats((r1 - w0)[sel])
        calls = np.flatnonzero(np.r_[True, np.diff(r1[sel]) != 0])
        sizes = np.diff(np.r_[calls, len(sel)])
        rec = dict(
            trial=key,
            source=source,
            frames=len(sel),
            reads=len(calls),
            bytes_per_read=float(read_bytes[sel[calls]].mean()),
            frames_per_read=float(sizes.mean()),
            max_frames=int(sizes.max()),
            read_return_before_send_return_pct=100 * float(np.mean(r1[sel] < w1[sel])),
            overlap_pct=100 * float(np.mean((r0[sel] < w1[sel]) & (r1[sel] > w0[sel]))),
            write_read_us=dist["mean"],
            write_read_p99_us=dist["p99"],
        )
        if len(events):
            rec.update(
                epoll_to_recv_us=float((r0[events] - e[events]).mean() / 1000),
                epoll_before_write_pct=100 * float(np.mean(e[events] < w0[events])),
            )
        if row["burst"] and source == -1:
            per = r1[ids].reshape(-1, row["burst"])
            rec["reads_per_burst"] = float(
                (1 + np.count_nonzero(np.diff(per, axis=1), axis=1)).mean()
            )
            rec["many_reads_pct"] = float(100 * np.mean(per[:, 0] != per[:, -1]))
        reads.append(rec)
    check(sum(u["frames"] for u in reads[1:]) == n, "接收来源不闭合")
    obj["reads"] = reads
