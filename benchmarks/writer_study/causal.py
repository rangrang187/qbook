"""Writer 背压对照。只修改 latency 实验副本，时间统一为 CLOCK_MONOTONIC。"""

import csv
import json
from pathlib import Path


def _replace(src, old, new):
    if src.count(old) != 1:
        raise ValueError(f"Writer 背压观测位置已变化，请复核 {old!r}")
    return src.replace(old, new)


def _probe(src, name, item):
    # 两个独立翻译单元各有一份缓冲，只供本阶段线程写入，join 后再导出。
    # seq 为 0 表示快照。只在实际失败时取时间和序号，成功重试后不读已移动对象。
    header = r"""
#include <cstdint>
#include <fstream>
#include <stdexcept>
namespace qbook::latency {
namespace {
struct Block {
  std::uint64_t begin, end, seq, failures;
};
alignas(64) Block blocks[1U << 18];
std::size_t block_count = 0;
}
void ExportNAMEBlocks() {
  std::ofstream out;
  out.exceptions(std::ios::failbit | std::ios::badbit);
  out.open("QUEUE_blocks.csv");
  out << "queue,begin,end,seq,failures\n";
  for (std::size_t i = 0; i < block_count; ++i) {
    const auto& b = blocks[i];
    out << "NAMEQueue," << b.begin << ',' << b.end << ',' << b.seq << ','
        << b.failures << '\n';
  }
  out.close();
}
}
"""
    queue = name.lower()
    seq = f"  const auto probe_seq = latency::Detail() ? latency::Seq({item}) : 0;"
    src = _replace(src, seq, seq + "\n  latency::Block blocked{};")
    push = f"    if ({queue}_queue_.try_push(std::move({item}))) {{"
    src = _replace(
        src,
        push,
        push + """
      if (blocked.failures) {
        blocked.end = latency::Now();
        if (latency::block_count == (1U << 18))
          throw std::runtime_error("背压区间缓冲已满");
        latency::blocks[latency::block_count++] = blocked;
      }""",
    )
    after = "      return true;\n    }\n    std::this_thread::sleep_for("
    src = _replace(
        src,
        after,
        f"""      return true;
    }}
    if (!blocked.failures++) {{
      blocked.begin = latency::Now();
      blocked.seq = latency::Seq({item});
    }}
    std::this_thread::sleep_for(""",
    )
    return header.replace("NAME", name).replace("QUEUE", queue) + src


def book(src: str) -> str:
    return _probe(src, "Record", "record")


def feed(src: str) -> str:
    return _probe(src, "Feed", "event")


def service(src: str) -> str:
    src = """
#include <chrono>
#include <cstdlib>
#include <thread>
namespace qbook::latency { void ExportRecordBlocks(); void ExportFeedBlocks(); }
""" + src
    src = _replace(
        src,
        "Trace trace;",
        """Trace trace;
Ns qw_seq = 0, qw_begin = 0, qw_end = 0, qw_ms = -1;""",
    )
    src = _replace(
        src,
        "void Run(const Trial &t) {",
        """void Run(const Trial &t) {
  if (auto p = std::getenv("QW_PAUSE_MS")) qw_ms = std::stoll(p);
  Require(qw_ms == -1 || qw_ms == 0 || qw_ms == 30 || qw_ms == 200,
          "QW_PAUSE_MS 设置异常");
  if (qw_ms >= 0) {
    const auto p = std::getenv("QW_TRIGGER");
    Require(p != nullptr, "缺少 QW_TRIGGER");
    qw_seq = std::stoll(p);
    Require(qw_seq == kInitial + (t.warm + 1) * t.rate &&
            qw_seq <= kInitial + t.Count(), "QW_TRIGGER 设置异常");
  }""",
    )
    src = _replace(
        src,
        "  trace.last_add = time;",
        """  trace.last_add = time;
  if (seq == qw_seq) {
    qw_begin = Now();
    if (qw_ms) std::this_thread::sleep_for(std::chrono::milliseconds(qw_ms));
    qw_end = Now();
  }""",
    )
    return _replace(
        src,
        "  auto returned = Now();",
        r"""  auto returned = Now();
  latency::ExportRecordBlocks();
  latency::ExportFeedBlocks();
  auto pause = Output("qw_pause.csv");
  pause << "pause_ms,seq,begin,end\n" << qw_ms << ',' << qw_seq << ','
        << qw_begin << ',' << qw_end << '\n';
  pause.close();""",
    )


NS = 1_000_000_000
MS = 1_000_000
WINDOW = 20 * MS
INITIAL = 100_000


def _rows(path):
    with path.open() as f:
        return list(csv.DictReader(f))


def _write(path, rows):
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def _check(ok, why):
    if not ok:
        raise ValueError(why)


def _intervals(d, name, lo, hi, n):
    spans = []
    prev = seq = 0
    for row in _rows(d / (name + "_blocks.csv")):
        a, b, i, fails = (int(row[k]) for k in ("begin", "end", "seq", "failures"))
        _check(
            row["queue"] == name.capitalize() + "Queue"
            and prev <= a < b
            and fails > 0
            and ((seq < i <= n + INITIAL) or (i == 0 and name == "record")),
            f"{d} {name} 阻塞记录异常",
        )
        prev, seq = b, i or seq
        if a < hi and b > lo:
            spans.append((max(a, lo), min(b, hi), i, fails))
    return spans


def _quantile(v, p):
    import numpy as np

    return int(np.quantile(v, p, method="inverted_cdf")) if len(v) else None


def _latencies(prefix, v):
    return {
        prefix + "_n": len(v),
        prefix + "_p99_ns": _quantile(v, 0.99),
        prefix + "_max_ns": int(v.max()) if len(v) else None,
        prefix + "_over_1ms": int((v > MS).sum()),
        prefix + "_over_10ms": int((v > 10 * MS).sum()),
    }


def analyze(d: Path) -> dict:
    """正式时窗按墙钟取交集。阻塞按记录计，failures 为相交记录的总重试次数。"""
    import numpy as np

    meta = json.loads((d / "trial.json").read_text())
    rate, warm, seconds, guard, pause = (
        meta[k] for k in ("rate", "warm", "seconds", "guard", "pause")
    )
    n = rate * (warm + seconds + guard)
    origin = int((d / "origin").read_text())
    lo, hi = origin + warm * NS, origin + (warm + seconds) * NS
    (marker,) = _rows(d / "qw_pause.csv")
    ms, seq, begin, end = (int(marker[k]) for k in ("pause_ms", "seq", "begin", "end"))
    _check(ms == pause, f"{d} 暂停配置不匹配")
    result = {}
    blocks = {}
    for name in ("record", "feed"):
        spans = blocks[name] = _intervals(d, name, lo, hi, n)
        result[name + "_blocks"] = len(spans)
        result[name + "_block_ns"] = sum(b - a for a, b, *_ in spans)
        result[name + "_failures"] = sum(x[3] for x in spans)
    result["snapshot_blocks"] = sum(x[2] == 0 for x in blocks["record"])
    if pause < 0:
        _check(seq == begin == end == 0, f"{d} 非预期暂停")
        return result

    def arr(name, dtype="<i8"):
        return np.memmap(d / (name + ".bin"), dtype=dtype, mode="r")

    recv, book = arr("t2"), arr("t10")
    add = (arr("add", "<u8") & ((1 << 62) - 1)).view("<i8")
    sent = arr("send").reshape(-1, 2)[:, 0]
    due = origin + np.arange(n, dtype=np.int64) * NS // rate
    times = dict(due=due, sent=sent, recv=recv, book=book, add=add)
    for name, v in times.items():
        _check(len(v) == n and (v[1:] >= v[:-1]).all(), f"{d} {name} 时序或数量异常")
    for v, z in zip(times.values(), list(times.values())[1:]):
        _check((v <= z).all(), f"{d} 跨阶段时间倒退")
    idx = seq - INITIAL
    _check(
        idx == (warm + 1) * rate
        and 0 < idx < n
        and lo <= begin <= end < hi
        and add[idx - 1] <= begin <= end <= add[idx]
        and end - begin >= pause * MS,
        f"{d} 暂停位置或时长异常",
    )
    result.update(pause_begin=begin, pause_end=end, actual_pause_ns=end - begin)
    for name, spans in blocks.items():
        first = next((a for a, b, *_ in spans if b > begin), None)
        result[name + "_first_ms"] = (first - begin) / MS if first is not None else None
        result[name + "_during_ns"] = sum(
            max(0, min(end, b) - max(a, begin)) for a, b, *_ in spans
        )

    # 固定墙钟边界，每笔分别按计划、接收时刻分组。区间为空时 P99 留空。
    # 原事件差包含在途处理与入队重试，不含快照，不等同于队列内部深度。
    edges = (
        begin
        + np.arange(-((begin - lo) // WINDOW), (hi - begin) // WINDOW + 1) * WINDOW
    )
    counts = {k: np.searchsorted(v, edges) for k, v in times.items()}
    outstanding = {
        "unsent": ("due", "sent"),
        "unreceived": ("due", "recv"),
        "unupdated": ("due", "book"),
        "unadded": ("due", "add"),
        "feed_pending": ("recv", "book"),
        "record_pending": ("book", "add"),
    }
    rows = []
    for i, (a, b) in enumerate(zip(edges, edges[1:])):
        row = dict(start_ms=int(a - begin) // MS, end_ms=int(b - begin) // MS)
        for key, (u, v) in outstanding.items():
            row[key] = int(counts[u][i + 1] - counts[v][i + 1])
        for k in ("due", "recv"):
            sl = slice(*counts[k][i : i + 2])
            row.update(_latencies(k, book[sl] - times[k][sl]))
            if k == "due":
                row.update(_latencies("send_book", book[sl] - sent[sl]))
                row.update(_latencies("due_add", add[sl] - due[sl]))
        for name, spans in blocks.items():
            row[name + "_block_ns"] = sum(
                max(0, min(int(b), z) - max(int(a), x)) for x, z, *_ in spans
            )
        rows.append(row)
    _write(d / "causal_windows.csv", rows)

    # 计算触发后 500 ms 内在途量的精确峰值。只有上游计数增加时差值才可能创新高。
    stop = min(begin + NS // 2, hi)
    for key, (u, v) in outstanding.items():
        x, y = times[u], times[v]
        j, k = np.searchsorted(x, [begin, stop])
        active = np.arange(j + 1, k + 1) - np.searchsorted(y, x[j:k], side="right")
        result[key + "_peak"] = max(
            int(j - np.searchsorted(y, begin)), int(active.max(initial=0))
        )
        result[key + "_at_end"] = int(np.searchsorted(x, end) - np.searchsorted(y, end))
    for k in ("due", "recv"):
        sl = slice(*np.searchsorted(times[k], [begin, stop]))
        result.update(_latencies(k, book[sl] - times[k][sl]))
        if k == "due":
            result.update(_latencies("send_book", book[sl] - sent[sl]))
    (d / "causal.json").write_text(json.dumps(result, indent=2, allow_nan=False))
    return result


def _summary(root):
    """保留每轮数值。按同速率 0 ms 组的所有完整窗冻结恢复阈值。"""
    import numpy as np

    trials, windows = [], {}
    for path in sorted(root.glob("*/trial.json")):
        meta = json.loads(path.read_text())
        if meta.get("phase") != "causal" or meta.get("pause", -1) < 0:
            continue
        d = path.parent
        _check(
            meta.get("status") == "CHECKED" and not meta["burst"],
            f"{d} 未通过回读或非匀速",
        )
        f = d / "causal.json"
        info = json.loads(f.read_text()) if f.exists() else analyze(d)
        trials.append(
            dict(trial=d.name, rate=meta["rate"], pause=meta["pause"], **info)
        )
        windows[d.name] = [
            {k: int(v) if v else None for k, v in r.items()}
            for r in _rows(d / "causal_windows.csv")
        ]
    keys = ["due_p99_ns", "recv_p99_ns", "unadded"]
    for t in trials:
        refs = [x for x in trials if x["rate"] == t["rate"] and x["pause"] == 0]
        _check(len(refs) == 3, "需要同速率 0 ms 三轮参考")
        controls = [w for x in refs for w in windows[x["trial"]]]
        limit = {
            k: _quantile([w[k] for w in controls if w[k] is not None], 0.95)
            for k in keys
        }
        t.update({"ref95_" + k: v for k, v in limit.items()})
        for key in ("due", "recv", "send_book"):
            for metric in ("p99_ns", "over_1ms", "over_10ms"):
                field = key + "_" + metric
                t["delta_" + field] = t[field] - int(
                    np.median([x[field] for x in refs])
                )
        streak = 0
        t["recovery_start_ms"] = t["recovery_confirmed_ms"] = None
        for w in windows[t["trial"]]:
            if w["start_ms"] * MS < t["actual_pause_ns"]:
                continue
            ok = all(w[k] is not None and w[k] <= limit[k] for k in keys)
            streak = streak + 1 if ok else 0
            if streak == 3:
                t["recovery_confirmed_ms"] = w["end_ms"] - t["actual_pause_ns"] / MS
                t["recovery_start_ms"] = t["recovery_confirmed_ms"] - 3 * WINDOW / MS
                break
    _check(bool(trials), "未找到暂停实验")
    _write(root / "causal.csv", trials)
    return trials, windows


def plot(root: Path):
    """仅用每轮小表重绘。上图为窗末在途量，下图为该窗分组的完整迟延。"""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch

    trials, windows = _summary(root)
    groups = sorted({(t["rate"], t["pause"]) for t in trials if t["pause"]})
    _check(len(groups) == 3, "需要三个暂停方案")
    ink, muted, grid = "#112F49", "#50667A", "#DDE6EA"
    teal, amber, blue, plum = "#007A71", "#C64D20", "#295BB8", "#8D427E"
    fig, axes = plt.subplots(2, 3, figsize=(16, 9.6), sharex=True, sharey="row")
    fig.subplots_adjust(
        left=0.064, right=0.975, bottom=0.332, top=0.809, wspace=0.13, hspace=0.15
    )
    fig.text(
        0.041,
        0.95,
        "QBOOK    /    WRITER BACKPRESSURE",
        color=teal,
        weight="bold",
        fontsize=11,
    )
    fig.text(
        0.041,
        0.91,
        "How a single Writer pause reaches the order book",
        color=ink,
        weight="bold",
        fontsize=22,
    )
    top = [
        ("record_pending", "Applied, awaiting Add", teal),
        ("feed_pending", "Received, awaiting Apply", amber),
        ("unreceived", "Scheduled, awaiting receive", plum),
    ]
    bottom = [
        ("due_p99_ns", "Schedule to Apply", blue),
        ("recv_p99_ns", "Receive to Apply", amber),
    ]
    handles = [
        Line2D([], [], lw=2.4, label=title, color=color)
        for _, title, color in top + bottom
    ]
    handles += [
        Patch(facecolor="#EDE7DB", label="Writer pause"),
        Line2D([], [], lw=1, ls="--", color=ink, label="First RecordQueue block"),
    ]
    fig.legend(
        handles=handles,
        loc="upper left",
        bbox_to_anchor=(0.035, 0.895),
        ncol=7,
        frameon=False,
        fontsize=9.6,
        columnspacing=1.6,
        labelcolor=ink,
    )
    for col, (rate, pause) in enumerate(groups):
        group = [t for t in trials if (t["rate"], t["pause"]) == (rate, pause)]
        _check(len(group) == 3, "暂停组轮数不符")

        def median(k):
            return float(
                np.median([t[k] if t[k] is not None else np.inf for t in group])
            )

        def series(k):
            return np.array(
                [
                    [
                        w[k] if w[k] is not None else np.nan
                        for w in windows[t["trial"]]
                        if -100 <= w["start_ms"] < 400
                    ]
                    for t in group
                ]
            )

        first = median("record_first_ms")
        for row, metrics in enumerate((top, bottom)):
            ax = axes[row, col]
            ax.set_axisbelow(True)
            ax.grid(axis="y", color=grid, lw=0.7)
            ax.spines[["top", "left", "right"]].set_visible(False)
            ax.spines["bottom"].set_color(grid)
            ax.tick_params(colors=muted, length=0, pad=6, labelsize=10)
            ax.axvspan(0, median("actual_pause_ns") / MS, color="#EDE7DB", zorder=-2)
            if np.isfinite(first):
                ax.axvline(first, ls="--", lw=1, color=ink)
            x = series("end_ms" if not row else "start_ms")[0] + (10 if row else 0)
            for key, _, color in metrics:
                values = series(key) / (MS if row else 1000)
                xx = x
                if not row:
                    resume = median("actual_pause_ns") / MS
                    j = np.searchsorted(x, resume)
                    xx = np.insert(x.astype(float), j, resume)
                    at_end = [t[key + "_at_end"] / 1000 for t in group]
                    values = np.insert(values, j, at_end, axis=1)
                ax.plot(xx, values.T, color=color, alpha=0.17, lw=0.8)
                ax.plot(xx, np.median(values, axis=0), lw=2.1, color=color)
            ax.set_xlim(-80, 400)
            if row:
                ax.set_yscale("log")
                ax.set_xlabel("Time from pause start (ms)", color=muted, labelpad=7)
            else:
                # 各方案共享同一纵轴。额外标记实际暂停结束瞬间，保留落在两窗之间的峰。
                ymax = max(t["record_pending_peak"] for t in trials) / 1000
                ax.set_ylim(-0.65, max(18.5, 1.14 * ymax))
                ax.set_yticks([0, 4, 8, 12, 16])
                ax.scatter(
                    median("actual_pause_ns") / MS,
                    median("record_pending_at_end") / 1000,
                    color=teal,
                    edgecolor="white",
                    linewidth=1.2,
                    s=48,
                    zorder=4,
                )
                if np.isfinite(first):
                    ax.text(
                        first - 7,
                        16.8,
                        f"{first:.1f} ms",
                        ha="right",
                        va="center",
                        fontsize=10,
                        color=ink,
                        weight="bold",
                    )
                ax.set_title(
                    f"{rate:,} events/s    ·    {pause} ms pause",
                    fontsize=13,
                    color=ink,
                    pad=13,
                    fontweight="bold",
                )
        x0, _, width, _ = axes[1, col].get_position().bounds
        recovered = median("recovery_confirmed_ms")
        delta = median("delta_due_p99_ns")
        delta_text = (
            f"{delta / MS:+.3f} ms" if abs(delta) >= MS else f"{delta / 1000:+.3f} µs"
        )
        stats = [
            ("RecordQueue wait", f'{median("record_block_ns") / MS:.2f} ms'),
            ("Peak received, awaiting Apply", f'{median("feed_pending_peak"):,.0f}'),
            (
                "Extra schedule-to-Apply events over 1 ms",
                f'{median("delta_due_over_1ms"):+,.0f}',
            ),
            ("Schedule to Apply P99 change", delta_text),
            (
                "Recovery confirmed after resume",
                f"{recovered:.0f} ms" if np.isfinite(recovered) else "Unconfirmed",
            ),
        ]
        for j, (key, value) in enumerate(stats):
            y = 0.24 - j * 0.029
            fig.text(x0, y, key, fontsize=10, color=muted)
            fig.text(
                x0 + width, y, value, ha="right", fontsize=11, color=ink, weight="bold"
            )
    axes[0, 0].set_ylabel("Events in flight (thousands)", color=muted, labelpad=11)
    axes[1, 0].set_ylabel("P99 latency (ms, log scale)", color=muted, labelpad=11)
    fig.text(
        0.042,
        0.061,
        "Bold lines show medians per 20 ms window. Faint lines show individual trials. Dots mark pending Add at resume. Stage differences exclude snapshots.",
        fontsize=10,
        color=muted,
    )
    fig.text(
        0.042,
        0.036,
        "Changes compare the first 500 ms with the same-rate 0 ms control. Recovery requires three full windows within control P95 for both P99s and scheduled events awaiting Add.",
        fontsize=10,
        color=muted,
    )
    fig.savefig(root / "causal.png", dpi=150)
    plt.close(fig)
