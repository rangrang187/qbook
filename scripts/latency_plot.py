"""直接从逐轮 summary.json 重绘延迟图；不依赖临时逐笔记录或服务可执行文件。"""

from pathlib import Path
import argparse
import json
from statistics import median

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
import numpy as np

INK, GRAY = "#112F49", "#52677B"
TEAL, ORANGE, BLUE, VIOLET, GOLD = "#00756E", "#C94D1F", "#345CC1", "#775498", "#B7810C"
BUDGETS = [(10, 50), (50, 100), (100, 250), (500, 1000)]
NAMES = {
    "min": "MINIMUM",
    "p1": "P1",
    "p5": "P5",
    "mean": "Mean",
    "p50": "P50",
    "p99": "P99",
    "p999": "P99.9",
    "p9999": "P99.99",
    "max": "Maximum",
}


def market(row):
    return row["stats"]["market"]


def rate(x):
    return f"{x / 1e6:g}M" if x >= 1e6 else f"{x / 1000:g}k" if x >= 1000 else str(x)


def label(value):
    return "N/A" if value is None else f"{value:,.3f}"


def canvas(title, subtitle):
    fig = plt.figure(figsize=(14, 8), facecolor="white")
    fig.text(
        0.055,
        0.942,
        "QBOOK    /    LATENCY     +     MBO",
        size=10,
        weight="bold",
        color=TEAL,
    )
    fig.text(0.055, 0.882, title, weight="bold", size=21)
    fig.text(0.055, 0.84, subtitle, color=GRAY, size=10)
    return fig


def finish(fig, path, note):
    fig.text(0.055, 0.027, note, color=GRAY, size=9)
    fig.savefig(path, dpi=145, facecolor="white")
    plt.close(fig)


def chart(fig, box, name, xlabel="", ylabel=""):
    ax = fig.add_axes(box)
    ax.set_title(name, loc="left", size=12, pad=13, weight="bold")
    ax.set(xlabel=xlabel, ylabel=ylabel)
    ax.set_axisbelow(True)
    ax.grid(axis="y", color="#DCE6EA", linewidth=0.7)
    return ax


def overview(rows, path):
    rates = sorted({r["rate"] for r in rows})
    groups = [[r for r in rows if r["rate"] == v] for v in rates]
    x = np.arange(len(rates))
    ticks = list(map(rate, rates))
    fig = plt.figure(figsize=(max(15, 0.95 * len(rates)), 12), facecolor="white")
    fig.text(
        0.045, 0.966, "QBOOK    /    LATENCY    +    MBO", color=TEAL, weight="bold"
    )
    fig.text(
        0.045, 0.925, "Market data latency across input rates", size=21, weight="bold"
    )
    fig.text(
        0.045,
        0.897,
        "Feed receive to Book Apply    /    Latency in µs    /    Minimum across runs, median of run statistics elsewhere    /    Equally spaced input rates (events/s)",
        color=GRAY,
        size=10,
    )
    colors = dict(
        min=ORANGE, p1=TEAL, p5=BLUE, p50=INK, mean=TEAL, p99=VIOLET, p999=ORANGE
    )
    # 逐点标签在高负载时会互相覆盖。数值行和曲线共享横坐标，每列对应一个速率。
    left, width = 0.119, 0.852
    for name, keys, bottom in [
        ("A    Fastest observations", ["min", "p1", "p5"], 0.667),
        ("B    Typical and tail latency", ["p50", "mean", "p99", "p999"], 0.363),
    ]:
        ax = chart(fig, [left, bottom, width, 0.157], name, "", "Latency (µs, log)")
        ax.set_xlim(-0.5, len(x) - 0.5)
        ax.set_xticks(x, ticks, fontsize=9)
        ax.grid(axis="x", color="#EDF1F5", linewidth=0.7)
        ax.set_yscale("log")
        ax.margins(y=0.14)
        ax.tick_params(axis="x", length=0, pad=5)
        step = 0.023
        values_ax = fig.add_axes(
            [left, bottom - 0.024 - step * len(keys), width, step * len(keys)],
            sharex=ax,
        )
        values_ax.set_ylim(len(keys), 0)
        values_ax.set_axis_off()
        for j, k in enumerate(keys):
            values = [
                [market(r).get(k) for r in g if market(r).get(k) is not None]
                for g in groups
            ]
            y = [(min if k == "min" else median)(v) if v else None for v in values]
            ax.plot(
                x,
                y,
                marker="o",
                ms=5,
                label=NAMES[k],
                color=colors[k],
                lw=3 if k == "min" else 2,
            )
            if j % 2 == 0:
                values_ax.axhspan(j, j + 1, color="#F3F7FA", linewidth=0)
            values_ax.text(
                -0.65,
                j + 0.5,
                NAMES[k],
                ha="right",
                va="center",
                color=colors[k],
                weight="bold",
                size=10,
            )
            for xx, yy in zip(x, y):
                values_ax.text(
                    xx,
                    j + 0.5,
                    label(yy),
                    ha="center",
                    va="center",
                    color=colors[k],
                    size=9,
                    weight="bold" if k == "min" else "normal",
                )
        legend = ax.legend(
            frameon=False,
            fontsize=9,
            ncol=len(keys),
            loc="lower right",
            bbox_to_anchor=(1, 1.015),
            borderaxespad=0,
        )
        if keys[0] == "min":
            legend.get_texts()[0].set_weight("bold")

    ax = fig.add_axes([left, 0.087, width, 0.10])
    fig.text(
        left,
        0.201,
        "C    Latency budgets    /    Runs meeting both limits and validity checks",
        size=12,
        weight="bold",
    )
    ax.set(xlim=(0, len(x)), ylim=(4, 0), xlabel="Offered rate (events/s)")
    ax.set_xticks(x + 0.5, ticks)
    ax.set_yticks(np.arange(4) + 0.5, [f"{a} / {b} µs" for a, b in BUDGETS])
    ax.set_ylabel("P99 / P99.9")
    ax.tick_params(length=0)
    for spine in ax.spines.values():
        spine.set_visible(False)
    for i, (a, b) in enumerate(BUDGETS):
        for j, g in enumerate(groups):
            good = sum(
                r["status"] == "OK" and market(r)["p99"] <= a and market(r)["p999"] <= b
                for r in g
                if market(r).get("p99") is not None
                and market(r).get("p999") is not None
            )
            unknown = sum(
                market(r).get("p99") is None or market(r).get("p999") is None for r in g
            )
            color = (
                "#E9ECF2"
                if unknown
                else "#BCEDDC" if good == len(g) else "#FBE4D6" if good else "#F0F3F6"
            )
            ax.add_patch(
                Rectangle((j, i), 1, 1, facecolor=color, edgecolor="white", lw=2)
            )
            ax.text(
                j + 0.5,
                i + 0.5,
                "N/A" if unknown else f"{good}/{len(g)}",
                ha="center",
                va="center",
                weight="bold",
            )
    finish(
        fig,
        path,
        "Each column is a tested load. N/A indicates missing quantiles. Short runs alone cannot establish sustainable capacity.",
    )


def distribution(r, path):
    s = market(r)
    fig = canvas(
        "Where the fastest event sits in the distribution",
        f"{r['trial']}    /    {r['rate']:,} events/s    /    {s['n']:,} observations    /    Feed receive to Book Apply    /    All times in µs",
    )
    for i, k in enumerate(NAMES):
        x = 0.054 + 0.1025 * i
        fig.text(
            x, 0.779, NAMES[k], size=9, color=ORANGE if not i else GRAY, weight="bold"
        )
        fig.text(
            x,
            0.728,
            label(s.get(k)),
            size=15 if not i else 12,
            color=ORANGE if not i else INK,
            weight="bold",
        )
    xs, ys = [np.array(r["cdf"][k]) for k in ("x", "y")]
    ax = chart(
        fig,
        [0.075, 0.445, 0.395, 0.2],
        "A    Cumulative distribution",
        "Latency (µs)",
        "Events at or below (%)",
    )
    ax.plot(xs, ys, color=TEAL, lw=2.4)
    ax.set_ylim(-2, 104)
    ax.set_xlim(left=0)
    ax = chart(
        fig,
        [0.565, 0.445, 0.393, 0.2],
        "B    Fastest 5% enlarged",
        "Latency (µs)",
        "Cumulative %",
    )
    ax.plot(xs, ys, color=TEAL, lw=2.4)
    ax.set_xlim(0, max(s["p5"] * 1.07, 0.001))
    ax.set_ylim(-0.3, 5.5)
    ax.scatter([s["min"]], [0], s=60, color=ORANGE, zorder=4)
    ax.annotate(
        f"MINIMUM   {label(s['min'])} µs",
        xy=(s["min"], 0),
        xytext=(0.035, 0.70),
        textcoords="axes fraction",
        arrowprops=dict(arrowstyle="->", color=ORANGE),
        color=ORANGE,
        weight="bold",
    )
    ax = chart(
        fig,
        [0.075, 0.127, 0.883, 0.197],
        "C    Frequency by recorded interval",
        "Latency (µs, log)",
        "Events per bin (%)",
    )
    bins = np.asarray(r["hist"]["edges"])
    counts = np.asarray(r["hist"]["counts"])
    ax.stairs(100 * counts / counts.sum(), bins, fill=True, color=BLUE, alpha=0.83)
    ax.set_xscale("log")
    ax.set_xlim(max(0.0001, s["min"] * 0.7), s["max"] * 1.1 + 0.001)
    ax.axvline(s["min"], color=ORANGE, lw=2)
    finish(
        fig,
        path,
        "Minimum is the fastest observed event in this run. Histogram heights count events per bin, with bin widths shown on a logarithmic axis.",
    )


def stages(rows, path):
    fig = canvas(
        "Uniform and burst traffic at the same average rate",
        "Feed receive to Book Apply    /    Detailed instrumentation    /    Trial names and batch sizes below",
    )
    labels = ["Uniform" if not r["burst"] else f"Burst × {r['burst']}" for r in rows]
    for i, r in enumerate(rows):
        fig.text(
            0.055 + i * 0.45,
            0.779,
            f"{labels[i]}    /    {r['trial']}    /    {r['rate']:,} events/s",
            color=TEAL,
            size=10,
            weight="bold",
        )
    ax = chart(
        fig,
        [0.089, 0.49, 0.85, 0.206],
        "A    Latency by arrival pattern",
        "",
        "Latency (µs, log)",
    )
    keys = ("min", "p1", "p5", "p50", "mean", "p99", "p999", "max")
    x = np.arange(len(keys))
    for i, r in enumerate(rows):
        ax.plot(
            x,
            [market(r).get(k) for k in keys],
            label=labels[i],
            lw=2,
            marker="o",
            color=[TEAL, ORANGE][i],
        )
    ax.set_xticks(x, [NAMES[k] for k in keys])
    ax.set_yscale("log")
    ax.legend(loc="upper left", ncol=2, frameon=False)
    for i, key in enumerate(("all", "tail")):
        ax = chart(
            fig,
            [0.087 + i * 0.48, 0.165, 0.38, 0.184],
            ["B    All traced events", "C    Tail events"][i],
            "",
            "Mean time (µs)",
        )
        base = np.zeros(len(rows))
        for k, col in zip(
            ("decode", "feed_queue", "apply", "other"), (GOLD, TEAL, VIOLET, "#879BB6")
        ):
            y = [r["segments"][key][k] for r in rows]
            ax.bar(
                labels,
                y,
                bottom=base,
                color=col,
                width=0.53,
                label=k.replace("_", " ").title(),
            )
            base += y
        for j, v in enumerate(base):
            ax.text(j, v, label(v), va="bottom", ha="center", weight="bold", size=9)
        ax.set_ylim(0, max(base) * 1.26 + 0.001)
    handles, names = ax.get_legend_handles_labels()
    fig.legend(
        handles,
        names,
        ncol=4,
        loc="lower center",
        bbox_to_anchor=(0.5, 0.051),
        frameon=False,
    )
    finish(
        fig,
        path,
        "Stacks use matched events and means. The detailed probe adds work. See the main latency plot for the minimal-probe measurements.",
    )


def report(root):
    root = Path(root)
    rows = [json.loads(f.read_text()) for f in sorted(root.glob("*/summary.json"))]
    rows = [r for r in rows if r.get("stats", {}).get("market")]
    uniform = [r for r in rows if r["kind"] == "uniform" and not r["burst"]]
    with plt.rc_context(
        {
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.edgecolor": "#ADBDCA",
            "axes.labelcolor": GRAY,
            "xtick.color": GRAY,
            "ytick.color": GRAY,
            "text.color": INK,
            "font.family": "DejaVu Sans",
            "font.size": 10,
            "axes.titlecolor": INK,
        }
    ):
        if uniform:
            overview(uniform, root / "overview.png")
            curves = [r for r in uniform if r.get("hist") and r.get("cdf")]
            if curves:
                selected = min(
                    curves,
                    key=lambda r: (
                        r["status"] != "OK",
                        abs(r["rate"] - 500000),
                        r["trial"],
                    ),
                )
                distribution(selected, root / "distribution.png")
        pairs = [
            (a, b)
            for a in rows
            for b in rows
            if a["kind"] in ("detail", "sampled")
            and not a["burst"]
            and b["kind"] == "burst"
            and b["burst"]
            and a["rate"] == b["rate"]
            and a.get("segments")
            and b.get("segments")
        ]
        if pairs:
            stages(
                min(
                    pairs,
                    key=lambda p: (
                        p[0]["kind"] != "detail",
                        abs(p[0]["rate"] - 100000),
                        abs(p[1]["burst"] - 100),
                    ),
                ),
                root / "stages.png",
            )


def diagnostics(root):
    rows = [json.loads(f.read_text()) for f in sorted(root.glob("*/summary.json"))]
    uniform = sorted(
        [r for r in rows if r["kind"] == "uniform" and r["trial"].endswith("-1")],
        key=lambda r: r["rate"],
    )
    if not uniform:
        return
    fig, axes = plt.subplots(2, 2, figsize=(14, 8.6), layout="constrained")
    fig.suptitle(
        "QBOOK   /   Market data • rate, tail latency and resources (first runs)",
        fontsize=18,
        weight="bold",
        color=INK,
    )
    x = np.arange(len(uniform))
    for ax in axes.flat:
        ax.grid(axis="y", alpha=0.25)
        ax.spines[["right", "top"]].set_visible(False)
        ax.set_xticks(x, [rate(r["rate"]) for r in uniform], rotation=40, fontsize=8)
        ax.set_xlabel("Offered events / s")
    ax = axes[0, 0]
    ax.set_title("A    Which boundary moves first?", loc="left")
    for name, lab, col in [
        ("scheduled_book", "Scheduled → Book", VIOLET),
        ("send_book", "Send → Book", BLUE),
        ("market", "Receive → Book", TEAL),
        ("add", "Send → Add", ORANGE),
    ]:
        ax.plot(
            x, [r["stats"][name]["p99"] for r in uniform], ".-", label=lab, color=col
        )
    ax.set_ylabel("P99 (µs, log)")
    ax.set_yscale("log")
    ax.legend(fontsize=8, ncol=2)
    ax = axes[0, 1]
    ax.set_title("B    Sampled backlog, including in-flight events", loc="left")
    for i, k in enumerate(["Feed → Book", "Book → Writer"]):
        ax.plot(
            x,
            [max(v[i] for v in r["queue"]) for r in uniform],
            ".-",
            label=k,
            color=[TEAL, ORANGE][i],
        )
    ax.set_ylabel("Peak records")
    ax.legend()
    ax = axes[1, 0]
    ax.set_title("C    CPU time per business thread", loc="left")
    for k, col in zip(["feed", "book", "writer"], [BLUE, TEAL, ORANGE]):
        ax.plot(
            x,
            [np.mean([v[k + "_cpu"] for v in r["resources"]]) for r in uniform],
            ".-",
            label=k,
            color=col,
        )
    ax.set_ylabel("% of one logical CPU")
    ax.legend()
    ax = axes[1, 1]
    ax.set_title("D    Tail variation within each run", loc="left")
    for row, col in zip(
        [min(uniform, key=lambda r: abs(r["rate"] - 100000)), uniform[-1]],
        [TEAL, ORANGE],
    ):
        y = [v["p99"] for v in row["series"]]
        ax.plot((np.arange(len(y)) + 0.5) / 10, y, ".-", label=row["trial"], color=col)
    ax.set_xticks(np.linspace(0, uniform[-1]["seconds"], 6))
    ax.set_yscale("log")
    ax.set_ylabel("P99 per 100 ms (µs, log)")
    ax.set_xlabel("Seconds into measurement")
    ax.legend(fontsize=9)
    fig.savefig(root / "diagnostics.png", dpi=130)
    plt.close(fig)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    path = p.parse_args().root
    report(path)
    diagnostics(path)
