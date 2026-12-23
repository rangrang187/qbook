"""只用逐轮 CSV 重绘同机 ZeroMQ 等待与提前交付对照。"""

import argparse
import csv
import math
from collections import defaultdict
from pathlib import Path
from statistics import median

INK, MUTED, LIGHT = "#122F4B", "#465F75", "#EDF3F7"
TEAL, AMBER, BLUE = "#006E64", "#AD4518", "#2D4AA8"
NAMES = {
    "base": "Default",
    "pub": "Poll TX",
    "sub": "Poll RX",
    "both": "Poll both",
    "original": "Stock",
    "first": "First early",
    "eight": "Every 8",
}
KEYS = ("phase", "group", "rate", "burst", "seconds", "n")


def label(variant):
    def name(v):
        key = v.rstrip("0123456789")
        if key in ("pub", "sub", "both") and key != v:
            return NAMES[key][5:].replace("both", "Both") + " " + v[len(key) :] + " µs"
        return NAMES.get(v, v)

    return " + ".join(name(v) for v in variant.split("+"))


def order(v):
    return list(NAMES).index(v) if v in NAMES else len(NAMES), v


def load(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def scenario(r):
    return tuple(
        int(r.get(k) or 0) if k in ("rate", "burst", "seconds", "n") else r[k]
        for k in KEYS
    )


def number(raw):
    if raw in ("", "-", "N/A", None, "None"):
        return None
    x = float(raw)
    return x if math.isfinite(x) else None


def summarize(rows):
    """每组按轮取中位数。无效轮计入总次数，缺失项不使用剩余轮填补。"""
    groups, seen = defaultdict(list), set()
    for r in rows:
        if r["trial"] in seen:
            raise ValueError(f"重复轮次 {r['trial']}")
        seen.add(r["trial"])
        groups[scenario(r), r["variant"]].append(r)
    metrics = (
        [k for k in rows[0] if k.endswith(("_us", "_cpu", "_pct", "_s"))]
        if rows
        else []
    )
    result = []
    for (key, variant), batch in sorted(groups.items()):
        valid = [r for r in batch if r["status"] == "OK"]
        row = dict(zip(KEYS, key), variant=variant, runs=len(batch), valid=len(valid))
        for k in metrics:
            data = [number(r.get(k)) for r in valid]
            complete = bool(data) and None not in data
            row[k] = median(data) if complete else None
            if k in ("p99_us", "p999_us", "plan_book99_us", "plan_book999_us"):
                row["min_run_" + k] = min(data) if complete else None
                row["max_run_" + k] = max(data) if complete else None
        result.append(row)
    return result


def profiles(trials, rows):
    """每个突发位置先取该轮 P95，再跨独立轮取中位数。仅合并同等负载。"""
    data, groups = defaultdict(dict), defaultdict(list)
    for r in rows:
        i = int(r["position"])
        by_index = data[r["trial"]]
        if i in by_index:
            raise ValueError("同轮位置重复")
        value = number(r["p95_us"])
        if value is None or value < 0:
            raise ValueError("突发延迟缺失或无效")
        by_index[i] = value
    for r in trials:
        if r["group"] == "full" and r["status"] == "OK" and int(r["burst"]) > 0:
            groups[scenario(r), r["variant"]].append(r["trial"])
    curves = defaultdict(dict)
    for (key, v), names in groups.items():
        if not any(name in data for name in names):
            continue
        size = key[3]
        indices = range(1, size + 1)
        if any(set(data[n]) != set(indices) for n in names):
            raise ValueError(f"缺失突发位置 {key} {v}")
        curves[key][v] = [median(data[n][i] for n in names) for i in indices]
    return curves


def describe(key):
    phase, _, rate, burst, seconds, n = key
    pace = f"{burst:,} per burst" if burst else "Even spacing"
    duration = seconds or n / rate
    span = f"    /    {duration:g} s per run" if duration else ""
    return f"{phase.upper()}    /    {rate:,} messages per second    /    {pace}{span}"


def fmt(x, unit):
    if x is None:
        return "—"
    if unit == "cpu":
        return f"{x:.1f}%"
    return f"{x:,.3f}"


def comparison(plt, groups, full, path):
    """按负载分区，延迟和 CPU 直接标值。水平条只表示同场景下的 P99 变化。"""
    if not groups:
        return
    # 数值列使用物理英寸宽度，按结果行数扩展画布。
    fields = (
        [
            ("plan_book99_us", "P99"),
            ("plan_book999_us", "P99.9"),
            ("send_book99_us", "Sent P99"),
            ("first95_us", "First P95"),
            ("last95_us", "Last P95"),
        ]
        if full
        else [
            ("min_us", "Min"),
            ("mean_us", "Mean"),
            ("p99_us", "P99"),
            ("p999_us", "P99.9"),
            ("plan_recv99_us", "Plan P99"),
        ]
    ) + [("pub_io_cpu", "TX CPU"), ("sub_io_cpu", "RX CPU"), ("total_cpu", "All CPU")]
    primary = "plan_book99_us" if full else "p99_us"
    step = 0.39
    height = 2.48 + sum(0.94 + step * len(batch) for batch in groups.values())
    fig = plt.figure(figsize=(16, height))
    ax = fig.add_axes((0, 0, 1, 1), xlim=(0, 16), ylim=(height, 0))
    ax.axis("off")

    def put(x, y, s, size=10.5, color=INK, bold=False, align="left"):
        ax.text(
            x,
            y,
            s,
            va="center",
            ha=align,
            fontsize=size,
            color=color,
            weight="bold" if bold else "normal",
        )

    put(0.4, 0.30, "QBOOK   /   ZEROMQ TCP   /   SAME HOST", 10, TEAL, True)
    title = (
        "Order book latency in the full service"
        if full
        else "Latency at the isolated receiver"
    )
    put(0.38, 0.73, title, 21, INK, True)
    legend = (
        "Scheduled send to book update in µs. Sent P99 starts at actual send. First and Last refer to the first and last messages of each burst."
        if full
        else "Actual send to receive in µs. Plan P99 includes sender delay. TX and RX show the two ZeroMQ I/O threads."
    )
    put(0.4, 1.12, legend, 11, MUTED)
    y = 1.63
    for (key, rep), batch in sorted(groups.items()):
        suffix = f"    /    Pair {rep}" if rep else ""
        put(0.4, y, describe(key) + suffix, 12, INK, True)
        y += 0.36
        put(0.49, y, "Policy", 10, MUTED, True)
        put(2.96, y, "Valid", 10, MUTED, True, "center")
        for i, (k, name) in enumerate(fields):
            put(
                4 + i * 1.23,
                y,
                name,
                10,
                TEAL if k == primary else MUTED,
                True,
                "center",
            )
        ref = "base" if "base" in batch else "original"
        put(13.2, y, "P99 change vs " + label(ref), 10, MUTED, True)
        base = batch.get(ref, {}).get(primary)
        if any(r["runs"] != r["valid"] for r in batch.values()):
            base = None  # 避免跨组比较筛选后不同规模的样本
        delta = {
            v: (
                (row[primary] / base - 1) * 100
                if base and row.get(primary) is not None
                else None
            )
            for v, row in batch.items()
        }
        scale = max(20, *(abs(v or 0) for v in delta.values()))
        y += 0.35
        for j, v in enumerate(sorted(batch, key=order)):
            row = batch[v]
            if j % 2 == 0:
                ax.axhspan(
                    y - step / 2,
                    y + step / 2,
                    xmin=0.025,
                    xmax=0.975,
                    color=LIGHT,
                    lw=0,
                )
            put(0.49, y, label(v), 9.4 if len(label(v)) > 20 else 10.2, INK, True)
            put(
                2.96,
                y,
                f"{row['valid']}/{row['runs']}",
                10,
                INK if row["valid"] == row["runs"] else AMBER,
                False,
                "center",
            )
            for i, (k, _) in enumerate(fields):
                val = fmt(row.get(k), "cpu" if k.endswith("_cpu") else "us")
                put(
                    4 + 1.23 * i,
                    y,
                    val,
                    10.5,
                    TEAL if k == primary else INK,
                    k in (primary, "min_us"),
                    "center",
                )
            d = delta[v]
            x = 13.72
            ax.plot([x, x], [y - 0.18, y + 0.18], color=MUTED, linewidth=0.8)
            if v != ref and d is not None:
                c = TEAL if d <= 0 else AMBER
                ax.barh(y, 0.75 * d / scale, height=0.17, left=x, color=c)
                put(15.48, y, f"{d:+.1f}%", 10.2, c, True, "right")
            y += step
        y += 0.23
    note = (
        "Each pair shows individual runs."
        if path.stem == "confirm"
        else "Values are medians of valid runs."
    )
    put(
        0.4,
        height - 0.58,
        note
        + " P99 changes require all runs to pass. Bars scale within sections. A dash means unavailable.",
        10,
        MUTED,
    )
    put(
        0.4,
        height - 0.29,
        "TX and RX are sender and receiver I/O threads. First early and Every 8 release decoded messages sooner. All CPU covers both processes. One logical CPU = 100%.",
        9.8,
        MUTED,
    )
    fig.savefig(path, dpi=145)
    plt.close(fig)


def burst_plot(plt, curves, path):
    # 突发位置图优先呈现正式比较。其他阶段单独画行，绝不拼接。
    selected = sorted(key for key in curves if key[0] in ("final", "confirm", "edge"))
    if not selected:
        return
    height = 1.60 + 4.13 * len(selected)
    fig = plt.figure(figsize=(14, height))
    fig.text(
        0.052,
        1 - 0.51 / height,
        "How long does each position in a burst wait for a book update?",
        fontsize=18,
        weight="bold",
        color=INK,
    )
    fig.text(
        0.053,
        1 - 0.86 / height,
        "Each position starts at the scheduled burst time. Lines show the median of per-run P95 values. Lower is faster.",
        fontsize=11,
        color=MUTED,
    )
    colors = (INK, TEAL, AMBER, BLUE, "#7A398B", "#8A600F", "#8D2466", "#41732B")
    names = sorted({v for key in selected for v in curves[key]}, key=order)
    palette = {v: colors[i % len(colors)] for i, v in enumerate(names)}
    for i, key in enumerate(selected):
        row = curves[key]
        ax = fig.add_axes([0.075, 1 - (4.46 + 4.13 * i) / height, 0.55, 2.8 / height])
        ax.set_title(describe(key), color=INK, loc="left", pad=12, weight="bold")
        for v in sorted(row, key=order):
            yy = row[v]
            ax.plot(
                range(1, len(yy) + 1),
                yy,
                color=palette[v],
                label=label(v),
                lw=2.4 if v == "base" else 1.6,
                alpha=0.95,
            )
        ax.set(
            xlim=(1, key[3]),
            ylim=(0, None),
            xlabel="Message position in the burst",
            ylabel="P95 latency (µs)",
        )
        ax.set_xticks([1] + [round(key[3] * i / 5) for i in range(1, 6)])
        ax.grid(axis="y", color="#D7E0E7")
        ax.spines[["top", "right"]].set_visible(False)
        for x, text in ((1.04, "Policy"), (1.43, "First (µs)"), (1.61, "Last (µs)")):
            ax.text(
                x,
                0.95,
                text,
                transform=ax.transAxes,
                ha="left" if x < 1.1 else "right",
                color=MUTED,
                size=9.5,
                weight="bold",
            )
        for j, v in enumerate(sorted(row, key=order)):
            y = 0.81 - j * min(0.15, 0.80 / len(row))
            for x, text in (
                (1.04, label(v)),
                (1.43, f"{row[v][0]:,.2f}"),
                (1.61, f"{row[v][-1]:,.2f}"),
            ):
                ax.text(
                    x,
                    y,
                    text,
                    transform=ax.transAxes,
                    ha="left" if x < 1.1 else "right",
                    color=palette[v],
                    weight="bold" if x < 1.1 else "normal",
                    size=9 if len(text) > 20 else 10,
                )
    fig.savefig(path, dpi=145)
    plt.close(fig)


def history(plt, trials, root):
    """每对两条时间序列。点按各轮自己的计划时刻分窗，不把不同轮当成同时发生。"""
    selected = {
        r["trial"]: r
        for r in trials
        if r["phase"] == "confirm" and r["group"] == "full" and r["status"] == "OK"
    }
    if not selected:
        return
    series = defaultdict(list)
    for row in load(root / "windows.csv"):
        if row["trial"] in selected:
            series[row["trial"]].append(row)
    if set(series) != set(selected):
        raise ValueError("缺少复核轮次的时间序列")
    keys = sorted({(scenario(r), int(r["rep"])) for r in selected.values()})
    fig, axes = plt.subplots(
        len(keys), 2, figsize=(15, 1.9 + len(keys) * 3.7), squeeze=False
    )
    fig.subplots_adjust(
        top=1 - 1.52 / fig.get_figheight(),
        bottom=0.9 / fig.get_figheight(),
        hspace=0.52,
        wspace=0.19,
        left=0.07,
        right=0.975,
    )
    fig.text(
        0.037,
        1 - 0.42 / fig.get_figheight(),
        "When did the tail latency spike?",
        size=21,
        color=INK,
        weight="bold",
    )
    fig.text(
        0.038,
        1 - 0.78 / fig.get_figheight(),
        "Same-host TCP    /    Scheduled send to book update    /    Each point covers 100 ms of planned arrivals. Vertical axis uses a log scale.",
        size=11,
        color=MUTED,
    )
    for pair, ((scenario_key, rep), line) in enumerate(zip(keys, axes)):
        names = sorted(
            [
                name
                for name, row in selected.items()
                if int(row["rep"]) == rep and scenario(row) == scenario_key
            ],
            key=lambda name: order(selected[name]["variant"]),
        )
        names.sort(
            key=lambda name: selected[name]["variant"] not in ("original", "base")
        )
        for j, (ax, field) in enumerate(
            zip(line, ("plan_book99_us", "plan_book999_us"))
        ):
            quantile = ("P99", "P99.9")[j]
            for i, name in enumerate(names):
                r = selected[name]
                points = sorted(series[name], key=lambda item: int(item["index"]))
                if [int(p["index"]) for p in points] != list(
                    range(10 * int(r["seconds"]))
                ):
                    raise ValueError("时间窗不完整")
                x = [(int(p["index"]) + 0.5) / 10 for p in points]
                y = [float(p[field]) for p in points]
                ax.plot(
                    x,
                    y,
                    color=(INK, TEAL, AMBER, BLUE)[i % 4],
                    lw=1.3,
                    alpha=0.86,
                    label=f"{label(r['variant'])}   /   max window {max(y):,.1f} µs",
                )
            ax.set_title(
                f"Pair {rep}     /     {quantile}     /     {scenario_key[2]:,} per second, burst {scenario_key[3]}",
                loc="left",
                pad=10,
                weight="bold",
                color=INK,
                fontsize=12,
            )
            ax.set_yscale("log")
            ax.set_ylabel("Latency (µs)")
            ax.grid(axis="y", alpha=0.22)
            ax.margins(x=0.01)
            ax.spines[["top", "right"]].set_visible(False)
            ax.legend(
                loc="upper left",
                bbox_to_anchor=(0, -0.12),
                ncol=2,
                frameon=False,
                fontsize=9,
                borderaxespad=0,
            )
    fig.text(
        0.05,
        0.14 / fig.get_figheight(),
        "Horizontal axis shows elapsed seconds in separate runs. Burst 0 means evenly paced. Window peaks are not whole-run percentiles.",
        color=MUTED,
        size=10,
    )
    fig.savefig(root / "tails.png", dpi=145)
    plt.close(fig)


def main(root):
    from transport_analysis import write
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    rows = load(root / "trials.csv")
    history(plt, rows, root)
    summary = summarize(rows)
    if not summary:
        raise ValueError("逐轮表为空")
    write(root / "summary.csv", summary)
    for name, phases, full in [
        ("screen", ("screen",), False),
        ("full", ("final", "edge"), True),
    ]:
        groups = defaultdict(dict)
        for r in summary:
            if r["phase"] in phases and r["group"] == ("full" if full else "iso"):
                groups[scenario(r), 0][r["variant"]] = r
        comparison(plt, groups, full, root / (name + ".png"))
    # 长测逐轮呈现，以免两次测量的中位数掩盖尾延迟波动。
    pairs = defaultdict(dict)
    for r in rows:
        if r["phase"] == "confirm" and r["group"] == "full":
            group = pairs[scenario(r), int(r["rep"])]
            if r["variant"] in group:
                raise ValueError("同一配对包含重复实验")
            group[r["variant"]] = summarize([r])[0]
    comparison(plt, pairs, True, root / "confirm.png")
    if (root / "positions.csv").is_file():
        burst_plot(
            plt, profiles(rows, load(root / "positions.csv")), root / "positions.png"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    main(parser.parse_args().root)
