"""从汇总和样本 CSV 独立重绘同机 TCP 行情通信对照图。"""

import argparse
import csv
import math
from collections import defaultdict
from pathlib import Path
from statistics import median

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.colors import LinearSegmentedColormap, LogNorm
from matplotlib.patches import Rectangle
import numpy as np

INK, GRAY = "#132F46", "#465E73"
TEAL, BLUE, ORANGE = "#006E63", "#2853A4", "#A1440C"
GROUPS = {
    "iso": ("Isolated SUB", TEAL),
    "full": ("Full Qbook", BLUE),
    "spin": ("SUB + PAUSE", ORANGE),
}
PHASE = {"pilot": "Even", "burst": "Burst", "formal": "Formal", "confirm": "Long"}


def read(path):
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def number(x):
    if x is None or x.strip() in {"", "N/A", "None"}:
        return math.nan
    return float(x)


def rate(v):
    return f"{v/1e6:g}M" if v >= 1e6 else f"{v/1000:g}k" if v >= 1000 else str(v)


def canvas(height, title, subtitle):
    fig = plt.figure(figsize=(16, height), facecolor="white")
    ax = fig.add_axes([0, 0, 1, 1], xlim=(0, 16), ylim=(height, 0))
    ax.axis("off")
    ax.text(
        0.45,
        0.36,
        "QBOOK    /    ZEROMQ    +    TCP LOOPBACK",
        size=10,
        weight="bold",
        color=TEAL,
    )
    ax.text(0.43, 0.80, title, size=22, weight="bold")
    ax.text(0.45, 1.13, subtitle, size=11, color=GRAY)
    return fig, ax


def save(fig, path):
    fig.savefig(path, dpi=150, facecolor="white")
    plt.close(fig)


def grouped(rows, phases):
    # 每轮各自计算分位数，再跨轮取中位数。禁止合并不同负载、节奏或测试时长。
    by_key = defaultdict(list)
    for r in rows:
        if r["phase"] in phases:
            key = (
                phases.index(r["phase"]),
                int(r["rate"]),
                int(r["burst"]),
                int(r["n"]),
                list(GROUPS).index(r["group"]),
            )
            by_key[key].append(r)
    return [by_key[k] for k in sorted(by_key)]


def table(ax, y, title, batches, fields):
    if not batches:
        return y
    step = 0.345
    ax.text(0.45, y, title, weight="bold", size=13)
    y += 0.37
    ax.text(0.54, y, "Traffic", color=GRAY, weight="bold", size=10)
    ax.text(2.40, y, "Receiver", color=GRAY, weight="bold", size=10)
    width = 11.5 / len(fields)
    for j, (_, name) in enumerate(fields):
        ax.text(
            4.04 + (j + 0.5) * width, y, name, ha="center", color=GRAY, size=10, weight="bold"
        )
    y += 0.30
    last, alternate = None, False
    for batch in batches:
        r = batch[0]
        phase, v, speed = r["phase"], r["group"], int(r["rate"])
        key = phase, speed, r["burst"]
        if key != last:
            alternate = not alternate
            last = key
        if alternate:
            ax.add_patch(Rectangle((0.45, y - step / 2), 15.1, step, color="#F0F5F7", lw=0))
        label, color = GROUPS[v]
        ax.text(0.54, y, f"{PHASE[phase]}  {rate(speed)}/s", size=10.6, va="center")
        ax.text(2.40, y, label, va="center", weight="bold", size=10.6, color=color)
        for j, (field, _) in enumerate(fields):
            vals = [number(row[field]) for row in batch] if field else [len(batch)]
            x = median(vals) if all(map(math.isfinite, vals)) else math.nan
            text = "—"
            if math.isfinite(x):
                text = (
                    str(x)
                    if not field
                    else f"{x:.1f}%" if field.endswith("_cpu") else f"{x:,.3f}"
                )
            if text != "—" and field in {"p99_us", "p999_us"}:
                # 仅标记列，颜色不承担定量含义。
                ax.add_patch(
                    Rectangle(
                        (4.04 + j * width + 0.02, y - step / 2 + 0.01),
                        width - 0.04,
                        step - 0.02,
                        color=color,
                        alpha=0.11,
                        lw=0,
                    )
                )
            ax.text(
                4.04 + (j + 0.5) * width,
                y,
                text,
                size=10.7,
                va="center",
                ha="center",
                weight="bold" if field in {"min_us", "p99_us", "p999_us"} else "normal",
            )
        y += step
    return y + 0.32


def overview(root, rows):
    pilots = grouped(rows, ["pilot", "burst"])
    formal = grouped(rows, ["formal", "confirm"])
    sections = bool(pilots) + 2 * bool(formal)
    height = 2.15 + sections * 0.99 + 0.345 * (len(pilots) + 2 * len(formal))
    fig, ax = canvas(
        height,
        "How long does a message take to reach the subscriber?",
        "Microseconds from send call entry to successful receive return. Scheduled P99 starts at the planned send time. Values are medians across valid runs.",
    )
    y = table(
        ax,
        1.61,
        "Screening by input rate and arrival pattern",
        pilots,
        [
            ("min_us", "Min"),
            ("p1_us", "P1"),
            ("p5_us", "P5"),
            ("mean_us", "Mean"),
            ("p50_us", "P50"),
            ("p99_us", "P99"),
            ("p999_us", "P99.9"),
            ("scheduled99_us", "Sched. P99"),
        ],
    )
    y = table(
        ax,
        y,
        "Repeated and sustained measurements",
        formal,
        [
            (None, "Runs"),
            ("min_us", "Min"),
            ("p1_us", "P1"),
            ("p5_us", "P5"),
            ("mean_us", "Mean"),
            ("p50_us", "P50"),
            ("p99_us", "P99"),
            ("p999_us", "P99.9"),
            ("scheduled99_us", "Sched. P99"),
        ],
    )
    y = table(
        ax,
        y,
        "Publisher timing and thread CPU use",
        formal,
        [
            ("late99_us", "Late P99"),
            ("call99_us", "Send P99"),
            ("pub_cpu", "Publisher"),
            ("pub_io_cpu", "PUB I/O"),
            ("sub_io_cpu", "SUB I/O"),
            ("feed_cpu", "Receiver"),
            ("book_cpu", "Book"),
            ("spin_cpu", "Extra spin"),
        ],
    )
    sizes = sorted({int(r["burst"]) for r in rows if r["phase"] == "burst"})
    note = "Burst size " + ", ".join(f"{n:,}" for n in sizes) + ".   " if sizes else ""
    if any(r["group"] == "spin" for r in rows):
        note += "SUB + PAUSE adds a separate spinning thread.   "
    if formal:
        note += "Late is the delay before calling send. Send measures the call duration."
    ax.text(
        0.45,
        height - 0.43,
        note,
        color=GRAY,
        size=10,
    )
    ax.text(
        0.45,
        height - 0.17,
        "Only successful runs are shown. Entry-probe controls are excluded. Dashes mark missing values. CPU uses one logical processor as 100%.",
        color=GRAY,
        size=10,
    )
    save(fig, root / "overview.png")


def tails(root, rows):
    runs = sorted(
        (r for r in rows if r["phase"] in {"formal", "confirm"}),
        key=lambda r: (r["phase"] == "confirm", list(GROUPS).index(r["group"]), int(r["rep"])),
    )
    if not runs:
        return
    # 每行的时间原点和终点属于自己的测量窗口，绝不拼接不同轮次。
    windows = defaultdict(dict)
    for item in read(root / "windows.csv"):
        bins = windows[item["trial"]]
        index = int(item["index"])
        if index in bins:
            raise ValueError("100 ms 时间片重复")
        bins[index] = int(item["over100"])
    step = 0.49
    height = 3.60 + step * len(runs)
    fig, ax = canvas(
        height,
        "Do slow messages arrive in clusters?",
        "Each row is an independent run. Color counts messages above 100 µs in each 100 ms window, grouped by scheduled send time.",
    )
    for x, name in [
        (0.53, "Receiver"),
        (2.45, "Run"),
        (3.65, "P99 (µs)"),
        (5.0, "P99.9 (µs)"),
        (6.32, "Before"),
        (7.55, ">100 µs"),
        (11.51, "Scheduled send time in 100 ms windows"),
        (15.18, "Time"),
    ]:
        ax.text(
            x,
            1.68,
            name,
            weight="bold",
            size=10,
            ha="left" if x == 0.53 else "center",
            color=GRAY,
        )
    peak = max(max(windows[r["trial"]].values()) for r in runs)
    norm = LogNorm(1, max(2, peak))
    cmap = LinearSegmentedColormap.from_list(
        "slow", ["#9DD9D3", "#00756E", "#14304D", "#BD4711"]
    )
    cmap.set_bad("#EEF2F6")
    for j, r in enumerate(runs):
        bins = windows[r["trial"]]
        n = len(bins)
        if not n or min(bins) != 0 or max(bins) != n - 1 or min(bins.values()) < 0:
            raise ValueError("100 ms 时间片有缺失或计数异常")
        y = 2.02 + step * j
        label, color = GROUPS[r["group"]]
        ax.text(0.53, y, label, weight="bold", va="center", size=11, color=color)
        ax.text(
            2.45,
            y,
            "Long" if r["phase"] == "confirm" else f"#{r['rep']}",
            size=11,
            color=color,
            va="center",
            ha="center",
        )
        for x, field in [
            (3.65, "p99_us"),
            (5.0, "p999_us"),
            (6.32, "tail_before_pct"),
            (7.55, "over100_pct"),
        ]:
            v = number(r.get(field))
            fmt = ".1f" if field == "tail_before_pct" else ",.3f"
            value = (
                format(v, fmt) + ("%" if field.endswith("pct") else "")
                if math.isfinite(v)
                else "—"
            )
            ax.text(
                x,
                y,
                value,
                ha="center",
                va="center",
                size=11,
                weight="bold" if field == "p999_us" else "normal",
            )
        counts = np.array([[bins[i] for i in range(n)]])
        ax.imshow(
            np.ma.masked_equal(counts, 0),
            cmap=cmap,
            norm=norm,
            aspect="auto",
            extent=(8.24, 14.78, y + 0.17, y - 0.17),
            interpolation="nearest",
        )
        ax.text(15.18, y, f"{n/10:g} s", ha="center", va="center", size=11)
    ax.text(
        0.53, height - 1.16, "Slow messages per window", size=10, weight="bold", color=GRAY
    )
    marks = sorted({0, *np.geomspace(1, max(1, peak), 5).round().astype(int)})
    for i, mark in enumerate(marks):
        x = 3.45 + 1.40 * i
        ax.add_patch(
            Rectangle(
                (x, height - 1.316), 0.31, 0.18, color=cmap(norm(mark)) if mark else "#EEF2F6"
            )
        )
        ax.text(x + 0.40, height - 1.16, f"{mark:,}", size=10)
    ax.text(
        0.53,
        height - 0.72,
        "Before = share of total latency in the slowest 0.1% spent before the matching receive call began. This interval may overlap transmission.",
        color=GRAY,
        size=10.5,
    )
    ax.text(
        0.53,
        height - 0.38,
        "The >100 µs column shows the share over the threshold. Timelines run from zero to the duration at right. Gray means zero slow messages. Dashes mean unavailable.",
        color=GRAY,
        size=10.5,
    )
    save(fig, root / "tails.png")


def episode(root, rows):
    # 预先指定独立组 60 秒内最长的连续超阈值段。只展示实例，不拿它估计典型延迟。
    for run in rows:
        if run["group"] != "iso" or run["phase"] != "confirm" or not int(run["longest"]):
            continue
        raw = read(root / run["trial"] / "example.csv")

        def col(name):
            return np.array([int(row[name]) for row in raw], dtype=np.int64)

        x = col("offset")
        total = col("latency_ns") / 1000
        before = np.maximum(0, col("entry_ns") - col("send_ns")) / 1000
        during = total - before
        central = total[(x >= 0) & (x < int(run["longest"]))]
        if np.any(during < 0) or len(central) != int(run["longest"]) or not np.all(central > 100):
            raise ValueError("轨迹与摘要不符")
        seq = int(col("seq")[x == 0][0])
        fig, _ = canvas(
            8.1, "What happens after the first slow message?",
            f"Isolated SUB  /  {rate(int(run['rate']))}/s  /  60 s     •     Longest sequence over 100 µs: {int(run['longest']):,} messages, starting at #{seq:,}.",
        )
        a = fig.add_axes([0.082, 0.23, 0.412, 0.51])
        b = fig.add_axes([0.566, 0.23, 0.408, 0.51])
        a.set_title("A    First messages in the sequence", loc="left", pad=16, weight="bold")
        b.set_title("B    The entire sequence", loc="left", pad=16, weight="bold")
        mask = (x >= 0) & (x < min(6, int(run["longest"])))
        a.bar(x[mask], before[mask], width=.68, color=BLUE)
        a.bar(x[mask], during[mask], bottom=before[mask], width=.68, color=ORANGE)
        a.set_xticks(x[mask])
        a.set_ylim(0, 1.15*max(total[mask]))
        for i, y in zip(x[mask], total[mask]):
            a.annotate(f"{y:,.2f}", (i, y), xytext=(0, 5), textcoords="offset points",
                       ha="center", size=10, weight="bold")
        b.stackplot(x, before, during, colors=[BLUE, ORANGE])
        b.axhline(100, linestyle="--", linewidth=1, color=INK)
        for ax in (a, b):
            ax.set_axisbelow(True)
            ax.grid(axis="y", color="#DEEAEE")
            ax.spines[["top", "right"]].set_visible(False)
            ax.set_xlabel("Message offset from first slow message", labelpad=9)
            ax.set_ylabel("Send to receive (µs)")
        fig.legend(handles=[Rectangle((0, 0), 1, 1, color=BLUE, label="Before entering recv"),
                            Rectangle((0, 0), 1, 1, color=ORANGE, label="During recv, after send began")],
                   loc="lower left", bbox_to_anchor=(0.05, 0.067), ncol=2, frameon=False, fontsize=11)
        fig.text(.053, .037,
                 "Color splits elapsed wall time, not CPU work. A long receive call can include waiting for delivery or waiting to run on the CPU.",
                 color=GRAY, size=11)
        save(fig, root / "episode.png")
        return


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    root = p.parse_args().root
    rows = [
        r for r in read(root / "trials.csv") if r["status"] == "OK" and r["phase"] != "control"
    ]
    if not rows:
        raise ValueError("没有可用轮次")
    plt.rcParams.update({"font.family": "DejaVu Sans", "text.color": INK})
    overview(root, rows)
    tails(root, rows)
    episode(root, rows)


if __name__ == "__main__":
    main()
