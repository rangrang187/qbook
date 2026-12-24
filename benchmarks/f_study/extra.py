"""补画四档负载下的三种版本，并拆开分析各文件。"""

import matplotlib.pyplot as plt
import csv
import json


def plots(out, groups, top, export):
    rates = [100000, 800000, 1000000, 1250000]
    candidate = "combine+lookup+pair2"
    arms = ["F", "combine+lookup", candidate]
    colors = ["#1a68af", "#b35818", "#008365"]
    titles = ["F baseline", "Coalesce + lookup", "Both + CPU 2 / 6 placement"]
    if not all(("matrix", r, a) in groups for r in rates for a in arms):
        return []
    seq = [0, 1, 2, 3]
    fig, axes = plt.subplots(2, 2, figsize=(15, 9.2))
    fig.subplots_adjust(
        left=0.085, right=0.975, top=0.76, bottom=0.10, wspace=0.19, hspace=0.47
    )
    top(
        fig,
        "Qbook   /   Change one stage, check the whole path",
        "Same-host TCP   ·   Standard receive   ·   10 seconds per point   ·   Single observations, not long-run estimates",
    )
    for j, (color, label) in enumerate(zip(colors, titles)):
        fig.text(
            [0.03, 0.28, 0.58][j],
            0.809,
            "●   " + label,
            color=color,
            size=13,
            weight="bold",
        )
    for a, (key, title, scale) in zip(
        axes.flat,
        [
            ("market_p999", "A     Feed to Book   /   P99.9 (µs)", 1),
            ("writer_p999", "B     Book to Writer Add   /   P99.9 (µs)", 1),
            ("overall_p999", "C     Send to batch   /   P99.9 (ms)", 1000),
            ("write_mean", "D     Background batch write   /   Mean (µs)", 1),
        ],
    ):
        a.set_title(title, loc="left", pad=13, weight="bold")
        values = []
        for v, color in zip(arms, colors):
            rows = [groups["matrix", r, v][0] for r in rates]
            y = [x[key] / scale for x in rows]
            a.plot(seq, y, color=color, marker="o", lw=2, zorder=3)
            for pos, x in enumerate(rows):
                if x["status"] != "OK":
                    a.scatter(pos, y[pos], marker="x", s=150, color="#bb2600", zorder=8)
            values += y
        if max(values) > min(values) * 8:
            a.set_yscale("log")
            a.set_ylabel("Log scale")
        a.grid(axis="y", color="#dfebf0")
        a.set_xticks(seq, ["100k", "800k", "1M", "1.25M"])
        a.tick_params(length=0, pad=7)
        a.margins(x=0.08, y=0.12)
    fig.text(
        0.03,
        0.021,
        "Horizontal axis shows the target input rate (events/s), equally spaced by test point.    Red crosses indicate pacing failures.    Values appear in the workbook.",
        color="#506789",
    )
    export(fig, "matrix")
    fig, axes = plt.subplots(1, 2, figsize=(14.7, 7.4))
    fig.subplots_adjust(left=0.06, right=0.98, top=0.72, bottom=0.16, wspace=0.17)
    top(
        fig,
        "Qbook   /   Which file makes an event wait?",
        "F baseline    ·    One 10-second run per load    ·    Measured per event from send to batch completion    ·    Standard receive",
    )
    for j, (color, label) in enumerate(
        zip(
            colors,
            ["Orders + modifications (55%)", "Cancellations (35%)", "Trades (10%)"],
        )
    ):
        fig.text(
            [0.03, 0.38, 0.68][j],
            0.775,
            "●   " + label,
            color=color,
            size=12,
            weight="bold",
        )
    data = []
    for r in rates:
        d = out / groups["matrix", r, "F"][0]["name"]
        with (d / "kinds.csv").open() as f:
            data.append({q["file"]: q for q in csv.DictReader(f)})
    for a, key, title, unit in zip(
        axes,
        ["rows_mean", "overall_p999"],
        [
            "A     Average records per completed batch",
            "B     Send to batch   /   P99.9 (ms)",
        ],
        [1, 1000],
    ):
        for i, file in enumerate(["orders", "cancels", "trades"]):
            x = [j + (i - 1) * 0.27 for j in seq]
            values = [float(d[file][key]) / unit for d in data]
            bars = a.bar(x, values, width=0.245, color=colors[i])
            a.bar_label(
                bars, fmt="%.2f" if unit == 1000 else "%.0f", padding=4, fontsize=9
            )
        a.set_title(title, loc="left", pad=15, weight="bold")
        a.set_xticks(seq, ["100k", "800k", "1M", "1.25M"])
        a.set_ylim(0, a.get_ylim()[1] * 1.1)
        a.grid(axis="y", color="#dfebf0")
        a.set_axisbelow(True)
        a.tick_params(length=0, pad=6)
    fig.text(
        0.03,
        0.036,
        "Target input rate (events/s).   F submits each file separately after 1,024 rows or 10 ms.   Actual write completion can be later.",
        color="#506789",
    )
    export(fig, "byfile")
    return [out / "matrix.png", out / "byfile.png"]


def anomaly(out, top, export):
    import gzip

    path = out / "long-1250000-2-F"
    if not (path / "gaps_live.csv").exists():
        return []
    origin = int((path / "origin").read_text()) + 5000000000
    with gzip.open(path / "batch_cost.csv.gz", "rt") as f:
        batch = max(csv.DictReader(f), key=lambda x: int(x["end"]) - int(x["start"]))
    with (path / "gaps_live.csv").open() as f:
        gap = max(csv.DictReader(f), key=lambda x: float(x["elapsed_us"]))
    with (path / "windows.csv").open() as f:
        win = list(csv.DictReader(f))
    fig, axes = plt.subplots(
        3,
        1,
        figsize=(14, 9.6),
        sharex=True,
        gridspec_kw={"height_ratios": [0.65, 1, 1]},
    )
    fig.subplots_adjust(top=0.78, left=0.135, right=0.96, bottom=0.125, hspace=0.5)
    top(
        fig,
        "Qbook   /   When a write stalls   /   F, pair 2",
        "1,250,000 events/s target    ·    Full readback passed    ·    Pacing failed, so this run is kept outside the paired performance comparison",
    )
    a = axes[0]
    start = (int(batch["start"]) - origin) / 1e9
    for i, (item, label) in enumerate([(batch, "Cancel batch"), (gap, "Book gap")]):
        lo = (int(item["start" if not i else "begin_ns"]) - origin) / 1e9
        hi = (int(item["end" if not i else "end_ns"]) - origin) / 1e9
        a.barh(1 - i, hi - lo, left=lo, height=0.55, color=["#ba5029", "#1662ab"][i])
        a.text(hi + 0.012, 1 - i, f"{(hi-lo)*1000:.2f} ms", va="center", weight="bold")
    a.set_yticks([1, 0], ["Cancel batch", "Book gap"])
    a.set_title(
        "A     Actual operation intervals   /   CPU time inside the stalled batch was only %.3f ms"
        % (int(batch["cpu_ns"]) / 1e6),
        loc="left",
        pad=12,
    )
    ts = [float(x["ms"]) / 1000 for x in win]
    a = axes[1]
    a.set_title(
        "B     Unfinished events   /   Snapshots taken every 100 ms", loc="left"
    )
    for name, label, c, mark in [
        ("record", "Book done, Writer Add pending", "#ba5029", "o"),
        ("feed", "Received, Book pending", "#1662ab", "x"),
    ]:
        a.plot(
            ts,
            [int(x[name]) for x in win],
            label=label,
            color=c,
            marker=mark,
            markersize=7,
        )
    a.legend(frameon=False, loc="upper right")
    a = axes[2]
    a.set_title(
        "C     P99.9 per planned 100 ms window (ms)   /   Log scale", loc="left"
    )
    for name, label, c in [
        ("total", "Send to batch", "#ba5029"),
        ("market", "Feed to Book", "#1662ab"),
    ]:
        a.plot(
            [t + 0.05 for t in ts],
            [float(x[name + "_p999"]) / 1000 for x in win],
            marker="o",
            label=label,
            color=c,
        )
    a.set_yscale("log")
    a.set_xlabel("Seconds from start of measured window")
    a.legend(frameon=False, loc="upper right")
    for a in axes:
        a.set_xlim(start - 0.48, start + 0.95)
        a.grid(axis="both", color="#dbe3eb")
        a.set_axisbelow(True)
        a.tick_params(length=0, pad=7)
    fig.text(
        0.035,
        0.021,
        "A Book gap starts once the previous update has finished and the next event is available. Counts in B include work in progress. Window points in C sit at their midpoints.",
        color="#506789",
    )
    export(fig, "stall")
    return [out / "stall.png"]
