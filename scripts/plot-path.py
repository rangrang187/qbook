"""只读取已归档的 CSV，离线生成图。数字来自每轮逐笔分位数，跨轮取中位数。"""

import argparse
from collections import defaultdict
import csv
from html import escape
import io
import math
from pathlib import Path
import statistics as st
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import ScalarFormatter
import numpy as np
from PIL import Image

INK = "#12334c"
MUTED = "#516779"
TEAL = "#00796f"
GOLD = "#c4541a"
BLUE = "#2767ab"
PURPLE = "#745096"
GRID = "#dce6ec"
COLORS = [BLUE, TEAL, GOLD, PURPLE, "#8b6a3a", "#527887"]
plt.rcParams.update(
    {
        "font.family": "DejaVu Sans",
        "font.size": 11,
        "text.color": INK,
        "axes.titleweight": "bold",
        "axes.labelcolor": MUTED,
        "xtick.color": MUTED,
        "ytick.color": INK,
        "axes.edgecolor": GRID,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.spines.left": False,
        "axes.spines.bottom": False,
    }
)
LABEL = {
    "REF": "V3 + V6",
    "A": "V7A  /  control",
    "B": "V7B  /  recheck",
    "C2": "V7C  /  2 µs",
    "C5": "V7C  /  5 µs",
    "C12": "V7C  /  12 µs",
    "D8": "V7D  /  8 polls",
    "D32": "V7D  /  32 polls",
    "D128": "V7D  /  128 polls",
    "R2": "V9  /  2 spares",
    "P": "V10B  /  copy",
    "L": "V10C  /  loan",
    "T8": "V8  /  cap 8",
    "T4": "V8  /  cap 4",
    "T1": "V8  /  cap 1",
    "T16": "V8  /  cap 16",
}


def read(folder, name):
    with (folder / (name + ".csv")).open() as f:
        return list(csv.DictReader(f))


def make(width, height, title, sub):
    fig = plt.figure(figsize=(width, height), facecolor="#fafcfd")
    fig.text(0.038, 0.947, title, fontsize=21, weight="bold", va="top")
    fig.text(0.039, 0.947 - 0.44 / height, sub, color=MUTED, fontsize=11.5, va="top")
    return fig


def axis(ax, grid="x"):
    ax.set_facecolor("#fafcfd")
    ax.set_axisbelow(True)
    ax.grid(axis=grid, color=GRID, lw=0.75)
    ax.tick_params(length=0, pad=7)


def save(fig, path):
    b = io.BytesIO()
    fig.savefig(b, dpi=130, facecolor=fig.get_facecolor())
    w, h = fig.get_size_inches()
    plt.close(fig)
    img = Image.open(b)
    img.load()
    if (
        img.width < int(120 * w)
        or img.height < int(120 * h)
        or img.convert("L").getextrema()[0] >= 160
    ):
        raise ValueError("图像为空或尺寸异常")
    path.write_bytes(b.getvalue())


def order(rows):
    ranking = "REF A B C2 C5 C12 D8 D32 D128 T1 T4 T8 T16 R2 R4 R8 P L".split()
    return sorted(
        {r["variant"] for r in rows},
        key=lambda v: (ranking.index(v) if v in ranking else 100, v),
    )


def color(v):
    if v in ("A", "REF"):
        return BLUE
    if v == "D128":
        return PURPLE
    if v.startswith("D"):
        return TEAL
    if v.startswith("C") or v == "B":
        return "#6c8394"
    return GOLD


def median(rows, k):
    return st.median(float(r[k]) for r in rows)


def screen(folder, rows):
    data = [r for r in rows if r["phase"] == "screen"]
    names = order(data)
    if not names:
        return
    fig = make(
        14,
        8.9,
        "01    Sending the same stream through 13 configurations",
        "100,000 frames/s   ·   3 independent runs per row   ·   Each dot is one run. Labels show medians. Lower latency is better.",
    )
    gs = fig.add_gridspec(
        1,
        4,
        left=0.17,
        right=0.96,
        top=0.81,
        bottom=0.135,
        wspace=0.32,
        width_ratios=[1.1, 1, 1, 1.02],
    )
    for col, (key, label) in enumerate(
        [
            ("mean_us", "Mean  /  µs"),
            ("p99_us", "P99  /  µs"),
            ("p999_us", "P99.9  /  µs"),
            ("notify_pct", "Commands / 100 frames"),
        ]
    ):
        ax = fig.add_subplot(gs[col])
        axis(ax)
        ax.set_title(label, loc="left", pad=14, fontsize=12)
        ax.set_ylim(len(names) - 0.5, -0.5)
        ax.set_yticks(
            range(len(names)),
            [LABEL.get(v, v) for v in names] if not col else [""] * len(names),
        )
        all_x = [float(r[key]) for r in data if r.get(key)]
        log = key == "p999_us" and max(all_x) / min(all_x) > 4
        if log:
            ax.set_xscale("log")
            ax.set_xlim(min(all_x) * 0.86, max(all_x) * 1.25)
            ax.set_xticks(
                [
                    x
                    for x in [10, 20, 50, 100, 200, 500, 1000, 2000]
                    if min(all_x) * 0.86 < x < max(all_x) * 1.25
                ]
            )
            ax.xaxis.set_major_formatter(ScalarFormatter())
            ax.tick_params(which="minor", length=0)
            ax.set_title("P99.9  /  µs   ·   log", loc="left")
        elif key == "notify_pct":
            ax.set_xlim(-5, 105)
            ax.set_xticks([0, 25, 50, 75, 100])
        else:
            lo, hi = min(all_x), max(all_x)
            ax.set_xlim(lo - 0.13 * (hi - lo), hi + 0.15 * (hi - lo))
        for i, v in enumerate(names):
            values = [float(r[key]) for r in data if r["variant"] == v and r.get(key)]
            if i % 2 == 0:
                ax.axhspan(i - 0.5, i + 0.5, color="#edf3f6", zorder=0)
            if not values:
                ax.text(
                    0.5,
                    i,
                    "N/A",
                    ha="center",
                    va="center",
                    color=MUTED,
                    transform=ax.get_yaxis_transform(),
                )
                continue
            c = color(v)
            ax.plot([min(values), max(values)], [i + 0.1] * 2, color=c, lw=1.25)
            ax.scatter(
                values,
                [i + 0.1] * len(values),
                s=39,
                alpha=0.72,
                facecolor=c,
                edgecolor="white",
                linewidth=0.65,
                zorder=3,
            )
            mid = st.median(values)
            ax.text(
                mid,
                i - 0.115,
                f"{mid:.2f}",
                color=c,
                weight="bold",
                ha="center",
                va="bottom",
                fontsize=9.3,
            )
    fig.text(
        0.04,
        0.039,
        "Latency starts immediately before send and ends when Feed receives a full frame. Notifications count XPUB activate_read commands, not OS wakeups.",
        color=MUTED,
        fontsize=10.5,
    )
    save(fig, folder / "screen.png")


def parts(folder, rows, segments):
    ids = {r["trial"]: r["variant"] for r in rows if r["phase"] == "parts"}
    if not ids:
        return
    series = defaultdict(list)
    for s in segments:
        if s["trial"] in ids and s["additive"] == "1":
            series[ids[s["trial"]], s["stage"]].append(float(s["mean_us"]))
    names = order([r for r in rows if r["phase"] == "parts"])
    stages = [
        ("Prepare", ("pre_init", "init_size", "payload_copy", "dispatch")),
        ("TX handoff", ("pub_handoff",)),
        ("Encode", ("encode",)),
        ("Write to read", ("write_read",)),
        ("Decode + flush", ("decode", "rx_batch")),
        ("Feed handoff", ("feed_handoff",)),
    ]
    colors = ["#a1b6c6", TEAL, "#cf8847", BLUE, "#be7598", PURPLE]
    fig = make(
        13,
        6.7,
        "02    Where the time goes when the sender stops notifying",
        "Instrumented runs only   ·   Arithmetic means across equal-size runs   ·   Same messages across all six intervals",
    )
    ax = fig.add_axes([0.16, 0.52, 0.79, 0.25])
    axis(ax)
    ax.set_yticks(range(len(names)), [LABEL.get(n, n) for n in names])
    ax.set_ylim(len(names) - 0.5, -0.5)
    left = np.zeros(len(names))
    cells = []
    for (label, keys), col in zip(stages, colors):
        vals = np.array([sum(st.mean(series[n, k]) for k in keys) for n in names])
        ax.barh(np.arange(len(names)), vals, height=0.60, left=left, color=col, label=label)
        for i, v in enumerate(vals):
            if v > 0.82:
                ax.text(
                    left[i] + v / 2,
                    i,
                    f"{v:.2f}",
                    color="white",
                    ha="center",
                    va="center",
                    weight="bold",
                )
        cells.append(vals)
        left += vals
    for i, x in enumerate(left):
        ax.text(x + 0.1, i, f"{x:.3f} µs", va="center", weight="bold")
    ax.set_xlim(0, max(left) * 1.13)
    ax.set_xlabel("Elapsed time after the actual send begins (µs)", labelpad=9)
    for j, (label, _) in enumerate(stages):
        x = 0.214 + j * 0.132
        fig.text(
            x,
            0.348,
            label,
            color=colors[j] if j else MUTED,
            ha="center",
            weight="bold",
            fontsize=10.5,
        )
        for i, v in enumerate(cells[j]):
            fig.text(x, 0.29 - i * 0.051, f"{v:.3f}", ha="center")
    for i, n in enumerate(names):
        fig.text(0.045, 0.29 - i * 0.051, n, weight="bold")
    fig.text(
        0.04,
        0.065,
        "TX handoff runs from XPUB flush entry to the I/O thread pulling a frame. Write to read includes socket handling, loopback and scheduling.",
        fontsize=10.4,
        color=MUTED,
    )
    save(fig, folder / "segments.png")


def burst(folder, rows):
    subset = [r for r in rows if r["phase"] == "burst" and r["variant"] in ("A", "T8")]
    if not subset:
        return
    series = defaultdict(list)
    data = {r["trial"]: r for r in subset}
    for p in read(folder, "positions"):
        if p["trial"] not in data:
            continue
        r = data[p["trial"]]
        series[int(r["burst"]), r["variant"], int(p["position"])].append(float(p["p95_us"]))
    fig = make(
        13.5,
        8.2,
        "03    Does writing earlier help the first and the last frame?",
        "Same mean rate, different arrival patterns   ·   Median of per-run P95 from the common scheduled time to book update",
    )
    grid = fig.add_gridspec(
        2,
        2,
        left=0.075,
        right=0.964,
        top=0.787,
        bottom=0.15,
        hspace=0.6,
        wspace=0.23,
        height_ratios=[1.8, 1],
    )
    for j, width in enumerate((100, 1000)):
        names = order([r for r in subset if int(r["burst"]) == width])
        ax = fig.add_subplot(grid[0, j])
        axis(ax, "both")
        ax.set_title(f"{width:,} frames every {width/100:g} ms", pad=11, loc="left")
        ticks = [1, 8, 9, width // 2, width]
        sel = fig.add_subplot(grid[1, j])
        axis(sel, "y")
        for k, name in enumerate(names):
            col = color(name)
            x = list(range(1, width + 1))
            v = np.array([st.median(series[width, name, i]) for i in x])
            ax.plot(x, v, lw=2, color=col, label=LABEL.get(name, name))
            sel.plot(
                np.arange(len(ticks)),
                v[np.array(ticks) - 1],
                ls="",
                marker="o",
                ms=6,
                color=col,
            )
            for i, tick in enumerate(ticks):
                sel.annotate(
                    f"{v[tick-1]:.1f}",
                    (i, v[tick - 1]),
                    xytext=(0, 10 if k % 2 == 0 else -17),
                    textcoords="offset points",
                    ha="center",
                    color=col,
                    fontsize=9,
                )
        ax.set_xlim(1, width)
        ax.set_ylim(bottom=0)
        ax.set_xlabel("Frame position in the burst")
        ax.set_ylabel("P95 (µs)")
        ax.legend(loc="upper left", frameon=False, fontsize=9)
        sel.set_xticks(range(len(ticks)), [f"#{i}" for i in ticks])
        sel.set_xlim(-0.42, 4.45)
        sel.set_title("Selected positions   /   P95 (µs)", loc="left", fontsize=11)
        sel.margins(y=0.33)
    fig.text(
        0.04,
        0.038,
        "Each frame has the same deadline within a burst. The chart includes time spent waiting for the publisher to make earlier send calls.",
        color=MUTED,
        fontsize=10.5,
    )
    save(fig, folder / "burst.png")


def sustain(folder, rows):
    data = {r["trial"]: r for r in rows if r["phase"] == "sustain"}
    if not data:
        return
    windows = read(folder, "windows")
    fig = make(
        13.5,
        8.5,
        "04    Tail latency over a full minute",
        "One point per 100 ms of scheduled input   ·   10,000 frames per window   ·   Logarithmic vertical axis",
    )
    gs = fig.add_gridspec(2, 1, left=0.082, right=0.96, top=0.775, bottom=0.146, hspace=0.41)
    for j, (k, title) in enumerate(
        [
            ("p999_us", "Actual send to Feed receive"),
            ("send_book999_us", "Actual send to order book update"),
        ]
    ):
        ax = fig.add_subplot(gs[j])
        axis(ax, "both")
        for key, row in data.items():
            v = [float(r[k]) for r in windows if r["trial"] == key]
            col = color(row["variant"])
            label = LABEL.get(row["variant"], row["variant"])
            ax.plot(np.arange(1, len(v) + 1) / 10, v, color=col, lw=1.1, alpha=0.9, label=label)
            ix = int(np.argmax(v))
            x_peak = (ix + 1) / 10
            ax.scatter([x_peak], v[ix], color=col, s=23, zorder=4)
            ax.annotate(
                f"{v[ix]:.2f} µs",
                (x_peak, v[ix]),
                xytext=(8 if x_peak < 54 else -8, 0),
                textcoords="offset points",
                va="center",
                ha="left" if x_peak < 54 else "right",
                weight="bold",
                color=col,
                fontsize=9,
                bbox=dict(pad=1, fc="#fafcfd", ec="none", alpha=0.9),
            )
        ax.set_yscale("log")
        ax.set_title(title, loc="left", fontsize=13, pad=9)
        ax.set_xlim(0, 60)
        ax.set_ylabel("Window P99.9 (µs)")
        ax.set_xticks(np.arange(0, 61, 5))
        ax.yaxis.set_major_formatter(ScalarFormatter())
        ax.legend(
            ncols=len(data),
            loc="lower right",
            bbox_to_anchor=(1, 1),
            frameon=False,
            fontsize=10,
        )
        if j:
            ax.set_xlabel("Time in each independent run (seconds)")
    fig.text(
        0.04,
        0.035,
        "The three runs were independent. Each label shows the largest P99.9 observed in a single 100 ms window on that line.",
        color=MUTED,
        fontsize=10.5,
    )
    save(fig, folder / "sustain.png")


def compare(folder, rows):
    data = [r for r in rows if r["phase"] in ("confirm", "sustain")]
    if not data:
        return
    names = order(data)
    fig = make(
        13.7,
        8,
        "Qbook    /    From a published frame to an updated order book",
        "ZeroMQ TCP loopback    ·    100,000 frames/s    ·    Every frame checked through Parquet    ·    Lower latency is better",
    )
    grid = fig.add_gridspec(
        2, 3, left=0.07, right=0.97, top=0.735, bottom=0.15, hspace=0.64, wspace=0.22
    )
    for j, phase in enumerate(("confirm", "sustain")):
        chosen = [r for r in data if r["phase"] == phase]
        group = order(chosen)
        if not group:
            continue
        for i, (key, title) in enumerate(
            [
                ("mean_us", "Mean · send to Feed"),
                ("p999_us", "P99.9 · send to Feed"),
                ("send_book999_us", "P99.9 · send to Book"),
            ]
        ):
            ax = fig.add_subplot(grid[j, i])
            axis(ax, "y")
            hi = 0.0
            for n, name in enumerate(group):
                values = [float(r[key]) for r in chosen if r["variant"] == name]
                med = st.median(values)
                hi = max(hi, *values)
                c = color(name)
                ax.bar([n], [med], color=c, width=0.57, alpha=0.86)
                if len(values) > 1:
                    ax.scatter(
                        n + np.linspace(-0.12, 0.12, len(values)),
                        values,
                        color=INK,
                        s=25,
                        edgecolor="white",
                        linewidth=0.8,
                        zorder=3,
                    )
                ax.annotate(
                    f"{med:.3f}",
                    (n, max(values)),
                    xytext=(0, 7),
                    textcoords="offset points",
                    ha="center",
                    weight="bold",
                    color=c,
                )
            ax.set_xticks(range(len(group)), group)
            ax.set_ylim(0, 1.27 * hi)
            ax.set_xlim(-0.58, len(group) - 0.42)
            ax.set_title(title, loc="left", fontsize=12, pad=9)
            if not i:
                ax.set_ylabel("Microseconds")
    fig.text(
        0.043,
        0.811,
        "30 s   /   dots = individual runs, bars = median across runs",
        color=MUTED,
        weight="bold",
        fontsize=12,
    )
    fig.text(
        0.043,
        0.445,
        "60 s   /   one new run per configuration",
        color=MUTED,
        weight="bold",
        fontsize=12,
    )
    fig.text(
        0.043,
        0.037,
        "     ·     ".join(f"{n} = {LABEL.get(n,n)}" for n in names),
        color=MUTED,
        fontsize=10.5,
    )
    save(fig, folder / "overview.png")


def fastest(folder, rows):
    data = [r for r in rows if r["phase"] == "sustain"]
    if not data:
        return
    names = order(data)
    fig = make(
        12,
        6.6,
        "Fastest observed frames    /    60 seconds per run",
        "Actual send to Feed receive   ·   Numbers label the measured latency at each percentile",
    )
    axis0 = fig.add_axes([0.15, 0.27, 0.79, 0.41])
    axis(axis0)
    for i, key in enumerate(("min_us", "p1_us", "p5_us")):
        xs = [median([r for r in data if r["variant"] == v], key) for v in names]
        ys = np.arange(len(names)) + (i - 1) * 0.235
        axis0.scatter(xs, ys, color=COLORS[i], s=65, label=("Minimum", "P1", "P5")[i], zorder=4)
        for x, y in zip(xs, ys):
            axis0.annotate(
                f"{x:.3f} µs",
                (x, y),
                xytext=(10, 0),
                textcoords="offset points",
                color=COLORS[i],
                va="center",
                weight="bold" if i == 0 else "normal",
            )
    axis0.set_xlim(0, max(float(r["p5_us"]) for r in data) * 1.17)
    axis0.set_ylim(len(names) - 0.5, -0.5)
    axis0.set_yticks(range(len(names)), [LABEL.get(v, v) for v in names])
    axis0.legend(ncols=3, loc="lower left", bbox_to_anchor=(0, 1), frameon=False)
    axis0.set_xlabel("Microseconds")
    fig.text(
        0.045,
        0.068,
        "The minimum describes one observed frame. P1 covers the fastest 1% and P5 the fastest 5%. None of them is a guarantee.",
        color=MUTED,
        fontsize=10,
    )
    save(fig, folder / "fastest.png")


def caps(folder, rows):
    data = {r["trial"]: r for r in rows if r["phase"] == "burst" and int(r["burst"]) == 100}
    if not any(r["variant"] == "T1" for r in data.values()):
        return
    byname = defaultdict(list)
    for p in read(folder, "positions"):
        if p["trial"] in data:
            byname[data[p["trial"]]["variant"], int(p["position"])].append(float(p["p95_us"]))
    fig = make(
        13.4,
        7.4,
        "Earlier first writes    /    first 20 frames of a 100-frame burst",
        "Median P95 from scheduled time to order book update   ·   Compare positions on both sides of each cap",
    )
    gs = fig.add_gridspec(1, 2, left=0.075, right=0.965, top=0.72, bottom=0.19, wspace=0.22)
    for j, profiles in enumerate((("A", "T1", "T4", "T8", "T16"), ("A", "D8", "T8", "D8+T8"))):
        ax = fig.add_subplot(gs[j])
        axis(ax, "both")
        for k, name in enumerate(profiles):
            if not byname[name, 1]:
                continue
            x = np.arange(1, 21)
            v = [st.median(byname[name, i]) for i in x]
            ax.plot(
                x,
                v,
                label=name,
                color={
                    "A": BLUE,
                    "D8": TEAL,
                    "D8+T8": PURPLE,
                    "T1": "#795738",
                    "T4": "#ae3c72",
                    "T8": GOLD,
                    "T16": "#009485",
                }[name],
                marker="o",
                ms=4,
                lw=1.9,
            )
        ax.set_ylim(bottom=0)
        ax.set_xticks([1, 2, 4, 5, 8, 9, 12, 16, 17, 20])
        ax.set_xlabel("Frame position")
        ax.set_ylabel("P95 (µs)")
        ax.legend(
            ncols=5,
            fontsize=10,
            loc="lower left",
            bbox_to_anchor=(-0.04, 1),
            frameon=False,
            columnspacing=1,
        )
        ax.set_title(
            ("How large should the first write be?", "Combining direct polling and a cap of 8")[
                j
            ],
            loc="left",
            pad=41,
            fontsize=12,
        )
    fig.text(
        0.043,
        0.048,
        "T1, T4, T8 and T16 cap the first write after an idle restart. D8 checks the published cursor up to 8 times between epoll calls.",
        fontsize=10.3,
        color=MUTED,
    )
    save(fig, folder / "caps.png")


def anomaly(folder, rows):
    cases = [r for r in rows if r["phase"] == "burst" and int(r["over1ms_n"]) > 0]
    if not cases:
        return
    row = max(cases, key=lambda r: int(r["over1ms_n"]))
    key = row["trial"]
    windows = [w for w in read(folder, "windows") if w["trial"] == key]
    waiting = [r for r in read(folder, "scheduling") if r["trial"] == key and r["rq_ms"]]
    if not waiting:
        return
    fig = make(
        13.2,
        8.5,
        "When a burst takes milliseconds",
        key
        + "   ·   Each panel covers the same run. Scheduling and latency use different window boundaries.",
    )
    grid = fig.add_gridspec(3, 1, left=0.097, right=0.96, top=0.78, bottom=0.143, hspace=0.32)
    x = np.arange(len(windows)) / 10
    for i in range(3):
        ax = fig.add_subplot(grid[i])
        axis(ax, "both")
        if i < 2:
            values = [float(w[("p999_us", "over1ms_n")[i]]) for w in windows]
            if not i:
                ax.stairs(values, np.r_[x, len(x) / 10], color=BLUE, linewidth=2, baseline=None)
                ax.set_ylabel("Receive P99.9 (µs)")
            else:
                ax.bar(x + 0.05, values, width=0.078, color=GOLD)
                ax.set_ylabel("To book > 1 ms\n(frames)")
            peak = int(np.argmax(values))
            ax.text(
                x[peak] + 0.05,
                max(values) * 1.085,
                f"{max(values):,.2f}" if not i else f"{int(max(values)):,}",
                ha="center",
                weight="bold",
            )
            ax.set_ylim(0, max(values) * 1.35)
        else:
            for j, (thread, label) in enumerate(
                (
                    ("pub", "Publisher"),
                    ("pub_io", "TX I/O"),
                    ("sub_io", "RX I/O"),
                    ("feed", "Feed"),
                )
            ):
                points = [r for r in waiting if r["role"] == thread]
                if not points:
                    continue
                for k, v in enumerate(points):
                    ax.hlines(
                        float(v["rq_ms"]),
                        float(v["start_ms"]) / 1000,
                        float(v["end_ms"]) / 1000,
                        label=label if not k else None,
                        color=COLORS[j],
                        lw=3,
                    )
            ax.set_ylabel("Run queue wait\n(ms / sample)")
            ax.legend(ncols=4, loc="upper center", fontsize=9, frameon=False)
            ax.set_xlabel("Time after measurement starts (s)")
        ax.set_xlim(0, len(x) / 10)
    fig.text(
        0.035,
        0.043,
        "Wait measures runnable time without a CPU. Segments are sample totals. Coincidence in a window does not establish per-frame causality.",
        color=MUTED,
        fontsize=10,
    )
    save(fig, folder / "spikes.png")


def page(folder, rows):
    def tab(data, keys, labels):
        if not data:
            return ""
        if len(keys) != len(labels):
            raise ValueError("列名与数据列数量不同")
        s = (
            "<div class='scroll'><table><thead><tr>"
            + "".join("<th>" + escape(x) + "</th>" for x in labels)
            + "</tr></thead><tbody>"
        )
        for row in data:
            s += "<tr>"
            for key in keys:
                value = row.get(key, "")
                if value and key not in (
                    "variant",
                    "phase",
                    "trial",
                    "role",
                    "function",
                    "library",
                    "stage",
                    "status",
                    "reference",
                    "metric",
                    "max_wait_role",
                ):
                    value = f"{float(value):,.3f}".rstrip("0").rstrip(".")
                s += "<td>" + escape(value or "—") + "</td>"
            s += "</tr>"
        return s + "</tbody></table></div>"

    def picture(name):
        if not (folder / name).exists():
            return ""
        return f"<a href='{name}'><img src='{name}' alt='{name}'></a>"

    text = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Qbook · 发送与接收之间</title><style>
body{background:#edf3f6;color:#12334c;font:16px/1.75 system-ui,sans-serif;margin:0}
main{margin:auto;max-width:1250px;padding:22px 4vw 60px}
article{background:white;border-radius:15px;margin:20px auto;padding:1.3em 2em}
small,a{color:#00796f;font-weight:650}a{margin-right:1em}h1,h2{line-height:1.3}img{width:100%;height:auto}
.scroll{overflow:auto;margin-top:16px}table{border-collapse:collapse;width:100%;font-size:14px;font-variant-numeric:tabular-nums}
th,td{white-space:nowrap;text-align:right;padding:7px 10px;border-bottom:1px solid #e0e8ef}th:first-child,td:first-child{text-align:left}
th{color:#fafcfd;background:#12334c}tr:nth-child(even){background:#f3f7fa}tr:hover{background:#d6f0ec}summary{cursor:pointer;font-weight:bold}
</style><main><small>QBOOK　/　MBO　/　100 个品种　/　SEED 42　/　RELEASE</small>
<h1>一条行情在 ZeroMQ 里花了多少时间？</h1>
<p>发布者和 Qbook 是同机的两个进程，走 TCP 回环。每秒计划发送 10 万条。通信从实际调用发送前开始，到 Feed 收到完整帧为止。到 Book 还包含解码、排队和更新订单簿。每轮同时运行 Writer，关闭后读回五份 Parquet 文件，写盘时间没有算进这两段延迟。</p>"""
    text += f'<p>完成 {len(rows)} 轮，计时 {sum(int(r["n"]) for r in rows):,} 条，共读回核对 {sum(int(r["verified"]) for r in rows):,} 条，包含初始建簿、预热和保护窗口。达标 {sum(r["status"]=="OK" for r in rows)} 轮。表内延迟以微秒计，其他单位见图中标注。每 100% CPU 代表一个逻辑核的时间。</p>'
    keys = [
        "phase",
        "variant",
        "ok",
        "min_us",
        "p1_us",
        "p5_us",
        "mean_us",
        "p50_us",
        "p99_us",
        "p999_us",
        "p9999_us",
        "max_us",
        "send_book_mean_us",
        "send_book999_us",
        "plan_book999_us",
        "total_cpu",
    ]
    labels = [
        "阶段",
        "方案",
        "轮数",
        "最低",
        "P1",
        "P5",
        "均值",
        "P50",
        "P99",
        "P99.9",
        "P99.99",
        "最高",
        "到 Book 均值",
        "到 Book P99.9",
        "计划到 Book P99.9",
        "CPU %",
    ]
    sums = read(folder, "summary")

    def summary(phases):
        return tab([r for r in sums if r["phase"] in phases], keys, labels)

    if (folder / "interruptions.csv").exists():
        discarded = read(folder, "interruptions")
        text += f"<p>另有 {len(discarded)} 次未完成的启动，已单独保留并按原参数重跑，未将部分结果作为样本。详见 interruptions.csv。</p>"
    text += "<article><h2>先看实际收益</h2><p>REF 是上轮 V3+V6 原样重跑。A 保留同样的等待策略，和候选方案共用实验程序、开关和计数器。先和 A 比较机制，再回头看 REF。图中每个点代表一轮，表中各列取有效轮次的中位数，最低值也按轮汇总。</p>"
    text += picture("overview.png") + summary(["confirm", "sustain"])
    long_rows = [r for r in rows if r["phase"] in ("confirm", "sustain")]
    long_view = []
    for phase in ("confirm", "sustain"):
        for name in order([r for r in long_rows if r["phase"] == phase]):
            same = [
                r
                for r in long_rows
                if r["phase"] == phase and r["variant"] == name and r["status"] == "OK"
            ]
            if not same:
                continue
            long_view.append(
                dict(
                    phase=phase,
                    variant=name,
                    n=sum(int(r["n"]) for r in same),
                    notifications=sum(int(r["notify_notify_timed"]) for r in same),
                    early=min(float(r["min_us"]) for r in same),
                    p9999=median(same, "p9999_us"),
                    slow=sum(int(r["over1ms_n"]) for r in same),
                    worst=max(float(r["send_book_max_us"]) for r in same),
                )
            )
    if long_view:
        text += "<p>再看极少数慢行情。这里的最低和最高取组内实测极值，通知和超过 1 毫秒的条数按组求和，P99.99 仍然是各轮分位数的中位数。confirm 是三次 30 秒，sustain 是一次 60 秒。把两个阶段分开比较。</p>"
        text += tab(
            long_view,
            ["phase", "variant", "n", "notifications", "early", "p9999", "slow", "worst"],
            [
                "阶段",
                "版本",
                "行情条数",
                "正式期发送通知",
                "通信最低",
                "通信 P99.99",
                "到 Book 超 1 ms 条数",
                "到 Book 最高",
            ],
        )
    if (folder / "changes.csv").exists():
        selected = [
            d
            for d in read(folder, "changes")
            if d["phase"] == "confirm"
            and d["reference"] == "A"
            and d["metric"]
            in ("mean_us", "p99_us", "p999_us", "send_book999_us", "plan_book999_us")
        ]
        if selected:
            for d in selected:
                d["metric"] = {
                    "mean_us": "通信均值",
                    "p99_us": "通信 P99",
                    "p999_us": "通信 P99.9",
                    "send_book999_us": "实际发送到 Book P99.9",
                    "plan_book999_us": "计划到 Book P99.9",
                }[d["metric"]]
            text += "<p>下面把 30 秒长测按轮次配对。变化率用两组中位数计算，负数表示延迟下降。最后三列回看每一对结果，避免一轮特别好的数据掩盖其他轮次。</p>"
            text += tab(
                selected,
                [
                    "variant",
                    "metric",
                    "reference_median",
                    "candidate_median",
                    "median_change_pct",
                    "lower",
                    "best_pair_pct",
                    "worst_pair_pct",
                ],
                ["方案", "指标", "A", "候选", "变化 %", "更快轮数", "最好一对 %", "最差一对 %"],
            )
    text += "</article>"
    text += "<article><h2>改变发送线程和 I/O 线程的交接方式</h2><p>B 先发出手头的数据，随后再确认队列是否为空。C 在确认前额外轮询 2、5 或 12 微秒。D 让发送 I/O 线程直接检查发布位置，每看 8、32 或 128 次就回去处理网络事件。最右列统计每 100 条行情触发的 activate_read 命令，和线程上下文切换是两种计数。T8 限制首批帧数，R2 复用接收缓冲，P 和 L 对比消息池复制与借用。</p>"
    text += picture("screen.png") + summary(["screen", "combo"]) + "</article>"
    text += "<article><h2>重新拆开这几微秒</h2><p>每一条行情用相同序号串起所有时间戳。下图只用额外插桩的诊断轮，比较同组各轮的算术平均数。发送端交接包含发布、通知和取帧，写到读包含系统调用、缓冲、回环和调度，不能把它当成纯网络耗时。各段的 P99.9 不能直接相加。</p>"
    text += picture("segments.png") + summary(["aa", "probe", "parts"]) + "</article>"
    text += "<article><h2>成批到达时，第一条和最后一条分别等了多久？</h2><p>T8 只限制发送 I/O 从空闲恢复后的第一次写入，最多拿 8 条。没有凑够 8 条也会立即写。横轴是同一批内的序号，纵轴是从这一批共同的计划时刻到更新订单簿的 P95。观察第 8、9 条附近是否产生新的等待，再看最后一条是否变慢。</p>"
    text += "<p>另一个容易混淆的地方是 D8 和 T8。D8 的 8 表示最多看 8 次队列后就处理其他事件。T8 的 8 表示从空闲恢复后的第一批最多写出 8 条行情。两者同时打开时，T8 可能在判空前就交回事件循环，导致部分发布通知重新出现。</p>"
    text += (
        picture("burst.png")
        + picture("caps.png")
        + tab(
            [r for r in sums if r["phase"] == "burst"],
            [
                "variant",
                "burst",
                "pos1_p95",
                "pos8_p95",
                "pos9_p95",
                "pos100_p95",
                "pos1000_p95",
                "plan_book999_us",
                "spill_pct",
            ],
            [
                "方案",
                "批大小",
                "#1",
                "#8",
                "#9",
                "#100",
                "#1000",
                "计划到 Book P99.9",
                "跨批 %",
            ],
        )
        + "</article>"
    )
    if (folder / "burst-positions.csv").exists():
        positions = {
            (r["variant"], int(r["position"])): r
            for r in read(folder, "burst-positions")
            if int(r["burst"]) == 100
        }
        jumps = []
        for v, i in [("T1", 1), ("T4", 4), ("T8", 8), ("T16", 16), ("D8+T8", 8)]:
            if (v, i) in positions:
                at = lambda j: positions[v, j]["median_p95_us"]
                jumps.append(
                    dict(
                        variant=v,
                        cap=i,
                        end=at(i),
                        after=i + 1,
                        value=at(i + 1),
                        jump=float(at(i + 1)) - float(at(i)),
                        last=at(100),
                    )
                )
        if jumps:
            text += "<article><h2>先写几条，延迟就在哪个位置跳升？</h2><p>按每批 100 条取同一位置的 P95，再取三轮中位数。首批上限只控制发送端的一次写入，不保证 TCP 在接收端形成相同大小的数据块。</p>"
            text += (
                tab(
                    jumps,
                    ["variant", "cap", "end", "after", "value", "jump", "last"],
                    [
                        "方案",
                        "首批上限",
                        "上限处 P95",
                        "下一条序号",
                        "下一条 P95",
                        "差值",
                        "第 100 条 P95",
                    ],
                )
                + "</article>"
            )
    text += "<article><h2>降低分配与复制次数是否值得？</h2><p>R2 使用两个备用块。分配次数按每百万次缓冲申请折算，覆盖整个进程生命周期。P 和 L 使用相同消息池，L 省去一次消息内容复制，借用的内存在最后一份引用释放后才可以归还。只看 P 和 L 的差异才能更接近这一步本身的影响。</p>"
    diag = [
        dict(r, malloc_ns=int(r["v9_alloc_ns"]) / int(r["v9_calls"]))
        for r in rows
        if r["phase"] == "memory"
    ]
    text += tab(
        diag,
        ["trial", "v9_calls", "v9_allocs", "v9_hits", "v9_fallback", "malloc_ns"],
        [
            "诊断轮",
            "缓冲申请",
            "实际 malloc",
            "备用命中",
            "备用全忙",
            "分摊 malloc 时间 ns/申请",
        ],
    )
    text += "<p>下表关闭了内部计时。生成线程 CPU 包括预编码和生产者等待的处理器开销，send 时间包含在通信延迟中，两项不能相加。</p>"
    text += (
        tab(
            [
                r
                for r in sums
                if r["phase"] == "screen" and r["variant"] in ("A", "R2", "P", "L")
            ],
            [
                "variant",
                "alloc_per_million",
                "generator_ns_per_frame",
                "call_mean_us",
                "mean_us",
                "p999_us",
                "plan_book999_us",
            ],
            [
                "方案",
                "分配次数 / 百万",
                "生成线程 ns/条",
                "send 调用均值",
                "通信均值",
                "通信 P99.9",
                "计划到 Book P99.9",
            ],
        )
        + "</article>"
    )
    text += (
        "<article><h2>长时间运行时有没有突然变慢？</h2><p>横轴是各自独立运行的时间，两条线在同一秒出现的波动没有因果联系。纵轴使用对数刻度，每个点表示 100 毫秒内最慢的千分之一附近的延迟，和整轮 P99.9 分开看。</p>"
        + picture("sustain.png")
        + picture("fastest.png")
        + "</article>"
    )
    if (folder / "slow-episodes.csv").exists():
        failures = read(folder, "slow-episodes")
        complete = [r for r in rows if r["phase"] in ("confirm", "sustain")]
        text += "<article><h2>为什么还要单独看超过 1 毫秒的行情？</h2><p>每次 30 秒长测有 300 万条行情，P99.9 后面还有约 3,000 条。即使其中几百条晚了 1 毫秒，P99.9 也未必能展示出这段停顿。下表按连续序号找到每轮最慢的那条，把它的通信时间和接收后的处理时间放在同一行。</p>"
        detail = []
        for r in complete:
            candidates = [w for w in failures if w["trial"] == r["trial"]]
            least = max(candidates, key=lambda w: float(w["total_us"]), default={})
            detail.append(dict(r, **{k: v for k, v in least.items() if k != "trial"}))
        text += tab(
            detail,
            [
                "trial",
                "send_book999_us",
                "send_book_max_us",
                "over1ms_n",
                "over1ms_ppm",
                "scheduled_ms",
                "comm_us",
                "after_us",
                "max_wait_role",
                "max_wait_ms",
            ],
            [
                "轮次",
                "到 Book P99.9",
                "最大值",
                ">1 ms 条数",
                "每百万条",
                "计划时刻 ms",
                "通信",
                "接收后",
                "同期等待最长",
                "累计等 CPU 毫秒",
            ],
        )
        text += "<p>只对超过 1 毫秒的行填写后五列。最后两列只看发布、发送 I/O、接收 I/O 和 Feed 四个线程，按计划时刻匹配各自约 100 毫秒的 CPU 调度采样。它们不包含 Book 或 Writer 的调度等待，累计值不等于某一条行情的等待时间。完整连续区间在 slow-episodes.csv 中。</p></article>"
    if (folder / "spikes.png").exists():
        text += (
            "<article><h2>哪一段突然慢了？</h2><p>这里选取突发实验中从实际发送到 Book 超过 1 毫秒的行情最多的一轮。上图是每个 100 毫秒窗口的通信 P99.9，中图是超过 1 毫秒的行情数。下图的每段线表示一次调度采样里已经可以运行、却没拿到 CPU 的累计时间。两组窗口边界略有差异，时间接近只能作为线索。</p>"
            + picture("spikes.png")
            + "</article>"
        )
    if (folder / "perf-stat.csv").exists():
        perf = read(folder, "perf-stat")
        text += "<article><h2>CPU 正在执行什么？</h2><p>只在单独的两轮启用 Perf。每轮计时 5 秒，pub 是发布线程，pub_io、sub_io 分别是发送、接收 I/O，feed 负责把帧交给业务层。IPC 表示平均每个 CPU 周期完成的指令数，包含空转时间。硬件通用 cache-misses 在本环境不可用。详见 perf-stat.csv 和 hotspots.csv。</p>"
        text += tab(
            perf,
            [
                "trial",
                "role",
                "tid",
                "cycles",
                "instructions",
                "ipc",
                "context_switches",
                "samples",
            ],
            ["轮次", "线程", "TID", "周期", "指令", "IPC", "切换次数", "用户态样本数"],
        )
        text += "<p>下面是每个线程按采样数排名第一的可解析函数和未识别样本占比，分母保留该线程所有用户态样本。采样落在某个函数里，只能说明 CPU 在这个位置执行过。不能直接把这个比例套用到行情延迟上。</p>"
        hot = read(folder, "hotspots")
        visible = []
        for r in perf:
            leaves = [v for v in hot if v["trial"] == r["trial"] and v["role"] == r["role"]]
            known = [x for x in leaves if x["function"] != "[unknown]"]
            if known:
                winner = max(known, key=lambda x: int(x["samples"]))
                visible.append(
                    dict(
                        winner,
                        unknown=sum(
                            float(x["pct"]) for x in leaves if x["function"] == "[unknown]"
                        ),
                    )
                )
        text += (
            tab(
                visible,
                ["trial", "role", "unknown", "pct", "function"],
                ["轮次", "线程", "未识别 %", "首位函数 %", "函数"],
            )
            + "</article>"
        )
    text += "<article><h2>检查每一轮</h2><details><summary>展开全部独立测量</summary>"
    text += (
        tab(
            rows,
            [
                "trial",
                "status",
                "n",
                "mean_us",
                "p99_us",
                "p999_us",
                "send_book999_us",
                "total_cpu",
                "notify_pct",
            ],
            [
                "轮次",
                "状态",
                "计时条数",
                "通信均值",
                "通信 P99",
                "通信 P99.9",
                "到 Book P99.9",
                "CPU %",
                "通知 / 百条",
            ],
        )
        + "</details><p>"
    )
    for file in sorted(folder.glob("*.csv")):
        text += f"<a href='{file.name}'>{file.stem}</a> "
    text += "</p></article></main></html>"
    (folder / "index.html").write_text(text)


def render(folder):
    rows = read(folder, "trials")
    valid = [r for r in rows if r["status"] == "OK"]
    screen(folder, valid)
    parts(folder, valid, read(folder, "segments"))
    burst(folder, valid)
    compare(folder, valid)
    sustain(folder, valid)
    fastest(folder, valid)
    caps(folder, valid)
    anomaly(folder, valid)
    page(folder, rows)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    render(p.parse_args().folder)
