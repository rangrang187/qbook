"""重绘同机通信变体的重复测量、尾延迟与接收线程开销。"""

import argparse
import csv
import math
from collections import defaultdict
from pathlib import Path
from statistics import median

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
from matplotlib.ticker import FuncFormatter

INK, GRAY, LIGHT = "#142F47", "#455F73", "#F0F5F8"
TEAL, BLUE, RUST = "#006C63", "#234DA0", "#AD4421"
LABELS = {
    "block": "Block",
    "spin": "Spin",
    "hybrid": "Hybrid",
    "split": "Split",
    "sibling": "Sibling",
    "spinsplit": "Spin + split",
    "ipc": "ZeroMQ IPC",
    "native": "Native TCP",
    "shm": "Shared memory",
}
STEP = 0.39


def read_sections(root):
    # 只比较同速率、同阶段和同一类服务的实验，不混入 profiling。
    groups = defaultdict(lambda: defaultdict(list))
    with (root / "trials.csv").open(encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if r["status"] == "OK" and r["phase"] in ("screen", "confirm"):
                rate = int(r["rate"])
                seconds = int(r["n"]) / rate if r.get("n") else None
                key = (r["phase"] == "confirm", rate, r["group"] == "full", seconds)
                groups[key][r["variant"]].append(r)
    if not groups:
        raise ValueError("没有有效的筛查或长测轮次")
    sections = []
    for (long, rate, full, seconds), variants in sorted(groups.items()):
        name = "Full Qbook" if full else "Isolated receiver"
        stage = "Confirmation" if long else "Screening"
        if seconds is not None:
            stage += f" ({seconds:g} s)"
        batches = [
            (v, sorted(variants[v], key=lambda r: int(r["rep"])))
            for v in sorted(variants, key=list(LABELS).index)
        ]
        sections.append(
            (f"{name}    /    {stage}    /    {rate:,} messages per second", full, batches)
        )
    return sections


def values(rows, key):
    result = []
    for r in rows:
        raw = (r.get(key) or "").strip()
        value = float(raw) if raw not in ("", "N/A", "None") else math.nan
        result.append(value if math.isfinite(value) else math.nan)
    return result


def center(data):
    # 部分轮次缺失时避免用更小的样本冒充整组数据。
    return median(data) if data and all(map(math.isfinite, data)) else math.nan


def display(v, key):
    if not math.isfinite(v):
        return "—"
    if key == "feed_cpu":
        return f"{v:.1f}%"
    return f"{v:,.1f}" if key == "feed_voluntary_s" else f"{v:,.3f}"


def canvas(sections, title, text):
    height = 2.35 + sum(0.99 + STEP * len(b) for _, _, b in sections)
    fig = plt.figure(figsize=(16, height), facecolor="white")
    ax = fig.add_axes([0, 0, 1, 1], xlim=(0, 16), ylim=(height, 0))
    ax.axis("off")
    ax.text(
        0.43,
        0.36,
        "QBOOK    /    TRANSPORT VARIANTS    /    SAME HOST",
        size=10,
        weight="bold",
        color=TEAL,
    )
    ax.text(0.41, 0.81, title, size=22, weight="bold")
    ax.text(0.43, 1.16, text, size=11, color=GRAY)
    return fig, ax, height


def labels(ax, y, name, batches):
    ax.text(0.44, y, name, size=13, weight="bold")
    y += 0.56
    for i, (v, _) in enumerate(batches):
        yy = y + STEP * i
        if i % 2 == 0:
            ax.add_patch(Rectangle((0.42, yy - STEP / 2), 15.16, STEP, color=LIGHT, lw=0))
        ax.text(
            0.52,
            yy,
            LABELS[v],
            color=RUST if v == "block" else INK,
            size=10.6,
            va="center",
            weight="bold",
        )
    return y


def finish(fig, ax, height, notes, file):
    for i, line in enumerate(notes):
        ax.text(0.43, height - 0.50 + i * 0.27, line, color=GRAY, size=10)
    fig.savefig(file, dpi=150)
    plt.close(fig)


def overview(sections, root):
    fig, ax, height = canvas(
        sections,
        "How long does each message take to reach the receiver?",
        "Send start to receive completion in microseconds. Each value is the median of the valid run statistics. Profiling runs are excluded.",
    )
    fields = [
        (2.52, None, "Runs"),
        (3.36, "min_us", "Min"),
        (4.45, "p1_us", "P1"),
        (5.56, "p5_us", "P5"),
        (6.70, "mean_us", "Mean"),
        (7.90, "p50_us", "P50"),
        (9.13, "p99_us", "P99"),
        (10.45, "p999_us", "P99.9"),
        (11.96, "scheduled999_us", "Plan P99.9"),
        (13.38, "feed_cpu", "CPU"),
        (14.83, "feed_voluntary_s", "Voluntary/s"),
    ]
    y = 1.60
    for name, _, batches in sections:
        y = labels(ax, y, name, batches)
        for x, key, title in fields:
            color = TEAL if key == "p999_us" else GRAY
            ax.text(x, y - 0.26, title, ha="center", size=10, weight="bold", color=color)
            for i, (_, rows) in enumerate(batches):
                val = display(center(values(rows, key)), key) if key else str(len(rows))
                ax.text(
                    x,
                    y + i * STEP,
                    val,
                    ha="center",
                    va="center",
                    size=10.6,
                    color=TEAL if key == "p999_us" else INK,
                    weight="bold" if key in ("min_us", "p999_us") else "normal",
                )
        y += 0.43 + STEP * len(batches)
    finish(
        fig,
        ax,
        height,
        [
            "Plan P99.9 starts at scheduled send time. CPU and voluntary context switches per second refer to the receiving thread. One logical CPU equals 100%.",
            "Block is the ZeroMQ TCP reference. Native TCP and shared memory are isolated comparisons with different delivery semantics. Dashes indicate unavailable data.",
        ],
        root / "overview.png",
    )


def tradeoff(sections, root):
    fig, ax, height = canvas(
        sections,
        "Does faster reception also improve order book latency?",
        "Each dot is one run. Numbers show medians. The dashed line marks the Block median within each group. Lower values are farther left.",
    )
    fields = [
        (2.37, "p999_us", "Send to receive P99.9 (µs)", TEAL),
        (6.84, "feed_cpu", "Receiver CPU (%)", BLUE),
        (11.30, "send_book999_us", "Send to book update P99.9 (µs)", TEAL),
    ]
    # 每列全图共用坐标范围，横轴取对数时仅在正数上绘点。
    limits = {}
    for _, key, _, _ in fields:
        data = [
            x
            for _, full, batches in sections
            if full or key != "send_book999_us"
            for _, rows in batches
            for x in values(rows, key)
            if math.isfinite(x)
        ]
        if key == "feed_cpu":
            limits[key] = (-4, max([100] + data) + 4)
        elif data:
            limits[key] = (min(data) * 0.75, max(data) * 1.4)
    y = 1.60
    for name, full, batches in sections:
        y = labels(ax, y, name, batches)
        span = STEP * len(batches)
        for left, key, title, color in fields:
            ax.text(left, y - 0.26, title, size=10, weight="bold", color=GRAY)
            if (key == "send_book999_us" and not full) or key not in limits:
                note = (
                    "No order book in isolated runs"
                    if not full and key == "send_book999_us"
                    else "Unavailable"
                )
                ax.text(left, y + span / 2 - STEP / 2, note, va="center", color=GRAY, size=10.6)
                continue
            plot = fig.add_axes(
                [left / 16, (height - y - span + STEP / 2) / height, 3.00 / 16, span / height],
                facecolor="none",
            )
            plot.set_ylim(len(batches) - 0.5, -0.5)
            lo, hi = limits[key]
            if key == "feed_cpu":
                plot.set_xticks([0, 25, 50, 75, 100])
            elif lo > 0:
                plot.set_xscale("log")
                # 采用人可读的 1/2/5 序列，过密时减少标签数量。
                ticks = [
                    m * 10**p
                    for p in range(math.floor(math.log10(lo)), math.ceil(math.log10(hi)) + 1)
                    for m in (1, 2, 5)
                    if lo <= m * 10**p <= hi
                ]
                plot.set_xticks(
                    ticks[:: max(1, math.ceil(len(ticks) / 5))] if len(ticks) > 1 else [lo, hi]
                )
                plot.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))
                plot.minorticks_off()
            plot.set_xlim(lo, hi)
            plot.set_yticks([])
            plot.spines[:].set_visible(False)
            plot.tick_params(axis="x", labelsize=8.5, length=0, colors=GRAY, pad=2)
            plot.grid(axis="x", color="#C8D6E0", lw=0.75)
            for i, (v, rows) in enumerate(batches):
                data = values(rows, key)
                mid = center(data)
                if v == "block" and math.isfinite(mid):
                    plot.axvline(mid, color=RUST, ls="--", lw=1.2)
                for j, x in enumerate(data):
                    if math.isfinite(x):
                        offset = 0.51 * (j / (len(rows) - 1) - 0.5) if len(rows) > 1 else 0
                        plot.scatter(
                            x, i + offset, s=30, color=RUST if v == "block" else color, zorder=3
                        )
                ax.text(
                    left + 4.10,
                    y + i * STEP,
                    display(mid, key),
                    ha="right",
                    va="center",
                    size=10.7,
                    weight="bold",
                    color=RUST if v == "block" else color,
                )
        y += 0.43 + span
    finish(
        fig,
        ax,
        height,
        [
            "Latency axes use logarithmic scales. CPU uses a linear scale, with 100% equal to one logical processor. Each row shows the runs in order from top to bottom.",
            "Both latency measurements start at actual send time. Each P99.9 is computed independently. Only valid screening and confirmation runs are shown.",
        ],
        root / "tradeoff.png",
    )


def scheduling(root):
    # 展示最差的 split 轮次，避免将个例误读为平均表现。
    if not (root/"scheduler.csv").exists():
        return
    def read(name):
        with (root/name).open() as f:
            return list(csv.DictReader(f))

    candidates = [r for r in read("trials.csv") if r["status"] == "OK"
                  and r["variant"] == "split" and r["group"] == "full" and r["phase"] == "screen"]
    if not candidates:
        return
    chosen = max(candidates, key=lambda row: float(row["p999_us"]))
    name = chosen["trial"]
    samples = [r for r in read("scheduler.csv") if r["trial"] == name]
    windows = [r for r in read("windows.csv") if r["trial"] == name]
    start = int(chosen["warm_ns"]) if "warm_ns" in chosen else None
    if start is None:
        import json
        config = next(r["value"] for r in read("environment.csv") if r["key"] == "config")
        start = json.loads(config)["screen"]["warm"] * 10**9
    fig, axs = plt.subplots(3, 1, figsize=(14, 8), sharex=True,
                            gridspec_kw={"height_ratios":[1.2, 1, 1.5]})
    fig.subplots_adjust(left=.096, right=.975, top=.82, bottom=.145, hspace=.22)
    fig.text(.04, .94, "When did the pinned threads have to wait?", size=21, weight="bold")
    fig.text(.04, .892, f"Full Qbook   /   Split   /   Screening run #{chosen['rep']}   /   "
             "Highest send-to-receive P99.9 among Split runs. This is one example.", size=12, color=GRAY)
    x = [(int(w["index"]) + .5)/10 for w in windows]
    lat = [float(w["p999_us"]) for w in windows]
    slow = [int(w["over100"]) for w in windows]
    axs[0].plot(x, lat, color=TEAL, marker="o", ms=4, lw=1.5)
    axs[0].set_yscale("log")
    axs[0].set_ylabel("P99.9 (µs)\nLog scale")
    axs[1].bar(x, slow, color="#BBCEDA", width=.087)
    axs[1].set_ylabel("Messages\nabove 100 µs")
    axs[2].set_ylabel("Runnable, waiting\nfor CPU (ms)")
    for role, label, color in (("pub","Sender","#6E7690"), ("pub_io","Sender I/O","#84559C"),
                                ("sub_io","Receiver I/O",BLUE), ("feed","Feed",RUST)):
        a = [r for r in samples if r["role"] == role and r["rq_ns"]]
        if not a or int(a[-1]["rq_ns"]) == 0:
            continue
        ticks, delay = [], []
        for prev,cur in zip(a,a[1:]):
            lo,hi = [int(r["relative_ns"]) - start for r in (prev,cur)]
            if 0 <= lo < hi <= len(windows)*10**8:
                ticks.append((lo+hi)/2e9)
                delay.append((int(cur["rq_ns"])-int(prev["rq_ns"]))/1e6)
        axs[2].plot(ticks, delay, label=label, color=color, marker=".", lw=1.45)
    for ax in axs:
        ax.set_axisbelow(True)
        ax.grid(color="#DEEAEE", lw=.8)
        ax.spines[["top","right"]].set_visible(False)
        ax.set_xlim(0,len(windows)/10)
        ax.tick_params(colors=GRAY)
    axs[0].set_ylim(top=max(lat)*2.6)
    axs[1].set_ylim(top=max(1,max(slow)*1.28))
    for ax,values_,fmt in ((axs[0],lat,"{:,.1f} µs"),(axs[1],slow,"{:,}")):
        i = values_.index(max(values_))
        ax.annotate(fmt.format(values_[i]), (x[i], values_[i]), xytext=(0,6),
                    textcoords="offset points", ha="center", weight="bold", color=INK)
    axs[2].legend(loc="upper center", bbox_to_anchor=(.5,1.09), ncol=4, frameon=True)
    axs[2].set_xlabel("Time since measurement started (seconds)")
    fig.text(.04, .035, "Top rows use scheduled 100 ms windows. Bottom points show total CPU run queue delay per sampling interval (~100 ms), at its midpoint.",
             color=GRAY, size=10.5)
    fig.savefig(root/"scheduling.png", dpi=150)
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    root = parser.parse_args().root
    plt.rcParams.update({"font.family": "DejaVu Sans", "text.color": INK})
    sections = read_sections(root)
    overview(sections, root)
    tradeoff(sections, root)
    scheduling(root)
