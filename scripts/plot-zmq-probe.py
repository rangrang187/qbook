"""只从独立通信诊断 CSV 重绘逐条分段与批次统计，不混入正式性能图。"""

import argparse
import csv
import math
from collections import defaultdict
from pathlib import Path
from statistics import mean

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
import numpy as np

INK, MUTED, TEAL, BLUE = "#122F4B", "#465F75", "#006E64", "#2D4AA8"
STAGES = (
    ("send_pull", "Send start → TX takes frame"),
    ("pull_write", "TX takes frame → write start"),
    ("write_read", "Write start → RX read done"),
    ("read_decode", "RX read done → frame queued"),
    ("decode_flush", "Frame queued → flush start"),
    ("flush_recv", "Flush start → recv returns"),
)


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def load(root):
    trials = root / "trials.csv"
    by_id = {r["trial"]: r for r in read(trials)} if trials.exists() else {}
    groups, rates, seen = defaultdict(list), set(), set()
    for probe in read(root / "probes.csv"):
        key = probe["trial"]
        if key in seen:
            raise ValueError(f"重复诊断记录 {key}")
        seen.add(key)
        row = {**by_id.get(key, {}), **probe}
        if row["variant"] != "base" or row.get("status", "OK") != "OK":
            continue
        if row.get("group", "iso") != "iso":
            raise ValueError("探针只分析独立通信")
        rates.add(int(row.get("rate", 100000)))
        groups[int(row["burst"])].append(row)
    if len(rates) != 1:
        raise ValueError("未找到可用的基线探针数据或包含多个速率")
    return rates.pop(), sorted(groups.items())


def plot(root):
    rate, groups = load(root)
    labels = ["Even" if b == 0 else f"{b:,} / burst" for b, _ in groups]

    def values(key):
        x = np.array([mean(float(r[key]) for r in rows) for _, rows in groups])
        if not np.all(np.isfinite(x)) or np.any(x < 0):
            raise ValueError(f"分段统计不合法 {key}")
        return x

    fig = plt.figure(figsize=(16, 10), facecolor="white")
    fig.text(
        0.04,
        0.952,
        "QBOOK    /    ZEROMQ    /    INSTRUMENTED BASELINE",
        color=TEAL,
        fontsize=11,
        weight="bold",
    )
    fig.text(
        0.04,
        0.903,
        "Where time goes between send and receive",
        color=INK,
        fontsize=23,
        weight="bold",
    )
    runs = ", ".join(
        f"{label}: {len(rows)}" for label, (_, rows) in zip(labels, groups)
    )
    fig.text(
        0.04,
        0.865,
        f"Same-host TCP   /   Isolated receiver   /   {rate:,} messages per second"
        f"   /   Probe runs   {runs}",
        fontsize=11,
        color=MUTED,
    )

    for left, suffix, title in (
        (0.04, "_us", "A    Mean over all messages (µs)"),
        (0.53, "_tail_us", "B    Mean for the slowest 0.1% (µs)"),
    ):
        ax = fig.add_axes((left, 0.488, 0.43, 0.302))
        ax.set_title(title, loc="left", fontsize=14, color=INK, weight="bold", pad=11)
        ax.axis("off")
        grid = np.array([values(stage + suffix) for stage, _ in STAGES])
        sums = grid.sum(axis=0)
        dx = 0.605 / len(groups)
        ax.set(xlim=(0, 1), ylim=(7.9, 0))
        for i, (_, label) in enumerate(STAGES):
            ax.text(0, i + 1.36, label, va="center", fontsize=11, color=INK)
        ax.text(
            0,
            7.4,
            "Send start → recv returns",
            va="center",
            fontsize=11,
            color=INK,
            weight="bold",
        )
        for j, label in enumerate(labels):
            cx = 0.395 + (j + 0.5) * dx
            ax.text(cx, 0.36, label, ha="center", va="center", color=MUTED, fontsize=11)
            for i, x in enumerate(grid[:, j]):
                frac = x / sums[j] if sums[j] else 0
                ax.add_patch(
                    Rectangle(
                        (cx - dx / 2, i + 0.9),
                        dx,
                        0.93,
                        facecolor=plt.cm.BuGn(0.075 + 0.89 * frac),
                        edgecolor="white",
                    )
                )
                ax.text(
                    cx,
                    i + 1.36,
                    f"{x:,.3f}",
                    va="center",
                    ha="center",
                    fontsize=11,
                    color="white" if frac > 0.56 else INK,
                )
            ax.text(
                cx,
                7.4,
                f"{sums[j]:,.3f}",
                va="center",
                ha="center",
                color=TEAL,
                fontsize=12,
                weight="bold",
            )

    for left, title, keys, pct in (
        (
            0.065,
            "C    Mean frames per operation",
            (
                ("frames_per_write", "TX write"),
                ("frames_per_read", "RX read"),
                ("frames_per_flush", "RX flush"),
            ),
            False,
        ),
        (
            0.557,
            "D    How often are frames grouped?",
            (
                ("multi_read_pct", "Reads with ≥2 frames"),
                ("multi_frame_pct", "Frames in those reads"),
            ),
            True,
        ),
    ):
        ax = fig.add_axes((left, 0.153, 0.4, 0.235))
        ax.set_title(title, loc="left", fontsize=14, color=INK, weight="bold", pad=21)
        x = np.arange(len(groups))
        width = 0.73 / len(keys)
        largest = 0
        for j, (key, name) in enumerate(keys):
            y = values(key)
            bars = ax.bar(
                x + (j - (len(keys) - 1) / 2) * width,
                y,
                width * 0.92,
                color=[BLUE, TEAL, "#C2692A"][j],
                label=name,
            )
            largest = max(largest, y.max())
            ax.bar_label(
                bars,
                labels=[f"{val:.1f}%" if pct else f"{val:.2f}" for val in y],
                color=INK,
                padding=3,
                fontsize=10,
            )
        ax.set_xticks(x, labels)
        ax.set_ylim(0, (100 if pct else max(largest, 1)) * 1.23)
        if pct:
            ax.set_yticks(range(0, 101, 20), [f"{v}%" for v in range(0, 101, 20)])
        ax.set_axisbelow(True)
        ax.grid(axis="y", color="#E6EDF4")
        ax.spines[:].set_visible(False)
        ax.tick_params(length=0, colors=MUTED, pad=5, labelsize=10)
        ax.legend(
            ncol=len(keys),
            loc="upper left",
            bbox_to_anchor=(-0.015, 1.082),
            frameon=False,
            fontsize=10,
            labelcolor=INK,
        )
    fig.text(
        0.04,
        0.073,
        "Shading shows each stage’s share of its column. B uses the same slow messages across all six stages. "
        "Internal probes add overhead.",
        fontsize=10,
        color=MUTED,
    )
    fig.text(
        0.04,
        0.042,
        "Write → read includes scheduling, buffering and TCP. A frame counts on its first write attempt and "
        "its completing read. Operations without frames are excluded.",
        fontsize=10,
        color=MUTED,
    )
    fig.savefig(root / "breakdown.png", dpi=150)
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    plot(parser.parse_args().root)
