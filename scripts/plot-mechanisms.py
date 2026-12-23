"""用逐轮和分窗 CSV 重绘完整 Qbook 服务的等待、通知与 TCP 写入实验。"""

import argparse
import csv
import math
from collections import defaultdict
from pathlib import Path
from statistics import median

INK, MUTED, TEAL, BLUE, AMBER = "#12334A", "#4D6375", "#006F63", "#2D51A3", "#AA4718"
LIGHT = "#F1F5F8"
NAMES = {
    "stock": "Original library",
    "V0": "Changes off",
    "V1": "Feed polling",
    "V2": "Both I/O threads",
    "V3": "Feed + both I/O",
    "V4": "Outer spin",
    "V5": "Inner spin",
    "V6": "Defer EPOLLOUT",
}
SHORT = ("screen", "burst")
LONG = ("confirm", "sustain")
KEYS = ("phase", "rate", "burst", "warm", "seconds", "guard", "n")
P99, P999, CPU = "send_book99_us", "send_book999_us", "total_cpu"
METRICS = (
    "send_book_min_us",
    "send_book_mean_us",
    "send_book_p50_us",
    P99,
    P999,
    "send_book_max_us",
    "plan_book99_us",
    "plan_book999_us",
    "under1_pct",
    "over1ms_ppm",
    "feed_cpu",
    CPU,
)


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def write(path, rows):
    if rows:
        with path.open("w", newline="") as stream:
            out = csv.DictWriter(stream, fieldnames=list(rows[0]))
            out.writeheader()
            out.writerows(rows)


def scenario(r):
    return (r["phase"], *(int(r[k]) for k in KEYS[1:]))


def describe(key):
    phase, rate, burst, _, seconds, _, _ = key
    pace = f"Bursts of {burst:,}" if burst else "Even spacing"
    return f"{phase.upper()}    /    {rate:,} msg/s    /    {pace}    /    {seconds} s per run"


def rank(v):
    return (list(NAMES).index(v) if v in NAMES else len(NAMES), v)


def label(r):
    v = r["variant"]
    budget = int(r.get("budget_us") or 0)
    extra = f" {budget} µs" if budget else ""
    if v not in NAMES:
        return v + extra
    return f"{v}   {NAMES[v]}{extra}"


def numeric(r, key):
    if r.get(key) in ("", "N/A", None):
        return None
    x = float(r[key])
    if not math.isfinite(x) or x < 0:
        raise ValueError(f"指标异常 {key}")
    return x


def groups(rows):
    # 排除诊断轮与独立通信。没有逐轮身份或同编号重复时不允许猜测配对。
    result = defaultdict(dict)
    seen, budgets = set(), {}
    for r in rows:
        if r["phase"] not in SHORT + LONG or r.get("group", "full") != "full":
            continue
        key, v, rep = scenario(r), r["variant"], int(r["rep"])
        if r["trial"] in seen or v in result[key, rep]:
            raise ValueError(f"重复轮次 {r['trial']}")
        if key[-1] != key[1] * key[4]:
            raise ValueError("正式样本数与窗口不符")
        budget = int(r.get("budget_us") or 0)
        if budgets.setdefault((key, v), budget) != budget:
            raise ValueError("同一场景的自旋预算不一致")
        if r["status"] == "OK":
            for metric in METRICS:
                if numeric(r, metric) is None and metric not in ("feed_cpu", CPU):
                    raise ValueError(f"有效轮缺少指标 {metric}")
        seen.add(r["trial"])
        result[key, rep][v] = r
    return result


def summarize(trials):
    # 按轮取中位数，不混合不同阶段、不同样本规模或时间边界。
    merged = defaultdict(list)
    for (key, _), batch in trials.items():
        for v, r in batch.items():
            merged[key, v].append(r)
    output = []
    for (key, v), rows in sorted(merged.items()):
        passed = [r for r in rows if r["status"] == "OK"]
        row = dict(
            zip(KEYS, key),
            variant=v,
            budget_us=rows[0].get("budget_us", 0),
            runs=len(rows),
            valid=len(passed),
        )
        for metric in METRICS:
            values = [numeric(r, metric) for r in passed]
            complete = values and None not in values
            row[metric] = median(values) if complete else None
            if metric in (P99, P999):
                row["best_" + metric] = min(values) if complete else None
                row["worst_" + metric] = max(values) if complete else None
        output.append(row)
    return output


def pairs(trials):
    """仅同一场景同一轮号比较。负变化表示延迟或开销降低。"""
    result = []
    for (key, rep), batch in sorted(trials.items()):
        for v in sorted(batch, key=rank):
            refs = {"V0"} if v != "V0" else set()
            if v not in ("V0", "stock"):
                refs.add("stock")
            if v == "V3":
                refs.update(("V1", "V2"))
            if v == "V5":
                refs.add("V4")
            if "+" in v:
                parts = v.split("+")
                refs.update(parts)
                # 同时保留删去一项后的策略，避免把组合效果都归到最后一项。
                refs.update("+".join(x for x in parts if x != p) for p in parts)
                if set(parts) == {"V2", "V5", "V6"}:
                    refs.add("V3+V6")
                if set(parts) == {"V2", "V5"}:
                    refs.add("V3")
            for ref in sorted(refs.intersection(batch), key=rank):
                a, b = batch[ref], batch[v]
                if ref == "V4" and v == "V5" and a["budget_us"] != b["budget_us"]:
                    raise ValueError("内外等待预算不匹配")
                ok = a["status"] == b["status"] == "OK"
                row = dict(
                    zip(KEYS, key),
                    rep=rep,
                    baseline=ref,
                    variant=v,
                    ref=a["trial"],
                    candidate=b["trial"],
                    comparable=int(ok),
                )
                for metric in METRICS:
                    x, y = (numeric(r, metric) if ok else None for r in (a, b))
                    valid = x is not None and y is not None
                    row[metric + "_delta"] = y - x if valid else None
                    if metric.endswith("_us"):
                        row[metric + "_change_pct"] = (
                            100 * (y / x - 1) if valid and x else None
                        )
                result.append(row)
    return result


def fmt(x, k):
    if x is None:
        return "—"
    if k == "under1_pct":
        return f"{x:.5g}%"
    if k.endswith("_cpu"):
        return f"{x:.1f}%"
    if k == "over1ms_ppm":
        return f"{x:,.1f}"
    return f"{x:,.3f}"


def matrix(plt, sections, path, individual=False):
    """横条只对比同场景下的实际发送至更新 P99，各列注明统计口径。"""
    if not sections:
        return
    step = 0.44
    height = 2.3 + sum(1.32 + step * len(block) for block in sections.values())
    width = 17.2
    fig = plt.figure(figsize=(width, height))
    ax = fig.add_axes([0, 0, 1, 1], xlim=(0, width), ylim=(height, 0))
    ax.axis("off")

    def put(x, y, text, size=10, bold=False, color=INK, align="left"):
        ax.text(
            x,
            y,
            text,
            va="center",
            ha=align,
            color=color,
            fontsize=size,
            weight="bold" if bold else "normal",
        )

    put(
        0.42,
        0.31,
        "QBOOK    /    ZEROMQ TCP    /    SAME HOST    /    FULL SERVICE",
        10,
        True,
        TEAL,
    )
    title = (
        "Long runs, shown individually"
        if individual
        else "Latency and CPU across mechanisms"
    )
    put(0.4, 0.77, title, 22, True)
    xcols = [
        3.65,
        4.7,
        5.7,
        8.02,
        9.19,
        10.44,
        11.63,
        12.71,
        13.77,
        14.84,
        15.87,
        16.87,
    ]
    titles = (
        "Min",
        "Mean",
        "P50",
        "P99",
        "P99.9",
        "Max",
        "P99",
        "P99.9",
        "<1 µs",
        ">1 ms / M",
        "Feed",
        "All",
    )
    y = 1.31
    for key, block in sorted(
        sections.items(), key=lambda item: (SHORT + LONG).index(item[0][0])
    ):
        put(0.43, y, describe(key), 12, True)
        y += 0.35
        for x, name, c in [
            (3.01, "ACTUAL SEND TO BOOK   /   µs", TEAL),
            (10.76, "PLAN TO BOOK   /   µs", BLUE),
            (13, "ACTUAL SEND TO BOOK", MUTED),
            (15.43, "CPU", MUTED),
        ]:
            put(x, y, name, 9.1, True, c)
        y += 0.30
        put(0.5, y, "Policy", 10, True, MUTED)
        put(2.7, y, "Run" if individual else "Valid", 9.6, True, MUTED, "right")
        for x, k, name in zip(xcols, METRICS, titles):
            put(x, y, name, 9.7, True, TEAL if k == P99 else MUTED, "right")
        y += 0.34
        peak = max([r[P99] or 0 for r in block] + [0.001])
        for j, row in enumerate(block):
            if j % 2 == 0:
                ax.axhspan(
                    y - step / 2,
                    y + step / 2,
                    xmin=0.021,
                    xmax=0.989,
                    color=LIGHT,
                    lw=0,
                )
            put(0.49, y, label(row), 9.7, True)
            ok = row["valid"] == row["runs"]
            status = f"#{row['rep']}" if individual else f"{row['valid']}/{row['runs']}"
            put(2.7, y, status, 9.6, True, MUTED if ok else AMBER, "right")
            if row[P99] is not None:
                ax.barh(y, 1.08 * row[P99] / peak, left=5.96, height=0.12, color=TEAL)
            for x, k in zip(xcols, METRICS):
                c = TEAL if k == P99 else BLUE if k.startswith("plan_") else INK
                put(
                    x, y, fmt(row[k], k), 10, k in (P99, "send_book_min_us"), c, "right"
                )
            y += step
        y += 0.33
    caption = (
        "Each row shows one run."
        if individual
        else "Each value is the median of valid runs."
    )
    put(
        0.42,
        height - 0.61,
        caption
        + "  Bars compare P99 within each section. Plan includes late sends. >1 ms / M counts messages over 1 ms per million.",
        10,
        color=MUTED,
    )
    put(
        0.42,
        height - 0.29,
        "CPU includes both processes and the generator. 100% equals one logical CPU. A dash indicates an unavailable value or an invalid run.",
        10,
        color=MUTED,
    )
    fig.savefig(path, dpi=145)
    plt.close(fig)


def independent(plt, trials, path):
    """每轮一行，三列各自按场景缩放，保留长尾波动。"""
    sections = defaultdict(list)
    for (key, rep), batch in sorted(trials.items()):
        if key[0] in SHORT:
            sections[key].extend(batch.values())
    if not sections:
        return
    step = 0.31
    height = 1.92 + sum(1.2 + step * len(rows) for rows in sections.values())
    width = 15.6
    fig = plt.figure(figsize=(width, height))
    ax = fig.add_axes([0, 0, 1, 1], xlim=(0, width), ylim=(height, 0))
    ax.axis("off")

    def put(x, y, name, c=INK, bold=False, size=10, ha="left"):
        ax.text(
            x,
            y,
            name,
            va="center",
            ha=ha,
            fontsize=size,
            color=c,
            weight="bold" if bold else "normal",
        )

    put(0.4, 0.42, "How consistent were the individual runs?", bold=True, size=20)
    put(
        0.4,
        0.9,
        "Same-host ZeroMQ TCP    /    Each row is a separate run. Latency starts at the actual send and ends at the order book update.",
        MUTED,
        size=11,
    )
    y = 1.48
    for key, rows in sorted(sections.items(), key=lambda item: SHORT.index(item[0][0])):
        put(0.4, y, describe(key), bold=True, size=12)
        y += 0.4
        put(0.48, y, "Policy", MUTED, True)
        put(2.43, y, "Run", MUTED, True)
        columns = (
            (3.1, P99, "P99    /    µs", TEAL),
            (7.24, P999, "P99.9    /    µs", AMBER),
            (11.38, CPU, "All CPU", BLUE),
        )
        valid = [r for r in rows if r["status"] == "OK"]
        peaks = {}
        for left, k, title, c in columns:
            peaks[k] = max([numeric(r, k) or 0 for r in valid] + [0.001])
            put(left, y, title, c, True)
            put(left + 3.74, y, "0 – " + fmt(peaks[k], k), MUTED, False, 9.2, "right")
        y += 0.37
        variants = sorted({r["variant"] for r in rows}, key=rank)
        for i, v in enumerate(variants):
            by_run = [r for r in rows if r["variant"] == v]
            if i % 2 == 0:
                ax.axhspan(
                    y - step / 2,
                    y + step * (len(by_run) - 0.5),
                    xmin=0.024,
                    xmax=0.99,
                    lw=0,
                    color=LIGHT,
                )
            put(
                0.48, y + (len(by_run) - 1) * step / 2, label(by_run[0]), INK, True, 9.5
            )
            for r in by_run:
                put(2.46, y, "#" + str(r["rep"]), MUTED)
                if r["status"] != "OK":
                    put(3.1, y, r["status"], AMBER, True)
                else:
                    for left, k, _, c in columns:
                        x = numeric(r, k)
                        if x is not None:
                            ax.barh(
                                y, 2.74 * x / peaks[k], left=left, height=0.115, color=c
                            )
                        put(left + 3.74, y, fmt(x, k), c, True, 10, "right")
                y += step
        y += 0.43
    put(
        0.4,
        height - 0.26,
        "Bar lengths use a separate linear scale for each column and section. All CPU covers the sender and Qbook. 100% is one logical CPU.",
        MUTED,
    )
    fig.savefig(path, dpi=140)
    plt.close(fig)


def history(plt, trials, root):
    """每轮独享时间轴，按计划时刻分窗，曲线从实际发送开始计时。"""
    selected = [
        batch[v]
        for (key, _), batch in sorted(trials.items())
        if key[0] in LONG
        for v in sorted(batch, key=rank)
        if batch[v]["status"] == "OK"
    ]
    if not selected:
        return
    windows = defaultdict(list)
    for r in read(root / "windows.csv"):
        windows[r["trial"]].append(r)
    channels = {}
    for r in selected:
        name = r["trial"]
        points = sorted(windows[name], key=lambda x: int(x["index"]))
        if [int(p["index"]) for p in points] != list(range(10 * int(r["seconds"]))):
            raise ValueError(f"时间窗不连续 {name}")
        channels[name] = [[numeric(p, k) for p in points] for k in (P99, P999)]
        if any(x is None or x <= 0 for seq in channels[name] for x in seq):
            raise ValueError(f"无效的分窗分位数 {name}")
    values = [x for pair in channels.values() for seq in pair for x in seq]
    height = 2.18 + 2.54 * len(selected)
    fig = plt.figure(figsize=(14, height))

    def put(x, y, s, c=INK, bold=False, size=10):
        fig.text(
            x,
            1 - y / height,
            s,
            color=c,
            weight="bold" if bold else "normal",
            size=size,
        )

    put(0.05, 0.49, "When did the tail latency spike?", bold=True, size=20)
    put(
        0.05,
        0.88,
        "Same-host TCP    /    Actual send to book update    /    Each point covers 100 ms of scheduled arrivals. The vertical scale is logarithmic.",
        MUTED,
        size=10.7,
    )
    for i, r in enumerate(selected):
        y = 1.44 + 2.54 * i
        put(0.05, y, label(r) + "    /    #" + r["rep"], bold=True, size=11.8)
        put(0.33, y, describe(scenario(r)), MUTED, size=10.2)
        ax = fig.add_axes([0.079, 1 - (y + 1.97) / height, 0.696, 1.79 / height])
        ax.set_yscale("log")
        ax.set_ylim(min(values) / 1.4, max(values) * 1.4)
        ax.set_xlim(0, int(r["seconds"]))
        if min(values) < 1000 < max(values):
            ax.axhline(1000, color=MUTED, lw=0.85, ls="--", zorder=1)
            ax.text(
                0.995,
                1000,
                "1 ms",
                transform=ax.get_yaxis_transform(),
                ha="right",
                va="bottom",
                size=8.5,
                color=MUTED,
            )
        ax.grid(axis="y", alpha=0.27)
        ax.spines[["top", "right"]].set_visible(False)
        ax.set_ylabel("Latency (µs)", color=INK)
        ax.tick_params(labelsize=9)
        for j, (seq, c, field) in enumerate(
            zip(channels[r["trial"]], (TEAL, AMBER), ("P99", "P99.9"))
        ):
            ax.plot([(m + 0.5) / 10 for m in range(len(seq))], seq, lw=1.35, color=c)
            peak = seq.index(max(seq))
            ax.scatter((peak + 0.5) / 10, max(seq), s=20, color=c)
            put(0.8, y + 0.66 + 0.8 * j, field + "   /   peak window", c, True, 10)
            put(
                0.8,
                y + 0.94 + 0.8 * j,
                f"{max(seq):,.3f} µs at {peak/10:.1f} s",
                INK,
                size=10.3,
            )
    put(
        0.05,
        height - 0.24,
        "Horizontal axis shows seconds within each independent run. Labels give the start time of each peak window. Whole-run values appear in confirm.png.",
        MUTED,
    )
    fig.savefig(root / "tails.png", dpi=140)
    plt.close(fig)


def diagnostics(rows, rx, tx):
    """按试验身份连接诊断表。接收端计正式帧，发送端计全连接生命周期。"""

    def index(data):
        result = {r["trial"]: r for r in data}
        if len(result) != len(data):
            raise ValueError("诊断记录重复")
        return result

    by_rx, by_tx = index(rx), index(tx)
    data = []
    for r in rows:
        if r["phase"] != "diag" or r["group"] != "full" or r["status"] != "OK":
            continue
        name = r["trial"]
        a, b = by_rx[name], by_tx[name]
        recv, verified = int(a["recv"]), int(r["verified"])
        if not (
            recv == int(r["n"]) > 0
            and verified >= recv
            and a["diag"] == "1"
            and b["mode"] in ("shadow", "diag")
        ):
            raise ValueError(f"诊断窗口错误 {name}")
        gap = int(a["gaps"])
        spins, hits = int(a["spins"]), int(a["hits"])
        if not 0 <= hits <= spins or not 0 <= int(a["le5"]) <= int(a["le12"]) <= gap:
            raise ValueError("接收端诊断计数错误")
        # 外层轮询没有内部尝试计数。V5 的 gap 只覆盖漏过自旋窗口的消息。
        inner = int(a["rx_us"]) > 0
        baseline = r["variant"] == "V0" and gap > 0
        delay_n = int(b["delay_n"])
        data.append(
            dict(
                trial=name,
                variant=r["variant"],
                rep=r["rep"],
                budget_us=r["budget_us"],
                rate=r["rate"],
                burst=r["burst"],
                measured=recv,
                verified=verified,
                activations_10k=10000 * int(a["activate"]) / recv,
                signals_10k=10000 * int(a["signals"]) / recv,
                inner_attempts=spins if inner else None,
                inner_hits=hits if inner else None,
                hit_pct=100 * hits / spins if inner and spins else None,
                base_le5_pct=100 * int(a["le5"]) / gap if baseline else None,
                base_le12_pct=100 * int(a["le12"]) / gap if baseline else None,
                tx_mode=b["mode"],
                eligible=int(b["candidates"]),
                skipped=int(b["skipped"]) if b["mode"] == "diag" else None,
                ctl_set_10k=10000 * int(b["ctl_add"]) / verified,
                ctl_clear_10k=10000 * int(b["ctl_del"]) / verified,
                restart_to_write_ns=int(b["delay_ns"]) / delay_n if delay_n else None,
            )
        )
    return sorted(data, key=lambda r: (int(r["rep"]), rank(r["variant"])))


def diagnostic_chart(plt, data, root):
    if not data:
        return
    write(root / "diagnostics.csv", data)
    step = 0.45
    height = 4.86 + 2 * len(data) * step
    width = 14.8
    fig = plt.figure(figsize=(width, height))
    ax = fig.add_axes((0, 0, 1, 1), xlim=(0, width), ylim=(height, 0))
    ax.axis("off")

    def put(x, y, s, color=INK, size=10.6, bold=False, ha="left"):
        ax.text(
            x,
            y,
            s,
            va="center",
            ha=ha,
            fontsize=size,
            color=color,
            weight="bold" if bold else "normal",
        )

    put(0.4, 0.30, "QBOOK    /    ZEROMQ TCP    /    INSTRUMENTED RUNS", TEAL, 10, True)
    put(0.39, 0.75, "How often did the new mechanisms avoid work?", INK, 20, True)
    put(
        0.4,
        1.13,
        "Diagnostic counters are collected separately. Compare latency and CPU in the full-service performance charts.",
        MUTED,
    )
    panels = [
        (
            "A    Receiver notifications matched to empty reads",
            TEAL,
            "Signals and activations per 10,000 measured messages. Inner attempts and hits count events across the measurement window.",
            [
                ("signals_10k", "Signals"),
                ("activations_10k", "Activations"),
                ("inner_attempts", "Inner attempts"),
                ("inner_hits", "Inner hits"),
                ("hit_pct", "Hit rate"),
            ],
        ),
        (
            "B    Sender writable events",
            BLUE,
            "Set and clear operations per 10,000 verified frames, including initialization, warmup and guard. Time is the mean from idle restart to write attempt.",
            [
                ("ctl_set_10k", "Set EPOLLOUT"),
                ("ctl_clear_10k", "Clear EPOLLOUT"),
                ("eligible", "Eligible"),
                ("skipped", "Skipped"),
                ("restart_to_write_ns", "To write (ns)"),
            ],
        ),
    ]
    y = 1.66
    for title, c, note, metrics in panels:
        put(0.4, y, title, c, 13, True)
        y += 0.34
        put(0.4, y, note, MUTED, 10.3)
        y += 0.4
        put(0.48, y, "Policy", MUTED, 10, True)
        put(2.79, y, "Run", MUTED, 10, True)
        xs = (7.13, 9.05, 10.9, 12.58, 14.32)
        for x, (_, text) in zip(xs, metrics):
            put(x, y, text, MUTED, 10, True, "right")
        y += 0.36
        for j, r in enumerate(data):
            if j % 2 == 0:
                ax.axhspan(
                    y - step / 2, y + step / 2, xmin=0.025, xmax=0.98, color=LIGHT, lw=0
                )
            put(0.48, y, label(r), INK, 10.5, True)
            put(2.88, y, "#" + r["rep"], MUTED)
            for i, (x, (k, _)) in enumerate(zip(xs, metrics)):
                v = r[k]
                if i == 0:
                    ax.barh(y, 2.68 * v / 10000, left=3.5, height=0.14, color=c)
                text = (
                    "—"
                    if v is None
                    else (
                        f"{v:,}"
                        if isinstance(v, int)
                        else f"{v:,.2f}" + ("%" if k == "hit_pct" else "")
                    )
                )
                put(x, y, text, c if i == 0 else INK, 10.6, i == 0, "right")
            y += step
        y += 0.27
    put(
        0.4,
        height - 0.32,
        "Bars use zero to 10,000. Eligible and skipped are counts of restarts. A dash means no internal spin or no write deferral was enabled.",
        MUTED,
        10.3,
    )
    fig.savefig(root / "diagnostics.png", dpi=145)
    plt.close(fig)


def main(root):
    import matplotlib
    from mechanism_chart import render

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    rows = read(root / "trials.csv")
    if any(r["phase"] == "diag" for r in rows):
        diagnostic_chart(
            plt, diagnostics(rows, read(root / "rx.csv"), read(root / "tx.csv")), root
        )
    trials = groups(rows)
    if not trials:
        raise ValueError("没有可用的完整服务轮次")
    summary = summarize(trials)
    short, long = defaultdict(list), defaultdict(list)
    for r in summary:
        if r["phase"] in SHORT:
            short[scenario(r)].append(r)
    for (key, rep), batch in sorted(trials.items()):
        if key[0] in LONG:
            for v in sorted(batch, key=rank):
                row = summarize({(key, rep): {v: batch[v]}})[0]
                long[key].append(dict(row, rep=rep))
    for rows in short.values():
        rows.sort(key=lambda r: rank(r["variant"]))
    write(root / "summary.csv", summary)
    write(root / "pairs.csv", pairs(trials))
    matrix(plt, short, root / "overview.png")
    independent(plt, trials, root / "runs.png")
    matrix(plt, long, root / "confirm.png", individual=True)
    history(plt, trials, root)
    render(root)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    main(parser.parse_args().root)
