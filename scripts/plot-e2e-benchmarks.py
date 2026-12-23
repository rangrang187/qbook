"""从逐轮证据和分析 JSON 重建图表。压力点按实测值标记，不拟合容量。"""

import argparse
from pathlib import Path
import csv
import json
import statistics
import numpy as np
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

COLORS = ["#006D77", "#DC603D", "#41549A", "#B67A00", "#714484", "#3886BB"]


def save(fig, path, title, subtitle):
    fig.suptitle(title, x=0.067, y=0.98, ha="left", weight="bold", fontsize=18)
    fig.text(0.067, 0.928, subtitle, color="#516074", size=10)
    fig.tight_layout(rect=(0.015, 0.01, 0.985, 0.91), pad=2.2)
    fig.savefig(path, dpi=155)
    plt.close(fig)


def lines(ax, x, series, title, unit, **options):
    ax.set_title(title, loc="left", pad=12)
    for name, y in series.items():
        ax.plot(x, y, label=name, **options)
    ax.set_ylabel(unit)
    ax.legend(frameon=False, fontsize=8, ncol=2, loc="best")
    ax.grid(axis="y", color="#DCE3E8", linewidth=0.7)
    ax.set_axisbelow(True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("directory", type=Path)
    p.add_argument("analysis", type=Path)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    args.output.mkdir()
    info = json.loads(args.analysis.read_text())
    chosen = sorted(
        [
            (k, m)
            for k, m in info["trials"].items()
            if m["mode"] == "C" and "resources" in m
        ],
        key=lambda x: x[1]["rate"],
    )
    if not chosen:
        p.error("无 C 组测量")
    plt.rcParams.update(
        {
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.titleweight": "bold",
            "axes.titlecolor": "#16314B",
            "axes.labelcolor": "#415364",
            "axes.prop_cycle": plt.cycler(color=COLORS),
            "axes.edgecolor": "#9BAABD",
            "lines.linewidth": 2,
            "font.family": "DejaVu Sans",
        }
    )
    phase = info["phase"].upper()
    rates = sorted(set(m["rate"] for _, m in chosen))
    groups = [[m for _, m in chosen if m["rate"] == r] for r in rates]
    x = np.arange(len(groups))

    def med(fn):
        return [statistics.median(fn(m) for m in group) for group in groups]

    def resource(m, key):
        return statistics.mean(r[key] for r in m["resources"] if r.get(key) is not None)

    fig, axs = plt.subplots(2, 2, figsize=(13, 8.5))
    lines(
        axs[0, 0],
        x,
        {
            "Writer Add": med(lambda m: m["added_s"] / 1000),
            "Sent": med(lambda m: m["sent_s"] / 1000),
        },
        "A   Throughput",
        "thousand events / s",
        marker="o",
    )
    axs[0, 0].lines[1].set_linestyle("--")
    lines(
        axs[0, 1],
        x,
        {
            k: med(lambda m: m["processing_us"][key])
            for k, key in [
                ("Mean", "mean"),
                ("P50", "p50"),
                ("P99", "p99"),
                ("P99.9", "p999"),
            ]
        },
        "B   Send to Writer Add",
        "microseconds",
        marker="o",
    )
    lines(
        axs[1, 0],
        x,
        {
            k: med(lambda m: m["batch_by_kind_us"][k]["p99"] / 1000)
            for k in ("orders", "cancels", "trades")
        },
        "C   Batch write P99 by file",
        "milliseconds / log scale",
        marker="o",
    )
    axs[1, 0].set_yscale("log")
    lines(
        axs[1, 1],
        x,
        {
            k: med(lambda m: resource(m, k + "_cpu"))
            for k in ("feed", "book", "writer", "metrics")
        },
        "D   Business threads",
        "% of one logical CPU",
        marker="o",
    )
    for ax in axs.flat:
        ax.set_xticks(x, [f"{r/1000:g}k" for r in rates])
        ax.set_xlabel("Offered rate (events / s)")
    save(
        fig,
        args.output / "overview.png",
        f"qbook   /   MBO     {phase}",
        "Loopback TCP    |    medians of observed trials, including overload    |    equally spaced load labels    |    no capacity inference",
    )
    table = []
    for name, m in chosen:
        d = args.directory / name
        rate = m["rate"]
        fig, axs = plt.subplots(2, 2, figsize=(13, 8.5))
        ts = [r["seconds"] for r in m["resources"]]
        for ax, keys, title, unit in [
            (axs[0, 0], ["publisher_mib", "service_mib"], "A   Resident memory", "MiB"),
            (
                axs[0, 1],
                ["service_write_mib_s", "device_write_mib_s"],
                "B   Write activity",
                "MiB / s",
            ),
        ]:
            lines(
                ax,
                ts,
                {k: [r[k] for r in m["resources"]] for k in keys},
                title,
                unit,
                marker=".",
            )
            ax.set_xlabel("Seconds since measurement start")
        lines(
            axs[1, 0],
            [r[0] for r in m["lag"]],
            {
                k: [r[i] for r in m["lag"]]
                for i, k in enumerate(
                    ["Feed to Book", "Book to Writer", "Sent to Writer"], 1
                )
            },
            "C   Sampled backlog estimates",
            "events",
        )
        axs[1, 0].set_xlabel("Seconds since measurement start")
        y = np.linspace(0, 1, 500)
        if "distributions" in m or (d / "compact.json").exists():
            source = (
                m
                if "distributions" in m
                else json.loads((d / "compact.json").read_text())["measurement"]
            )
            curve = source["distributions"]["processing"]["quantiles_us"]
        else:
            win = slice(rate * m["warm"], rate * (m["warm"] + m["seconds"]))
            sent = np.memmap(d / "send.bin", dtype="<i8", mode="r").reshape(-1, 2)[
                win, 0
            ]
            added = np.memmap(d / "add.bin", dtype="<u8", mode="r")[win] & (
                (1 << 62) - 1
            )
            curve = np.quantile((added.astype(np.int64) - sent) / 1000, y)
        lines(
            axs[1, 1],
            curve,
            {"Add latency": y * 100},
            "D   Latency distribution",
            "cumulative %",
        )
        axs[1, 1].set_xlabel("Microseconds")
        save(
            fig,
            args.output / (name + ".png"),
            f"qbook   /   {rate:,} events per second    {phase}",
            f"{name}    |    {m['status']}    |    {m['seconds']} s measurement    |    queue estimates can include in-flight events",
        )
        row = dict(
            trial=name,
            status=m["status"],
            target=rate,
            send=m["sent_s"],
            added=m["added_s"],
        )
        for key in ("processing_us", "batch_us", "late_us"):
            row.update({key + "_" + k: v for k, v in m[key].items()})
        for key in m["resources"][0]:
            if key != "seconds" and m["resources"][0][key] is not None:
                row[key] = resource(m, key)
        for key in (
            "drain_ms",
            "close_ms",
            "shutdown_ms",
            "tail_after_close",
            "parquet_bytes",
            "raw_bytes",
        ):
            row[key] = m.get(key)
        table.append(row)
    with (args.output / "trials.csv").open("x") as f:
        writer = csv.DictWriter(f, fieldnames=table[0].keys())
        writer.writeheader()
        writer.writerows(table)


if __name__ == "__main__":
    main()
