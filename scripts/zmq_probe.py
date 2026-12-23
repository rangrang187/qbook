"""在已生成的临时 libzmq 副本中加入独立通信诊断，正式成绩不加载该副本。

一个进程一条 XPUB→SUB 行情连接，一个 I/O 线程拥有数组。按序号核对
初始建簿和测量消息。每个批次只在最后一帧记录 write/flush 入口时间，
避免每次交付前遍历整批。时间戳均使用与外部探针相同的 CLOCK_MONOTONIC。
"""

import argparse
import csv
from pathlib import Path

HEADER = r"""
#pragma once
#include "msg.hpp"
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <string>
#include <vector>

namespace qz_trace {
using i64 = std::int64_t;
struct entry_t {
    i64 seq, read_ns, frame_ns, edge_ns;
};
static_assert(sizeof(entry_t) == 32, "QZ trace layout");

inline i64 now() {
    timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) return 0;
    return t.tv_sec * 1000000000LL + t.tv_nsec;
}

struct trace_t {
    bool pub = false;
    std::string path;
    std::vector<entry_t> records;
    size_t count = 0, published = 0;
    i64 last_read = 0;
    trace_t() {
        const char *role = std::getenv("QZ_ROLE");
        const char *dir = std::getenv("QZ_DIR");
        if (!role || !dir || *dir != '/') return;
        pub = !std::strcmp(role, "pub");
        if (!pub && std::strcmp(role, "iso")) return;
        path = std::string(dir) + "/qz-" + role + ".bin";
        const char *limit = std::getenv("QZ_COUNT");
        const auto n = limit ? std::strtoull(limit, nullptr, 10) : 1200000ULL;
        if (n && n <= 10000000) records.resize(100000 + n);
    }
    void read_done() {
        if (!pub) last_read = now();
    }
    void message(zmq::msg_t &m, bool sending) {
        if (sending != pub || count >= records.size()) return;
        const auto n = m.size();
        if (n != 81 && n != 65 && n != 49) return;
        const auto *p = static_cast<const unsigned char *>(m.data());
        if (!((p[0] == 0 && n == 81) || (p[0] == 1 && n == 65)
            || (p[0] == 3 && n == 49))) return;
        i64 seq;
        std::memcpy(&seq, p + 1, sizeof(seq));
        records[count++] = {seq, last_read, now(), 0};
    }
    void edge(bool sending) {
        if (sending == pub && published != count) {
            records[count-1].edge_ns = now();
            published = count;
        }
    }
    ~trace_t() {
        if (!count) return;
        FILE *out = std::fopen(path.c_str(), "wb");
        if (!out) return;
        const auto n = std::fwrite(records.data(), sizeof(entry_t), count, out);
        if (std::fclose(out) != 0 || n != count) std::remove(path.c_str());
    }
};

inline trace_t &trace() {
    static thread_local trace_t state;
    return state;
}
}
"""


def patch(dest):
    dest = Path(dest).resolve(strict=True)
    original = Path(__file__).resolve().parents[1] / "third_party"
    src = (dest / "src").resolve(strict=True)
    if (
        original in src.parents
        or src.parent != dest
        or not (src / "qz_delivery.hpp").is_file()
    ):
        raise ValueError("只允许已应用 zmq_variants.py 的临时 libzmq 副本")
    changes = {
        "stream_engine_base.cpp": [
            (
                '#include "stream_engine_base.hpp"',
                '#include "stream_engine_base.hpp"\n#include "qz_trace.hpp"',
            ),
            (
                "_insize = static_cast<size_t> (rc);",
                "_insize = static_cast<size_t> (rc);\n        qz_trace::trace().read_done();",
            ),
            (
                "_encoder->load_msg (&_tx_msg);",
                "qz_trace::trace().message(_tx_msg, true);\n            _encoder->load_msg (&_tx_msg);",
            ),
            (
                "const int nbytes = write (_outpos, _outsize);",
                "qz_trace::trace().edge(true);\n    const int nbytes = write (_outpos, _outsize);",
            ),
        ],
        "session_base.cpp": [
            (
                '#include "session_base.hpp"',
                '#include "session_base.hpp"\n#include "qz_trace.hpp"',
            ),
            (
                "if (_pipe && _pipe->write (msg_)) {",
                "if (_pipe && _pipe->write (msg_)) {\n        qz_trace::trace().message(*msg_, false);",
            ),
            (
                "void zmq::session_base_t::flush ()\n{",
                "void zmq::session_base_t::flush ()\n{\n    qz_trace::trace().edge(false);",
            ),
        ],
    }
    texts = {}
    for name, ops in changes.items():
        path = src / name
        if path.is_symlink() or path.stat().st_nlink != 1:
            raise ValueError("禁止修改链接文件")
        text = path.read_text()
        for before, after in ops:
            if text.count(before) != 1:
                raise ValueError(f"{name} 锚点失配 {before}")
            text = text.replace(before, after)
        texts[path] = text
    with (src / "qz_trace.hpp").open("x") as out:
        out.write(HEADER)
    for path, text in texts.items():
        path.write_text(text)


def summarize(folder, origin, rate, warm, seconds):
    import numpy as np

    root = Path(folder)

    def check(ok, reason):
        if not ok:
            raise ValueError(f"{root.name} 内部探针异常 {reason}")

    def load(name, width):
        file = root / name
        check(file.stat().st_size % (8 * width) == 0, name)
        return np.memmap(file, dtype="<i8", mode="r").reshape(-1, width)

    sent = load("send.bin", 2)[:, 0]
    recv = load("t2.bin", 1)[:, 0]
    n = len(sent)
    check(
        n >= (warm + seconds) * rate > 0 and len(recv) == n and sent[0] >= origin,
        "外部记录数量或起点",
    )

    def read(role):
        a = load(f"qz-{role}.bin", 4)
        check(
            len(a) == n + 100000 and a[0, 0] == 1 and np.all(np.diff(a[:, 0]) == 1),
            "内部帧数或序号",
        )
        a = a[100000:]
        idx = np.flatnonzero(a[:, 3])
        check(len(idx) and idx[-1] == n - 1, "缺末次交付")
        edge = np.repeat(a[idx, 3], np.diff(idx, prepend=-1))
        return a[:, 1], a[:, 2], edge

    _, pull, write = read("pub")
    read_done, decode, flush = read("iso")
    times = (sent, pull, write, read_done, decode, flush, recv)
    for l, r in zip(times, times[1:]):
        check(np.all(l <= r) and np.all(l[:-1] <= l[1:]), "时间戳乱序")
    check(np.all(recv[:-1] <= recv[1:]), "接收时序")
    start = warm * rate
    stop = start + seconds * rate
    region = slice(start, stop)
    result = {}
    # 将同一次读取中完成的消息归为一批，分帧跨读取时以结束处为准。
    # 避免窗口边缘不完整的批次造成分布偏差。无完整帧的读取不计入。
    with (root / "qz-batches.csv").open("w") as f:
        out = csv.writer(f)
        out.writerow(["edge", "frames", "count"])
        for label, ts in (("read", read_done), ("write", write), ("flush", flush)):
            edges = np.r_[0, np.flatnonzero(np.diff(ts)) + 1, n]
            sizes = np.diff(edges)[(edges[:-1] >= start) & (edges[1:] <= stop)]
            check(len(sizes), "无完整批次")
            result[label + "_n"] = len(sizes)
            result["frames_per_" + label] = float(sizes.mean())
            result["max_frames_per_" + label] = int(sizes.max())
            result["multi_" + label + "_pct"] = 100 * float((sizes > 1).mean())
            if label == "read":
                result["multi_frame_pct"] = 100 * float(
                    sizes[sizes > 1].sum() / sizes.sum()
                )
            for size, count in zip(*np.unique(sizes, return_counts=True)):
                out.writerow([label, size, count])
    transport = recv[region] - sent[region]
    k = max(1, len(transport) // 1000)
    tail = np.argsort(-transport, kind="stable")[:k]
    pairs = (
        "send_pull",
        "pull_write",
        "write_read",
        "read_decode",
        "decode_flush",
        "flush_recv",
    )
    for label, l, r in zip(pairs, times, times[1:]):
        v = r[region] - l[region]
        result[label + "_us"] = float(v.mean()) / 1000
        i = (99 * len(v) - 1) // 100
        result[label + "_p99_us"] = int(np.partition(v, i)[i]) / 1000
        result[label + "_tail_us"] = float(v[tail].mean()) / 1000
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dest", type=Path)
    patch(parser.parse_args().dest)
