"""从独立的 timing-N.csv 和 component-N.csv 重绘纳秒级延迟图。"""

import argparse
import csv
import math
from pathlib import Path
from statistics import median

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import ticker
from matplotlib.lines import Line2D

INK = "#162d42"
TEAL = "#00756b"
RUST = "#bf4724"
BLUE = "#31569e"


def read(root, kind):
    runs = {}
    for path in sorted(root.glob(f"{kind}-*.csv")):
        run_id = path.stem.split("-")[-1]
        if not run_id.isdigit():
            continue
        rows = {}
        with path.open(newline="") as fp:
            for row in csv.DictReader(fp):
                key = (row["clock"], row["test"]) if kind == "timing" else row["name"]
                if key in rows or int(row["n"]) <= 0:
                    raise ValueError(f"{path}: 重复或无样本 {key}")
                rows[key] = row
        if not rows or (runs and rows.keys() != next(iter(runs.values())).keys()):
            raise ValueError(f"{path}: 测量项目不完整")
        runs[run_id] = rows
    if not runs:
        raise ValueError(f"{root}: 缺少 {kind}-N.csv")
    return runs


def summarize(runs, kind):
    # 取全轮最小值；其余只取独立轮次统计量的中位数，不混合各轮的分布。
    output = []
    for key in next(iter(runs.values())):
        if kind == "timing" and key[1] != "pair":
            continue
        samples = [run[key] for run in runs.values()]
        row = {"name": key[0] if kind == "timing" else key}
        for field in ("min", "p1", "p50", "avg", "p99", "p999", "max", "batch_ns"):
            column = field
            if kind == "timing":
                column = ("mean" if field == "avg" else field) + "_ns"
            vals = [float(r[column]) for r in samples if r.get(column)]
            if not vals and field == "batch_ns":
                continue
            if len(vals) != len(samples) or not all(math.isfinite(x) for x in vals):
                raise ValueError(f"{key}: {field} 无有效数据")
            row[field] = min(vals) if field == "min" else median(vals)
        if kind == "timing":
            for name, test in (
                ("read", "read_loop"),
                ("work", "work16_instrumented_loop"),
            ):
                row[name] = median(
                    float(r[key[0], test]["p50_ns"]) for r in runs.values()
                )
        output.append(row)
    if not output:
        raise ValueError("缺少空区间计时")
    return output


def draw(root, kind):
    runs = read(root, kind)
    rows = summarize(runs, kind)
    timing = kind == "timing"
    title = (
        "Clock calibration  /  empty interval"
        if timing
        else "Component latency  /  isolated MBO replay"
    )
    labels = [
        ("min", "MIN"),
        ("p1", "P1"),
        ("p50", "P50"),
        ("avg", "Mean"),
        ("p99", "P99"),
        ("p999", "P99.9"),
        ("max", "Max"),
    ]
    if timing:
        labels.extend([("read", "Read"), ("work", "Timed")])
        baseline = median(
            float(r["baseline", "work16_loop"]["p50_ns"]) for r in runs.values()
        )
        notes = [
            "MIN to Max describe consecutive reads. Read = one read in a loop. Timed = 16 dependent multiply-adds with a timer on each side.",
            f"Loop columns use median batch cost per iteration. Same work without probes: {baseline:.2f} ns. Bare TSC reads are diagnostic controls.",
        ]
    else:
        labels.append(("batch_ns", "Batch"))
        notes = [
            "Per-event values include timer overhead. Batch = separate loop average including checks and, for queue pairs, input copying. Dash = not measured.",
            "Handoff measures one message in flight with an actively polling consumer. Service scheduling, network and persistence are outside this experiment.",
        ]
    n = len(rows)
    height = 3.2 + 0.365 * n
    fig = plt.figure(figsize=(16, height), facecolor="white")
    fig.text(0.025, 1 - 0.46 / height, title, color=INK, fontsize=21, weight="bold")
    fig.text(
        0.026,
        1 - 0.82 / height,
        f"QBOOK     /     nanoseconds     /     runs {', '.join(runs)}     /     MIN = lowest observed across runs     /     other columns = median of run statistics",
        color="#435774",
        fontsize=11,
    )
    bounds = [1.38 / height, (height - 2.83) / height]
    plot = fig.add_axes([0.161, bounds[0], 0.286, bounds[1]])
    table = fig.add_axes([0.465, bounds[0], 0.52, bounds[1]])
    table.set_axis_off()
    table.set_xlim(0, len(labels))
    for axis in (plot, table):
        axis.set_ylim(n - 0.5, -0.5)
        for i in range(0, n, 2):
            axis.axhspan(i - 0.5, i + 0.5, color="#eef4f8", zorder=0)
    for j, (field, label) in enumerate(labels):
        color = TEAL if field == "min" else INK
        table.text(
            j + 0.5, -0.78, label, color=color, weight="bold", ha="center", va="center"
        )
        for i, row in enumerate(rows):
            text = f"{row[field]:,.2f}" if field in row else "—"
            table.text(
                j + 0.5,
                i,
                text,
                ha="center",
                va="center",
                weight="bold" if field == "min" else "normal",
                color=color,
                fontsize=9 if len(text) > 8 else 10,
            )
    if min(r["min"] for r in rows) > 0 and not timing:
        plot.set_xscale("log")
        plot.xaxis.set_major_locator(ticker.LogLocator(base=10, subs=(1, 2, 5)))
        plot.xaxis.set_major_formatter(ticker.StrMethodFormatter("{x:g}"))
        plot.xaxis.set_minor_formatter(ticker.NullFormatter())
        plot.set_xlabel("Latency in ns  (log scale)")
    else:
        plot.set_xlabel("Latency in ns")
    plot.set_yticks(range(n), [r["name"] for r in rows])
    plot.tick_params(axis="y", length=0, pad=12, labelcolor=INK)
    plot.grid(axis="x", color="#d2dde6", linewidth=0.7)
    plot.spines[:].set_visible(False)
    plot.hlines(
        range(n),
        [r["min"] for r in rows],
        [r["p99"] for r in rows],
        color="#8d9cab",
        linewidth=2,
    )
    markers = [
        ("min", "MIN", TEAL, "D"),
        ("p50", "P50", BLUE, "o"),
        ("p99", "P99", RUST, "s"),
    ]
    for field, label, color, marker in markers:
        plot.scatter(
            [r[field] for r in rows],
            range(n),
            color=color,
            marker=marker,
            s=46,
            edgecolor="white",
            linewidth=0.55,
            zorder=3,
        )
    fig.legend(
        handles=[
            Line2D([], [], color=c, marker=m, linestyle="", label=l)
            for _, l, c, m in markers
        ],
        frameon=False,
        ncol=3,
        loc="center",
        bbox_to_anchor=(0.302, 1 - 1.20 / height),
    )
    for i, note in enumerate(notes):
        fig.text(0.026, (0.46 - 0.23 * i) / height, note, fontsize=10, color="#435774")
    fig.savefig(root / f"{kind}.png", dpi=140)
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    for experiment in ("timing", "component"):
        draw(args.directory, experiment)
