"""Writer 空队列等待对照与逐笔排队诊断，仅用于实验副本。"""

import csv
import json
from pathlib import Path


def writer(src: str) -> str:
    """在 latency.generate.writer 之后执行。PAUSE 不逐次取时或占用 waits 槽。"""
    start = "  Open();\n  for (;;) {"
    idle = "      const auto idle = latency::Detail() ? latency::Now() : 0;"
    if src.count(start) != 1 or src.count(idle) != 1:
        raise ValueError("请复核 Writer 等待探针位置")
    src = "#include <cstdlib>\n#include <immintrin.h>\n#include <string_view>\n" + src
    src = src.replace(
        start,
        """  const char* study_kind = std::getenv("QW_KIND");
  const bool study_spin = study_kind && (std::string_view(study_kind) == "spin" ||
                                         std::string_view(study_kind) == "combo");
""" + start,
    )
    return src.replace(
        idle,
        """      if (study_spin) {
        _mm_pause();
        continue;
      }
""" + idle,
    )


def _overlap(spans, begin, end):
    """在每条记录的 [begin, end) 内累计所有相交区间的时长。"""
    import numpy as np

    if not len(spans):
        return np.zeros_like(begin)
    a, b = spans.T
    prefix = np.r_[0, np.cumsum(b - a)]
    ends = np.r_[0, b]

    def elapsed(t):
        # 已开始的区间中，最多最后一个尚未结束。
        i = np.searchsorted(a, t)
        return prefix[i] - np.maximum(0, ends[i] - t)

    return elapsed(end) - elapsed(begin)


def analyze(d: Path) -> dict:
    """只分析全量探针。序号选窗，交集使用完整轨迹，时长归档为 µs。"""
    if not (d / "t12.bin").exists():
        return {}

    import numpy as np
    from latency_analysis import stats

    meta = json.loads((d / "trial.json").read_text())
    rate, warm, seconds, guard = (meta[k] for k in ("rate", "warm", "seconds", "guard"))
    n = (warm + seconds + guard) * rate
    window = slice(warm * rate, (warm + seconds) * rate)
    lo = int((d / "origin").read_text()) + warm * 10**9
    hi = lo + seconds * 10**9

    def stamps(stage):
        t = np.memmap(d / f"t{stage}.bin", dtype="<i8", mode="r")
        if len(t) != n or t[0] <= 0 or (t[1:] < t[:-1]).any():
            raise ValueError(f"{d} 需要全量且单调的 T{stage}")
        return t[window]

    before, after, pop = map(stamps, (16, 11, 12))
    if (before > after).any() or (before > pop).any():
        raise ValueError(f"{d} RecordQueue 时序异常")
    # 发布可能早于 try_push 返回，Writer 也可能先于 T11 记录 T12。
    begin = np.minimum(after, pop)
    wait = pop - begin

    with (d / "waits.csv").open() as f:
        sleeps = [
            (int(x["begin"]), int(x["end"]))
            for x in csv.DictReader(f)
            if x["kind"] == "writer_idle"
        ]
    with (d / "write.csv").open() as f:
        writes = [(int(x["start"]), int(x["end"])) for x in csv.DictReader(f)]
    for spans in (sleeps, writes):
        if any(a <= 0 or b < a for a, b in spans) or any(
            b > c for (_, b), (c, _) in zip(spans, spans[1:])
        ):
            raise ValueError(f"{d} Writer 区间异常或乱序")
    if meta["kind"] in ("spin", "combo") and sleeps:
        raise ValueError(f"{d} PAUSE 轮仍有 Writer 休眠")

    def summarize(ns):
        return stats(ns) if len(ns) else {"n": 0}

    result = {
        k: meta[k]
        for k in ("rate", "warm", "seconds", "guard", "kind", "pause", "burst")
    }
    result.update(
        queue_lo=stats(wait),
        queue_hi=stats(pop - before),
        zero_lo=int((wait == 0).sum()),
        groups={},
    )
    sleep, write = (
        _overlap(np.asarray(spans, dtype=np.int64), begin, pop)
        for spans in (sleeps, writes)
    )
    for key, spans in (("sleep", sleeps), ("write", writes)):
        # 调用分布按开始时刻选窗，与上方事件区间相交的口径分开。
        result[key] = summarize(np.array([b - a for a, b in spans if lo <= a < hi]))
    # async 下后台写入可能与前台休眠同时发生。
    if (
        (sleep < 0).any()
        or (write < 0).any()
        or (np.maximum(sleep, write) > wait).any()
    ):
        raise ValueError(f"{d} 重叠时长超界")
    p99 = result["queue_lo"]["p99"]
    tail = wait >= round(p99 * 1000) if p99 is not None else np.zeros(len(wait), bool)
    result["tail_n"] = int(tail.sum())
    for name, mask in {
        "none": (sleep == 0) & (write == 0),
        "sleep": (sleep > 0) & (write == 0),
        "write": (sleep == 0) & (write > 0),
        "both": (sleep > 0) & (write > 0),
    }.items():
        result["groups"][name] = dict(
            summarize(wait[mask]),
            tail_n=int((mask & tail).sum()),
            sleep_us=int(sleep[mask].sum()) / 1000,
            write_us=int(write[mask].sum()) / 1000,
        )
    (d / "idle.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    return result


def plot(root: Path):
    """逐轮绘制等待下界和相交记录占比，保留重复轮次的差异。"""
    import numpy as np
    from matplotlib import pyplot as plt

    rows = [json.loads(p.read_text()) for p in sorted(root.rglob("idle.json"))]
    if not rows:
        return
    rows.sort(key=lambda row: (row["rate"], row["burst"], row["kind"]))
    labels = []
    for row in rows:
        name = f'{row["rate"]/1000:g}k  {row["kind"]}'
        if row["burst"]:
            name += f'  b{row["burst"]}'
        labels.append(name)
    labels = [
        f"{label}  #{labels[:i+1].count(label)}" for i, label in enumerate(labels)
    ]
    y = np.arange(len(rows))
    ink = "#16354C"
    fig, axes = plt.subplots(
        1,
        3,
        figsize=(14, 3.2 + 0.57 * len(rows)),
        gridspec_kw={"width_ratios": [1.5, 1, 1]},
    )
    fig.subplots_adjust(left=0.15, right=0.975, bottom=0.21, top=0.75, wspace=0.12)
    fig.text(
        0.045,
        0.90,
        "Writer queue waiting time and overlap by trial",
        fontsize=20,
        weight="bold",
        color=ink,
    )
    fig.text(
        0.045,
        0.84,
        "RecordQueue  /  Uniform or burst input in events/s  /  "
        "Each row is one full-trace run. Tail includes all ties at the trial’s P99.",
        color="#52677B",
    )
    for ax, title in zip(
        axes, ("Wait lower bound (µs)", "All records (%)", "P99 tail (%)")
    ):
        ax.set_title(title, loc="left", color=ink, weight="bold", pad=10)
        ax.set_ylim(len(rows) - 0.5, -0.5)
        ax.set_yticks(y, labels if ax is axes[0] else [])
        ax.spines[:].set_visible(False)
        ax.tick_params(length=0, pad=7, colors=ink)
        ax.set_axisbelow(True)
        ax.grid(axis="x", color="#DCE6EA")
    ax = axes[0]
    ax.set_xscale("symlog", linthresh=0.1)
    for key, name, color, offset in (
        ("p50", "P50", "#067768", -0.18),
        ("p99", "P99", "#325CB6", 0),
        ("p999", "P99.9", "#C54A21", 0.18),
    ):
        v = [row["queue_lo"][key] for row in rows]
        ax.scatter(v, y + offset, color=color, label=name, s=30)
        for i, value in enumerate(v):
            if value is not None:
                ax.annotate(
                    f"{value:,.2f}",
                    (value, i + offset),
                    xytext=(7, -3),
                    textcoords="offset points",
                    fontsize=8,
                    color=color,
                )
    ax.set_xlim(0, max(1, max(row["queue_lo"]["max"] for row in rows)) * 6)
    ax.legend(ncol=3, frameon=False, loc="upper center", bbox_to_anchor=(0.5, -0.09))
    for ax, field in zip(axes[1:], ("n", "tail_n")):
        left = np.zeros(len(rows))
        for group, label, color in (
            ("sleep", "Sleep", "#067768"),
            ("write", "WriteTable", "#C54A21"),
            ("both", "Both", "#6653A2"),
            ("none", "Neither", "#DCE6EA"),
        ):
            pct = np.array(
                [
                    100
                    * r["groups"][group][field]
                    / (r["queue_lo"]["n"] if field == "n" else max(1, r["tail_n"]))
                    for r in rows
                ]
            )
            ax.barh(y, pct, height=0.66, left=left, color=color, label=label)
            for i, width in enumerate(pct):
                if width >= 15:
                    ax.text(
                        left[i] + width / 2,
                        i,
                        f"{width:.1f}",
                        ha="center",
                        va="center",
                        fontsize=9,
                        color=ink if group == "none" else "white",
                    )
            left += pct
        ax.set_xlim(0, 100)
        ax.set_xticks([0, 25, 50, 75, 100])
    axes[1].legend(
        ncol=4, frameon=False, loc="upper center", bbox_to_anchor=(1.08, -0.09)
    )
    fig.text(
        0.045,
        0.035,
        "Intervals start at successful push return and end at pop observation. "
        "Negative differences are clipped to zero. Overlap alone does not establish causality.",
        color="#52677B",
        fontsize=9,
    )
    fig.savefig(root / "idle.png", dpi=150)
    plt.close(fig)


def quiet(kind: str, repeat: int):
    """初始化完成后暂停发布端，采样无行情、无快照的两秒，再恢复并完成读回。"""
    import fcntl
    import os
    import signal
    import struct
    import time
    from run import e, out

    d = out / f"quiet-{kind}-{repeat}"
    hz = os.sysconf("SC_CLK_TCK")

    class Silence:
        def sample(self, d, pub, service):
            if hasattr(self, "end"):
                return
            deadline = time.monotonic() + 12
            while not (d / "origin").exists():
                if (
                    time.monotonic() > deadline
                    or pub.poll() is not None
                    or service.poll() is not None
                ):
                    raise RuntimeError("未进入初始化后的发送等待")
                time.sleep(0.001)
            pub.send_signal(signal.SIGSTOP)
            try:
                time.sleep(0.1)
                self.start = e.sample(d, pub, service)
                time.sleep(2)
                self.end = e.sample(d, pub, service)
            finally:
                pub.send_signal(signal.SIGCONT)

        def save(self, d):
            with (d / "resources.csv").open("w") as f:
                rows = csv.DictWriter(f, fieldnames=list(self.start))
                rows.writeheader()
                rows.writerows((self.start, self.end))

    def env(role):
        if role == "publish":
            y = d / "production.yaml"
            y.write_text(
                y.read_text().replace(
                    "receive_mode: standard", "receive_mode: low_latency"
                )
            )
        return dict(
            os.environ, QW_KIND=kind, QW_PAUSE_MS="-1", QL_STRIDE="0", QL_BURST="0"
        )

    obs = Silence()
    with (out / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        print(time.strftime("%T"), d.name, flush=True)
        e.run(
            d, dict(warm=0, seconds=1, guard=0), 1000, "C", observer=obs, child_env=env
        )
        a, b = obs.start["time"], obs.end["time"]
        with (d / "send.bin").open("rb") as f:
            send = struct.unpack("<q", f.read(8))[0]
        with (d / "metrics.csv").open() as f:
            sampled = [r for r in csv.DictReader(f) if a <= int(r["time"]) < b]
        if (
            send < b
            or len(sampled) < 18
            or int((d / "verified").read_text()) != 101000
            or "receive_mode=low_latency" not in (d / "service.log").read_text()
            or any(
                int(r[k]) != 100000
                for r in sampled
                for k in ("feed", "decoded", "book", "added")
            )
            or any(int(r["snapshots"]) or int(r["dropped"]) for r in sampled)
        ):
            raise ValueError(f"{d} 无行情采样条件不成立")
        result = dict(
            kind=kind,
            repeat=repeat,
            start_ns=a,
            end_ns=b,
            hz=hz,
            first_send_ns=send,
            observations=len(sampled),
        )
        for name in ("writer", "service"):
            ticks = obs.end[name + "_ticks"] - obs.start[name + "_ticks"]
            result[name + "_cpu"] = ticks / hz / ((b - a) / 1e9) * 100
        (d / "quiet.json").write_text(json.dumps(result, indent=2) + "\n")
        print(result, flush=True)


if __name__ == "__main__":
    for repeat in range(3):
        for kind in (("base", "spin") if repeat != 1 else ("spin", "base")):
            quiet(kind, repeat)
