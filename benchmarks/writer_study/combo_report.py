"""从每轮 summary.json、windows.csv 及诊断 idle.json 重绘四版 Writer 对照。"""

import csv
import json
import os
from collections import defaultdict
from pathlib import Path
from statistics import median

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
from matplotlib.ticker import MaxNLocator, NullLocator

import numpy as np
import xlsxwriter

KINDS = ("base", "spin", "async", "combo")
VERSIONS = ("V0", "V1", "V2", "V3")
LABELS = ("Sleep + sync", "PAUSE + sync", "Sleep + parallel", "PAUSE + parallel")
COLORS = ("#385D9E", "#955691", "#007D78", "#C1521D")
INK, MUTED, BAND = "#16324B", "#516979", "#EFF4F8"
PHASES = {"matrix": "短测", "confirm": "复测", "diagnosis": "诊断"}
STAGES = ["sent", "received", "book", "added"]
# 百分数存储为 0–100 的数值，CPU 允许高于 100。相减得到百分点。
METRICS = {
    "market_p99_us": ("Market P99", "接收→更新 P99", "µs"),
    "market_p999_us": ("Market P99.9", "接收→更新 P99.9", "µs"),
    "writer_p50_us": ("Writer P50", "更新→Add P50", "µs"),
    "writer_p99_us": ("Writer P99", "更新→Add P99", "µs"),
    "writer_p999_us": ("Writer P99.9", "更新→Add P99.9", "µs"),
    "batch_p99_ms": ("Batch P99", "更新→批写 P99", "ms"),
    "over_1ms_pct": ("Market > 1 ms", "接收→更新超 1 ms", "%"),
    "record_block_ms": ("Book stalled", "Book 入队受阻", "ms"),
    "writer_total_cpu": ("Writer + worker CPU", "Writer 总 CPU", "%"),
    "service_cpu": ("Service CPU", "服务总 CPU", "%"),
}
TAIL = {
    "send_book_p999_us": ("Send → Book P99.9", "发送→更新 P99.9", "µs"),
    "market_p999_us": METRICS["market_p999_us"],
    "writer_p999_us": METRICS["writer_p999_us"],
    "batch_p999_ms": ("Batch P99.9", "更新→批写 P99.9", "ms"),
}
KEYS = ("phase", "rate", "kind", "version", "seconds")


def expand(key, stats):
    return {
        key + "_" + field + ("" if field == "n" else "_us"): value for field, value in stats.items()
    }


def load(root):
    trials, windows, seconds, details = [], [], [], []
    for path in sorted(root.glob("*/summary.json")):
        m = json.loads(path.read_text())
        phase, rate, kind, name = (m[k] for k in ("phase", "rate", "kind", "name"))
        if phase not in PHASES:
            continue
        index = int(name.rsplit("-", 1)[-1])
        version = VERSIONS[KINDS.index(kind)]
        dur = m["seconds"]
        if not (
            name == path.parent.name == f"{phase}-{rate}-{kind}-{index}"
            and m["status"] == "CHECKED"
            and m["receive"] == "low_latency"
            and m["stride"] == int(phase == "diagnosis")
            and m["pause"] == -1
            and m["burst"] == 0
            and m["n"] == rate * dur
            and m["verified"] == 100000 + (m["warm"] + dur + m["guard"]) * rate
            and all(m["stats"][k]["n"] == m["n"] for k in ("market", "writer", "batch"))
        ):
            raise ValueError(f"{path} 配置、样本或核验状态异常")
        tag = dict(phase=phase, rate=rate, version=version, run=index, name=name)
        row = dict(tag)
        for k, v in m.items():
            if k not in ("stats", "windows"):
                row[k] = json.dumps(v) if isinstance(v, (dict, list)) else v
        for k, stats in m["stats"].items():
            row.update(expand(k, stats))
        row.update(
            batch_p99_ms=row["batch_p99_us"] / 1000,
            batch_p999_ms=row["batch_p999_us"] / 1000,
            over_1ms_pct=100 * m["over_1ms"] / m["n"],
            record_block_ms=m["record_block_ns"] / 1e6,
            record_block_pct=m["record_block_ns"] / 1e7 / dur,
            feed_block_ms=m["feed_block_ns"] / 1e6,
        )
        trials.append(row)
        gap = 0
        for i in range(dur):
            counts = {k: m["windows"][k][i] for k in STAGES}
            gap += counts["sent"] - counts["book"]
            seconds.append(dict(tag, second=i + 1, **counts, cumulative_gap=gap))
        with (path.parent / "windows.csv").open() as f:
            rows = list(csv.DictReader(f))
        if [int(x["start_ms"]) for x in rows] != list(range(0, 1000 * dur, 100)):
            raise ValueError(f"{name} 缺失或重复 100 ms 窗")
        for x in rows:
            windows.append(
                dict(tag, **{k: float(v) if k.endswith("_us") else int(v) for k, v in x.items()})
            )
        if phase == "diagnosis":
            idle = json.loads((path.parent / "idle.json").read_text())
            if idle["kind"] != kind or idle["queue_lo"] != m["stats"]["queue"]:
                raise ValueError(f"{name} 诊断数据不匹配")
            detail = dict(tag, tail_n=idle["tail_n"], zero_lo=idle["zero_lo"])
            for key in ("queue_lo", "queue_hi", "sleep", "write"):
                detail.update(expand(key, idle[key]))
            for key, group in idle["groups"].items():
                for k, v in group.items():
                    suffix = "" if k in ("n", "tail_n") or k.endswith("_us") else "_us"
                    detail[f"{key}_group_{k}{suffix}"] = v
            details.append(detail)
    for rows in (trials, windows, seconds, details):
        rows.sort(key=lambda r: (list(PHASES).index(r["phase"]), r["rate"], r["version"], r["run"]))
    if not trials:
        raise ValueError("找不到 Writer 四版对照结果")
    return trials, windows, seconds, details


def aggregate(trials):
    groups = defaultdict(list)
    settings = defaultdict(set)
    for r in trials:
        groups[r["phase"], r["rate"], r["version"]].append(r)
        settings[r["phase"]].add((r["warm"], r["seconds"], r["guard"], r["mode"]))
    if any(len(v) != 1 for v in settings.values()):
        raise ValueError("同一阶段的预热、测量、保护窗或测量模式不一致")
    medians, comparisons = [], []
    for (phase, rate, v), rows in groups.items():
        indexes = [r["run"] for r in rows]
        if indexes != list(range(1 if phase == "diagnosis" else 3)) or any(
            len(groups.get((phase, rate, x), [])) != len(rows) for x in VERSIONS
        ):
            raise ValueError(f"{phase} {rate} 各版本轮次不完整")
        result = {k: rows[0][k] for k in KEYS}
        result.update(
            runs=len(rows),
            rates_passed=sum(r["rate_ok"] for r in rows),
            sends_passed=sum(r["send_ok"] for r in rows),
            blocked_runs=sum(r["record_blocks"] > 0 for r in rows),
        )
        for k in rows[0]:
            values = [r.get(k) for r in rows]
            if k not in (*KEYS, "run") and all(type(x) in (int, float) for x in values):
                result[k] = median(values)
        medians.append(result)
        if v != "V3" or phase == "diagnosis":
            continue
        control = groups[phase, rate, "V2"]
        for k, (_, _, unit) in METRICS.items():
            a, b = median(r[k] for r in control), result[k]
            diffs = [y[k] - x[k] for x, y in zip(control, rows)]
            comparisons.append(
                dict(
                    phase=phase,
                    rate=rate,
                    metric=k,
                    unit=unit,
                    v2=a,
                    v3=b,
                    difference=b - a,
                    relative_pct=100 * (b - a) / a if a else None,
                    runs=len(rows),
                    lower=sum(d < 0 for d in diffs),
                    equal=sum(d == 0 for d in diffs),
                    higher=sum(d > 0 for d in diffs),
                    rates_passed_v2=sum(r["rate_ok"] for r in control),
                    rates_passed_v3=result["rates_passed"],
                    **{f"delta_run_{i}": d for i, d in enumerate(diffs)},
                )
            )
    return groups, medians, comparisons


def columns(rows):
    return list(dict.fromkeys(k for row in rows for k in row))


def table(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns(rows))
        writer.writeheader()
        writer.writerows(rows)


def number(v):
    if v == 0:
        return "0"
    if abs(v) < 0.001:
        return f"{v:.8f}".rstrip("0")
    if abs(v) < 1:
        return f"{v:.4g}"
    return format(
        v,
        (
            ",.3f"
            if abs(v) < 100
            else ",.2f" if abs(v) < 1000 else ",.1f" if abs(v) < 10000 else ",.0f"
        ),
    )


def heading(fig, rows, title, subtitle):
    r = rows[0]
    height = fig.get_figheight()
    label = {"matrix": "RATE SWEEP", "confirm": "LONG RUNS", "diagnosis": "DIAGNOSTIC ONLY"}[
        r["phase"]
    ]
    msg = f"QBOOK    /    WRITER     •     {label}     /     {r['seconds']} s measurement"
    fig.text(0.035, 1 - 0.31 / height, msg, color=COLORS[2], weight="bold", size=10)
    passed = sum(t["rate_ok"] for t in rows)
    fig.text(
        0.96,
        1 - 0.31 / height,
        f"{passed}/{len(rows)} runs met rate check   •   All runs shown",
        color=MUTED if passed == len(rows) else COLORS[3],
        ha="right",
        size=10,
    )
    fig.text(0.035, 1 - 0.72 / height, title, color=INK, size=21, weight="bold")
    fig.text(0.035, 1 - 1.03 / height, subtitle, color=MUTED, size=11)


def save(root, fig, name, note):
    fig.text(0.035, 0.22 / fig.get_figheight(), note, color=MUTED, size=10)
    path = root / (name + ".png")
    fig.savefig(path, dpi=144)
    plt.close(fig)
    return path


def spread(root, rows, groups, panel):
    phase = rows[0]["phase"]
    if panel == "tail":
        title = "How far does the tail extend at P99.9?"
        keys = list(TAIL)
        subtitle = "Send starts before the send call.    Market = receive to book update.    Writer = update to Add return.    Batch = update to WriteTable return.    Log scales."
    elif panel == "latency":
        title = "Where does each event spend time?"
        keys = ["market_p99_us", "writer_p50_us", "writer_p99_us", "batch_p99_ms"]
        subtitle = "Market = receive to book update.    Writer = update to Add return.    Batch = update to WriteTable return for that event.    Log scales."
    else:
        title = "How much CPU and backpressure accompany each rate?"
        keys = ["writer_total_cpu", "service_cpu", "record_block_ms", "over_1ms_pct"]
        subtitle = "100% CPU = one logical CPU.    Book stalls cover RecordQueue push retries.    Market > 1 ms counts the share of events from receive to book update."
    rates = sorted({r["rate"] for r in rows})
    height = 2.95 + 1.36 * len(rates)
    fig = plt.figure(figsize=(16, height))
    heading(fig, rows, title, subtitle)
    for i, v in enumerate(VERSIONS):
        fig.text(
            0.035 + 0.172 * i,
            1 - 1.39 / height,
            v + "   " + LABELS[i],
            color=COLORS[i],
            size=11,
            weight="bold",
        )
    fig.text(0.96, 1 - 1.39 / height, "×   Missed rate check", size=10, color=COLORS[3], ha="right")
    top = 1 - 1.97 / height
    bottom = 0.85 / height
    fig.text(0.035, top + 0.13 / height, "Events/s", color=MUTED, size=10, weight="bold")
    for j, k in enumerate(keys):
        left = 0.122 + j * 0.218
        ax = fig.add_axes((left, bottom, 0.15, top - bottom))
        label, _, unit = (METRICS | TAIL)[k]
        fig.text(
            left, top + 0.13 / height, label + f"  ({unit})", color=INK, size=11, weight="bold"
        )
        ax.spines[:].set_visible(False)
        ax.set_ylim(4 * len(rates) - 0.5, -0.5)
        ax.set_yticks([])
        ax.set_axisbelow(True)
        ax.tick_params(length=0, pad=7, colors=MUTED, labelsize=9)
        ax.grid(axis="x", color="#D5E0E8", linewidth=0.7)
        for i, rate in enumerate(rates):
            y = 4 * i
            if i % 2 == 0:
                ax.axhspan(y - 0.5, y + 3.5, color=BAND, zorder=-2)
            if not j:
                ax.text(
                    -0.58,
                    y + 1.5,
                    f"{rate:,}",
                    ha="left",
                    va="center",
                    transform=ax.get_yaxis_transform(),
                    color=INK,
                    size=10,
                    weight="bold",
                )
            for n, v in enumerate(VERSIONS):
                trials = groups[phase, rate, v]
                values = [t[k] for t in trials]
                center, color = median(values), COLORS[n]
                if not j:
                    ax.text(
                        -0.07,
                        y + n,
                        v,
                        ha="right",
                        va="center",
                        size=10,
                        weight="bold",
                        transform=ax.get_yaxis_transform(),
                        color=color,
                    )
                ax.hlines(y + n, min(values), max(values), color=color, linewidth=1.2, alpha=0.52)
                ax.scatter(
                    center, y + n, marker="D", color="white", edgecolor=color, s=52, zorder=3
                )
                for t, dy in zip(trials, np.linspace(-0.27, 0.27, len(trials))):
                    ax.scatter(
                        t[k],
                        y + n + dy,
                        marker="o" if t["rate_ok"] else "x",
                        color=color,
                        s=15 if t["rate_ok"] else 32,
                        zorder=4,
                    )
                ax.text(
                    1.34,
                    y + n,
                    number(center),
                    ha="right",
                    va="center",
                    size=10,
                    weight="bold",
                    transform=ax.get_yaxis_transform(),
                    color=color,
                )
        values = [r[k] for r in rows]
        if panel != "pressure":
            ax.set_xscale("log")
            ax.margins(x=0.08)
            lo, hi = ax.get_xlim()
            step = max(1, int(np.ceil(np.log10(hi / lo) / 4)))
            ticks = 10.0 ** np.arange(np.ceil(np.log10(lo)), np.floor(np.log10(hi)) + 1, step)
            if len(ticks) < 2:
                ticks = np.geomspace(min(values), max(values), 3)
            ax.xaxis.set_minor_locator(NullLocator())
        else:
            upper = max(values) * 1.06 or 1
            ax.set_xlim(-upper * 0.04, upper)
            ticks = [v for v in MaxNLocator(4).tick_values(0, upper) if 0 <= v <= upper]
        ax.set_xticks(ticks, [f"{x/1000:.3g}k" if x >= 1000 else f"{x:.3g}" for x in ticks])
    return save(
        root,
        fig,
        phase + "-" + panel,
        "Dots show individual runs from top to bottom within each row. Diamonds and numbers show the median. Each line spans the observed range.",
    )


def difference(root, rows, comparisons):
    phase = rows[0]["phase"]
    rates = sorted({r["rate"] for r in rows})
    data = {(r["rate"], r["metric"]): r for r in comparisons if r["phase"] == phase}
    fig = plt.figure(figsize=(max(13, 3.6 + 2.35 * len(rates)), 9.8))
    heading(
        fig,
        [r for r in rows if r["version"] in ("V2", "V3")],
        "What changes when parallel writing also uses PAUSE?",
        "Each cell compares V2 (Sleep) → V3 (PAUSE). Values are medians across runs. Teal means lower, orange means higher.",
    )
    ax = fig.add_axes((0.23, 0.115, 0.74, 0.691))
    ax.set_xlim(0, len(rates))
    ax.set_ylim(len(METRICS), 0)
    ax.axis("off")
    ax.text(-0.025, -0.3, "Target events/s", ha="right", color=MUTED, size=11)
    for i, rate in enumerate(rates):
        ax.text(i + 0.5, -0.3, f"{rate:,}", ha="center", color=INK, weight="bold", size=12)
        for j, (k, (label, _, unit)) in enumerate(METRICS.items()):
            if i == 0:
                ax.text(
                    -0.025,
                    j + 0.52,
                    f"{label}  ({unit})",
                    ha="right",
                    va="center",
                    color=INK,
                    size=11,
                    weight="bold",
                )
            cell = data[rate, k]
            delta = cell["difference"]
            color = COLORS[2] if delta < 0 else COLORS[3] if delta > 0 else MUTED
            ax.add_patch(
                Rectangle((i + 0.015, j + 0.035), 0.97, 0.93, color=color, alpha=0.10, lw=0)
            )
            values = f"{number(cell['v2'])} → {number(cell['v3'])}"
            ax.text(
                i + 0.5,
                j + 0.32,
                values,
                ha="center",
                va="center",
                color=INK,
                size=9 if len(values) > 21 else 10,
            )
            if unit == "%":
                change = f"{delta:+.4g} pp"
            elif k == "record_block_ms":
                change = f"{delta:+.4g} ms"
            else:
                change = (
                    format(cell["relative_pct"], "+,.2f") + "%"
                    if abs(cell["relative_pct"]) >= 0.01
                    else f"{cell['relative_pct']:+.3g}%"
                )
            ax.text(
                i + 0.5,
                j + 0.7,
                change if delta else "Equal",
                ha="center",
                va="center",
                color=color,
                weight="bold",
                size=11,
            )
    fig.text(
        0.035,
        0.067,
        "Market = receive → book update.    Writer = update → Add.    Batch = update → WriteTable return.    Book stalled = time waiting on RecordQueue.",
        size=10,
        color=MUTED,
    )
    return save(
        root,
        fig,
        phase + "-v3-v2",
        "Changes use V2 as the baseline. CPU and shares use percentage points (pp). Small differences may reflect run-to-run variation.",
    )


def timeline(root, rows, windows):
    rate = rows[0]["rate"]
    series = defaultdict(list)
    for w in windows:
        if w["phase"] == "confirm" and w["rate"] == rate:
            series[w["name"]].append(w)
    fig, axes = plt.subplots(3, 4, figsize=(16, 9), sharex=True, sharey="row")
    fig.subplots_adjust(left=0.087, right=0.97, top=0.78, bottom=0.14, wspace=0.12, hspace=0.16)
    heading(
        fig,
        rows,
        f"How persistent are the spikes at {rate:,} events/s?",
        "Market = receive to book update.    Writer = update to Add return.    The bottom row counts updated events still waiting for Add.",
    )
    specs = [
        ("market_p99_us", "Market P99\nµs, log"),
        ("writer_p99_us", "Writer P99\nµs, log"),
        ("end_unadded", "Awaiting Add\nevents"),
    ]
    for col, v in enumerate(VERSIONS):
        for i, (k, label) in enumerate(specs):
            ax = axes[i, col]
            ax.spines[:].set_visible(False)
            ax.grid(axis="y", color="#E4EBF0")
            ax.tick_params(length=0, colors=MUTED, pad=6)
            if not col:
                ax.set_ylabel(label, color=INK, size=10)
            if not i:
                ax.set_title(v + "    " + LABELS[col], color=COLORS[col], weight="bold", pad=13)
            if i < 2:
                ax.set_yscale("log")
                ax.yaxis.set_minor_locator(NullLocator())
            else:
                ax.set_ylim(bottom=0, auto=True)
                ax.set_xlabel("Elapsed time (s)", color=MUTED, labelpad=7)
            for r in rows:
                if v != r["version"]:
                    continue
                seq = series[r["name"]]
                style = ["-", "--", ":"][r["run"] % 3]
                x = [(w["start_ms"] + (100 if i == 2 else 50)) / 1000 for w in seq]
                ax.plot(x, [w[k] for w in seq], color=COLORS[col], lw=1.15, alpha=0.78, ls=style)
            ax.set_xlim(0, rows[0]["seconds"])
            ax.xaxis.set_major_locator(MaxNLocator(5, integer=True))
    axes[-1, 0].set_ylim(bottom=0)
    fig.text(
        0.035,
        0.068,
        "Runs 0 / 1 / 2 use solid / dashed / dotted lines. P99 uses planned 100 ms cohorts and includes any late completions.",
        size=10,
        color=MUTED,
    )
    return save(
        root,
        fig,
        f"confirm-{rate}-time",
        "Awaiting Add uses wall-clock samples at window end. It includes work in progress and excludes snapshots. It does not measure queue occupancy.",
    )


def diagnostic(root, rows, details):
    fig = plt.figure(figsize=(15, 5.7))
    a = fig.add_axes((0.16, 0.22, 0.277, 0.435))
    b = fig.add_axes((0.661, 0.22, 0.269, 0.435))
    heading(
        fig,
        rows,
        f"What overlaps with queue waits at {rows[0]['rate']:,} events/s?",
        "One instrumented run per version. Each marker shows a lower bound on time in RecordQueue. The right panel counts events in its own P99 tail.",
    )
    names = ["P50", "P99", "P99.9"]
    for i, r in enumerate(details):
        values = [r[f"queue_lo_{k}_us"] for k in ("p50", "p99", "p999")]
        a.hlines(i, values[0], values[-1], color=COLORS[i], lw=2, alpha=0.5)
        for j, val in enumerate(values):
            a.scatter(val, i, color=COLORS[i], marker=["o", "s", "D"][j], s=37)
        a.text(
            1.04,
            i,
            "   /   ".join(map(number, values)),
            transform=a.get_yaxis_transform(),
            color=COLORS[i],
            size=10,
            weight="bold",
            va="center",
        )
    a.set_xscale("log")
    a.set_yticks(range(4), [f"{v}    {label}" for v, label in zip(VERSIONS, LABELS)])
    a.set_xlabel("Queue wait lower bound (µs, log)", color=MUTED, labelpad=7)
    a.text(
        1.04,
        1.07,
        "    /    ".join(names),
        transform=a.transAxes,
        color=INK,
        size=11,
        weight="bold",
    )
    a.set_title("Queue wait (µs)", loc="left", color=INK, weight="bold", pad=13)
    b.set_title("Overlap at or above P99", loc="left", color=INK, weight="bold", pad=13)
    left = np.zeros(4)
    for name, color, label in zip(
        ("sleep", "write", "both", "none"),
        ("#355F92", "#C96034", "#734D7A", "#B5C9D6"),
        ("Sleep only", "Write only", "Both", "Neither"),
    ):
        counts = np.array([r[f"{name}_group_tail_n"] for r in details])
        b.barh(range(4), counts, left=left, height=0.56, color=color, label=label)
        left += counts
    for i, n in enumerate(left):
        b.text(
            1.02,
            i,
            f"{n:,.0f}",
            transform=b.get_yaxis_transform(),
            color=INK,
            va="center",
            weight="bold",
        )
    b.set_xlim(0, left.max())
    b.set_yticks(range(4), VERSIONS)
    b.legend(
        loc="upper left",
        ncol=4,
        fontsize=9,
        frameon=False,
        bbox_to_anchor=(-0.05, -0.13),
        columnspacing=1,
    )
    for ax in (a, b):
        ax.set_ylim(3.5, -0.5)
        ax.tick_params(length=0, pad=6, colors=MUTED)
        ax.spines[:].set_visible(False)
        ax.set_axisbelow(True)
        ax.grid(axis="x", color="#D5E0E8")
    return save(
        root,
        fig,
        "diagnosis",
        "The lower bound is max(0, pop timestamp − push return timestamp). A background write can run concurrently with the foreground. Overlap alone cannot establish a cause.",
    )


CN = {
    **{k: f"{label}\n{unit}" for k, (_, label, unit) in (METRICS | TAIL).items()},
    "phase": "阶段",
    "rate": "目标速率\n条/s",
    "version": "版本",
    "runs": "总轮数",
    "run": "轮次\n从 0 开始",
    "name": "原始目录",
    "kind": "方案代号",
    "rates_passed": "速率通过\n轮数",
    "blocked_runs": "Book 受阻\n轮数",
    "seconds": "测量时长\ns",
    "rate_ok": "速率通过",
    "send_ok": "发送通过",
    "verified": "文件核验\n条",
    "n": "测量事件\n条",
    "writer_cpu": "Writer 前台\nCPU %",
    "bg_cpu": "后台写入\nCPU %",
    "market_mean_us": "接收→更新均值\nµs",
    "record_block_pct": "Book 受阻占比\n%",
    "record_blocks": "Book 受阻\n次数",
    "feed_block_ms": "Feed 入队受阻\nms",
    "overlap_s": "批写时完成 Add\n条/s",
    "write_pct": "批写占窗\n%",
    "sent_s": "发送\n条/s",
    "received_s": "接收\n条/s",
    "book_s": "更新\n条/s",
    "added_s": "Add 返回\n条/s",
    "written_s": "批写返回\n条/s",
    "peak_unadded": "待 Add 峰值\n条",
    "peak_unwritten": "待批写峰值\n条",
    "metric": "对比指标",
    "unit": "单位",
    "v2": "V2 中位数",
    "v3": "V3 中位数",
    "difference": "V3 − V2\n差值",
    "relative_pct": "相对变化\n%",
    "lower": "V3 较低\n轮数",
    "equal": "相同\n轮数",
    "higher": "V3 较高\n轮数",
    "rates_passed_v2": "V2 速率通过\n轮数",
    "rates_passed_v3": "V3 速率通过\n轮数",
    **{f"delta_run_{i}": f"第 {i} 轮\nV3 − V2" for i in range(3)},
    "market_p50_us": "接收→更新 P50\nµs",
    "send_book_p99_us": "发送→更新 P99\nµs",
    "batch_p50_us": "更新→批写 P50\nµs",
    "queue_lo_p50_us": "排队下界 P50\nµs",
    "queue_lo_p99_us": "排队下界 P99\nµs",
    "queue_lo_p999_us": "排队下界 P99.9\nµs",
    "queue_hi_p99_us": "排队上界 P99\nµs",
    "sleep_n": "Writer 休眠\n次数",
    "sleep_p99_us": "休眠 P99\nµs",
    "write_n": "批写调用\n次数",
    "write_p99_us": "批写调用 P99\nµs",
    "tail_n": "排队下界 ≥ P99\n条",
    "none_group_tail_n": "尾部无相交\n条",
    "sleep_group_tail_n": "尾部只遇休眠\n条",
    "write_group_tail_n": "尾部只遇批写\n条",
    "both_group_tail_n": "尾部两者皆遇\n条",
    "start_ms": "窗口起点\nms",
    "end_unadded": "窗末待 Add\n条",
    "end_unwritten": "窗末待批写\n条",
    "second": "测量第几秒",
    "sent": "发送\n条",
    "received": "接收\n条",
    "book": "更新\n条",
    "added": "Add 返回\n条",
    "cumulative_gap": "累计发送减更新\n条",
}


def decoded(path):
    def parse(v):
        if v in ("True", "False"):
            return v == "True"
        try:
            return json.loads(v)
        except ValueError:
            return v

    with path.open(encoding="utf-8-sig") as f:
        return [{k: parse(v) for k, v in r.items()} for r in csv.DictReader(f)]


def workbook(root, tables, plots):
    # 将图片嵌入文件，移动工作簿后仍可离线查阅。展示页只取主要字段，原始列单独保留。
    sheets = {}
    for phase in ("matrix", "confirm"):
        data = [r for r in tables["medians"] if r["phase"] == phase]
        if data:
            sheets[PHASES[phase] + "中位数"] = (
                data,
                [
                    "rate",
                    "version",
                    "runs",
                    "rates_passed",
                    *METRICS,
                    "batch_p999_ms",
                    "market_mean_us",
                    "market_p50_us",
                    "send_book_p99_us",
                    "send_book_p999_us",
                    "batch_p50_us",
                    "writer_cpu",
                    "bg_cpu",
                    "blocked_runs",
                    "record_blocks",
                    "record_block_pct",
                    "feed_block_ms",
                    "overlap_s",
                    "write_pct",
                    "sent_s",
                    "received_s",
                    "book_s",
                    "added_s",
                    "written_s",
                    "peak_unadded",
                    "peak_unwritten",
                ],
            )
            comp = [r for r in tables["comparisons"] if r["phase"] == phase]
            sheets[PHASES[phase] + " V3 对 V2"] = (comp, columns(comp)[1:])
    if tables["diagnosis"]:
        sheets["诊断结果"] = (
            tables["diagnosis"],
            [
                "rate",
                "version",
                "queue_lo_p50_us",
                "queue_lo_p99_us",
                "queue_lo_p999_us",
                "queue_hi_p99_us",
                "sleep_n",
                "sleep_p99_us",
                "write_n",
                "write_p99_us",
                "tail_n",
                "none_group_tail_n",
                "sleep_group_tail_n",
                "write_group_tail_n",
                "both_group_tail_n",
            ],
        )
    sheets["逐轮对照"] = (
        tables["trials"],
        [
            "phase",
            "rate",
            "version",
            "run",
            "rate_ok",
            "send_ok",
            *METRICS,
            "batch_p999_ms",
            "record_blocks",
            "record_block_pct",
            "feed_block_ms",
            "sent_s",
            "received_s",
            "book_s",
            "added_s",
            "written_s",
            "writer_cpu",
            "bg_cpu",
            "write_pct",
            "overlap_s",
            "n",
            "verified",
            "name",
        ],
    )
    for src, dest in [
        ("pooled", "合并行情统计"),
        ("windows", "逐窗 100 ms"),
        ("seconds", "逐秒吞吐"),
        ("trials", "原始逐轮"),
        ("medians", "原始中位数"),
        ("diagnosis", "原始诊断"),
        ("handoff", "交接计时"),
        ("collisions", "原始交接顺序"),
        ("example", "原始交接时间线"),
    ]:
        if tables.get(src):
            sheets[dest] = (tables[src], columns(tables[src]))

    with xlsxwriter.Workbook(root / "writer-combo.xlsx", {"strings_to_formulas": False}) as book:

        def fmt(**opts):
            return book.add_format(
                {
                    "font_name": "Microsoft YaHei",
                    "font_size": 10,
                    "font_color": INK,
                    "valign": "vcenter",
                    **opts,
                }
            )

        title = fmt(font_color="white", bg_color=INK, bold=True, font_size=17, indent=1)
        heading_style = fmt(
            font_color="white", bg_color=INK, bold=True, text_wrap=True, align="center"
        )
        section = fmt(font_color="white", bg_color=COLORS[2], bold=True, indent=1)
        info = fmt(font_size=11, indent=1, text_wrap=True)
        nav = fmt(font_color="#19599C", underline=True, bg_color=BAND, indent=1)
        miss = fmt(font_color="#952C15", bg_color="#FFE1D3", bold=True)
        versions = {
            v: fmt(font_color=c, bold=True, align="center") for v, c in zip(VERSIONS, COLORS)
        }
        formats = [
            {
                tp: fmt(bg_color=bg, num_format=spec)
                for tp, spec in (
                    (int, "#,##0"),
                    (float, "#,##0.0000####;-#,##0.0000####;0"),
                    (str, "General"),
                )
            }
            for bg in ("#FFFFFF", "#F1F6FA")
        ]
        home = book.add_worksheet("导读")
        home.hide_gridlines(2)
        home.set_column(0, 3, 35)
        home.set_default_row(25)
        home.set_row(0, 39)
        home.merge_range("A1:D1", "QBOOK    /    Writer 等待与并行写入对照", title)
        for col, (v, txt) in enumerate(
            zip(VERSIONS, ("休眠 + 同步", "PAUSE + 同步", "休眠 + 并行", "PAUSE + 并行"))
        ):
            home.write(1, col, v + "    " + txt, versions[v])
        home.merge_range("A3:D3", "数据表    /    点击名称可跳转，每页左上角可返回", section)
        line = 3
        for items in (sheets, plots):
            for index, dest in enumerate(items):
                home.write_url(line + index // 4, index % 4, f"internal:'{dest}'!A1", nav, dest)
            line += (len(items) + 3) // 4
            text = (
                "图表    /    按阶段单独绘制"
                if items is sheets
                else "口径    /    单轮分位数跨轮取中位数，各阶段独立统计"
            )
            home.merge_range(line, 0, line, 3, text, section)
            line += 1
        notes = []
        for phase, label in PHASES.items():
            t = [r for r in tables["trials"] if r["phase"] == phase]
            if t:
                r = t[0]
                notes.append(
                    f"{label}    预热 {r['warm']} s，测量 {r['seconds']} s，保护 {r['guard']} s。共 {len(t)} 轮，"
                    f"{sum(x['rate_ok'] for x in t)} 轮跟上目标速率。每轮文件均已核验。"
                )
        notes.extend(
            [
                "合并行情统计按各轮行情数加权，包含速率偏离轮。原始中位数和图表先算每轮指标，再取中位数。波动较大时两者可能差很多。",
                "Market 从本机接收算到订单簿更新完成。Writer 从更新算到 Add 返回。Batch 从更新算到该笔所属批次的 WriteTable 返回。",
                "批写返回不保证断电安全。Add 可以先于批写返回。延迟按计划事件序号选取，计入晚到的完成结果。吞吐按测量墙钟窗口计数。",
                "发送每秒偏差须在 1% 内，发送迟到中位数从首秒到末秒增加不超过 1 ms。接收、更新、Add 的全窗平均速率也须在目标 1% 内。",
                "速率未通过的轮次均保留。逐轮对照可按速率通过列筛查。文件核验含初始化、预热和保护时段。图中菱形及标数为各轮中位数。",
                "Book 受阻按 RecordQueue 入队首次失败至重试成功与测量窗的重合时长累计。未完成数量含在途处理，不含快照。峰值每 100 ms 采样。",
                "Writer 总 CPU 为前台与后台写入线程之和。服务总 CPU 指服务进程，100% 对应一个逻辑 CPU。CPU 和占比均以百分数显示。",
                "差值取 V3 中位数减 V2 中位数。百分数相减单位为百分点。相对变化用差值除以 V2 中位数，分母为零时留空。",
                "方向计数按同轮编号的差值统计，仅描述观察到的方向。每轮独立执行。网络、调度与 I/O 波动都可能影响结果。",
                "诊断单独启用逐笔探针。排队下界取出队时刻减入队返回时刻，负值按零计。区间相交只能说明同时发生。",
                "原始表保留字段名。延迟后缀 us、ms、ns 分别表示微秒、毫秒、纳秒。p999 表示 P99.9。空白表示无适用值或样本不足。",
            ]
        )
        if "handoff" in tables:
            notes.append(
                "交接计时是独立诊断。Drain 为前台等待上批交接的调用，slow 为排队下界超过 100 µs，tail 为达到本轮排队 P99.9 的事件。"
            )
            notes.append(
                "drain_pct 是正式测量窗口内前台处于 Flush → Drain 的时间占比。slow_overlaps_drain 是排队下界超过 100 µs 且与 Drain 相交的记录数。"
            )
        if tables.get("collisions"):
            notes.append(
                f"交接顺序记录 V3 在 10 万条/s 单轮诊断中 {len(tables['collisions'])} 次超过 100 µs 的 Drain，"
                "gap_ms 按相邻两次开始时刻计算。批序号包含预热。"
            )
        if tables.get("example"):
            notes.append(
                "交接时间线选用上述速率下与上一批写入重叠的最长 Drain。start_us 以该笔上一批写入开始为零，relative_to_window_us 以测量窗口开始为零。"
            )
        for msg in notes:
            home.merge_range(line, 0, line, 3, msg, info)
            home.set_row(line, 32)
            line += 1
        home.set_zoom(85)
        home.set_landscape()
        home.fit_to_pages(1, 1)

        def page(name, color):
            sheet = book.add_worksheet(name)
            sheet.set_tab_color(color)
            sheet.set_zoom(85)
            sheet.hide_gridlines(2)
            sheet.set_default_row(20)
            sheet.write_url("A1", "internal:'导读'!A1", nav, "← 导读")
            sheet.set_landscape()
            return sheet

        for name, (rows, keys) in sheets.items():
            raw = name.startswith("原始") or name == "交接计时"
            ws = page(name, MUTED if raw else COLORS[2])
            ws.freeze_panes(2, 4 if "逐" in name else 2)
            ws.set_row(1, 40)
            ws.merge_range(0, 1, 0, min(6, len(keys) - 1), name, section)
            if name == "交接计时" and "交接计时图" in plots:
                ws.write_url("H1", "internal:'交接计时图'!A1", nav, "查看交接计时图")
            ws.autofilter(1, 0, len(rows) + 1, len(keys) - 1)
            ws.repeat_rows(0, 1)
            for col, key in enumerate(keys):
                label = key if raw else CN.get(key, key)
                width = max(len(s.encode("gb18030")) for s in label.splitlines())
                ws.set_column(
                    col, col, max(18, width + 5, {"name": 36, "metric": 27, "args": 43}.get(key, 0))
                )
                ws.write(1, col, label, heading_style)
                for i, row in enumerate(rows):
                    value = row.get(key)
                    if not raw and key == "phase":
                        value = PHASES[value]
                    if key == "metric":
                        value = METRICS[value][1]
                    style = formats[i % 2].get(type(value), formats[i % 2][str])
                    if key == "version":
                        style = versions[value]
                    if (key in ("rate_ok", "send_ok") and value is False) or (
                        key.startswith("rates_passed") and value < row["runs"]
                    ):
                        style = miss
                    ws.write(i + 2, col, value, style)
        for name, path in plots.items():
            sheet = page(name, COLORS[0])
            sheet.set_column("A:D", 18)
            sheet.merge_range("B1:L1", name, section)
            if name == "交接计时图":
                sheet.write_url("B2", "internal:'交接计时'!A1", nav, "查看原始数据")
                for column, target in (("C2", "原始交接顺序"), ("D2", "原始交接时间线")):
                    if target in sheets:
                        sheet.write_url(column, f"internal:'{target}'!A1", nav, target)
            sheet.insert_image(
                "A3", str(path), {"description": name, "x_scale": 0.90, "y_scale": 0.90}
            )
            sheet.fit_to_pages(1, 1)


def main():
    root = Path(os.environ["QW_RESULTS"])
    trials, windows, seconds, details = load(root)
    groups, medians, comparisons = aggregate(trials)
    pooled = []
    for (phase, rate, version), rows in groups.items():
        n = sum(x["n"] for x in rows)
        total = sum(x["over_1ms"] for x in rows)
        pooled.append(dict(
            phase=phase, rate=rate, version=version, runs=len(rows),
            rates_passed=sum(x["rate_ok"] for x in rows),
            n=n, over_1ms=total, over_1ms_pct=100 * total / n,
            **{k + "_mean_us": sum(x[k + "_mean_us"] * x["n"] for x in rows) / n
               for k in ("market", "writer", "batch", "send_book")},
        ))
    tables = dict(
        pooled=pooled,
        trials=trials,
        medians=medians,
        comparisons=comparisons,
        diagnosis=details,
        windows=windows,
        seconds=seconds,
    )
    for key, data in tables.items():
        if data:
            table(root / f"{key}.csv", data)
    for key in ("handoff", "collisions", "example"):
        path = root / (key + ".csv")
        if path.is_file():
            tables[key] = decoded(path)
    plots = {}
    for phase, label in PHASES.items():
        rows = [t for t in trials if t["phase"] == phase]
        if not rows:
            continue
        if phase == "diagnosis":
            plots["诊断排队图"] = diagnostic(root, rows, details)
            continue
        for key, title in [("latency", "延迟图"), ("tail", "长尾图"), ("pressure", "背压图")]:
            plots[label + title] = spread(root, rows, groups, key)
        plots[label + "差值图"] = difference(root, rows, comparisons)
        if phase == "confirm":
            for rate in sorted({r["rate"] for r in rows}):
                plots[f"复测时序图 {rate}"] = timeline(
                    root, [r for r in rows if r["rate"] == rate], windows
                )
    if "handoff" in tables and (root / "handoff.png").is_file():
        plots["交接计时图"] = root / "handoff.png"
    workbook(root, tables, plots)
    print(
        {key: len(data) for key, data in tables.items()},
        len(plots),
        "幅图",
        root / "writer-combo.xlsx",
    )


if __name__ == "__main__":
    main()
