"""从归档 CSV 重绘接收实验。中文图需要用户本机支持简体中文的字体，或通过 --font 指定。"""

import argparse
from collections import defaultdict
import csv
from html import escape
import io
from pathlib import Path
from statistics import median
import zipfile

import matplotlib

matplotlib.use("Agg")
from matplotlib import font_manager, pyplot as plt, ticker
import numpy as np
from PIL import Image

from latency_analysis import check

DARK = "#172f45"
MUTED = "#47647a"
GRAY = "#627e96"
GREEN = "#007967"
BLUE = "#2866ad"
ORANGE = "#b4531d"
MAGENTA = "#8a4482"
BG = "#f8fafc"
GRID = "#dce5ec"
COLORS = [GRAY, GREEN, BLUE, ORANGE]
DESC = {
    "D128": "V7D128 基线",
    "B": "V11B · 保持活跃",
    "C8": "V11C · 8 次",
    "C32": "V11C · 32 次",
    "C128": "V11C · 128 次",
    "T1": "V12B · 试读 1 次",
    "T4": "V12B · 试读 4 次",
    "F1": "V12C · 追读 1 次",
    "F4": "V12C · 追读 4 次",
    "IOn": "登记可读事件",
    "IOff": "取消可读登记",
    "Pool2": "C128+T1 加两块备用",
}


def setup(font):
    if font:
        font_manager.fontManager.addfont(font)
        name = font_manager.FontProperties(fname=font).get_name()
    else:
        names = {f.name for f in font_manager.fontManager.ttflist}
        name = next(
            (
                s
                for s in (
                    "Noto Sans CJK SC",
                    "Source Han Sans SC",
                    "Microsoft YaHei",
                    "PingFang SC",
                    "WenQuanYi Zen Hei",
                )
                if s in names
            ),
            None,
        )
        if not name:
            raise ValueError("请指定 --font，见 benchmarks/transport/README.md")
    plt.rcParams.update(
        {
            "font.family": ["DejaVu Sans", name],
            "font.size": 11,
            "text.color": DARK,
            "axes.labelcolor": MUTED,
            "xtick.color": MUTED,
            "ytick.color": DARK,
            "axes.spines.top": False,
            "axes.spines.bottom": False,
            "axes.spines.left": False,
            "axes.spines.right": False,
            "axes.unicode_minus": False,
            "axes.facecolor": BG,
            "figure.facecolor": BG,
            "axes.titleweight": "bold",
            "axes.axisbelow": True,
        }
    )


def read(out, name):
    with (out / (name + ".csv")).open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def chart(title, caption, foot, width=14, height=8):
    fig = plt.figure(figsize=(width, height))
    fig.text(0.043, 1 - 0.45 / height, title, fontsize=20, weight="bold")
    fig.text(0.044, 1 - 0.79 / height, caption, color=MUTED, fontsize=11.4)
    fig.text(0.043, 0.21 / height, foot, color=MUTED, fontsize=10.6)
    return fig


def grid(ax, title, axis="x"):
    ax.grid(axis=axis, color=GRID, linewidth=0.85)
    ax.tick_params(length=0, pad=7)
    ax.set_title(title, loc="left", pad=12, fontsize=12.5)


def save(fig, out, name):
    blob = io.BytesIO()
    fig.savefig(blob, dpi=140)
    plt.close(fig)
    buf = blob.getvalue()
    pic = Image.open(io.BytesIO(buf))
    check(pic.width > 1400 and pic.height >= 600, "图像尺寸")
    pic.verify()
    (out / (name + ".png")).write_bytes(buf)


def subset(rows, phase, burst=0):
    return [
        r
        for r in rows
        if r["phase"] == phase and int(r["burst"]) == burst and r.get("status", "OK") == "OK"
    ]


def order(rows):
    pair = next(r["variant"] for r in subset(rows, "confirm") if "+" in r["variant"])
    h, t = pair.split("+")
    return ["D128", h, t, pair]


def label(name):
    if "+" in name:
        return "组合 · " + name
    return DESC[name]


def bars(ax, labels, values, colors, title, *, digits=3, points=None, xlabels=True, bound=None):
    grid(ax, title)
    y = np.arange(len(labels))
    ax.set_yticks(y, labels if xlabels else [""] * len(labels))
    top = max(values + [0.01] + ([max(max(x) for x in points)] if points else []))
    ax.barh(y, values, color=colors, height=0.54, alpha=0.90)
    if points:
        for i, x in enumerate(points):
            ax.scatter(
                x,
                np.linspace(i - 0.17, i + 0.17, len(x)),
                s=25,
                c="white",
                edgecolors=DARK,
                lw=0.95,
                zorder=4,
            )
    if bound is not None:
        ax.axvline(bound, color=MAGENTA, lw=1.3, ls="--")
        top = max(top, bound)
    ax.set_xlim(0, top * 1.3)
    ax.set_ylim(len(labels) - 0.45, -0.55)
    ax.xaxis.set_major_locator(ticker.MaxNLocator(5))
    if points:
        ax.text(
            0.995, 1.076, "中位数", ha="right", transform=ax.transAxes, fontsize=10, color=MUTED
        )
    for i, x in enumerate(values):
        ax.text(
            top * 1.29 if points else x + 0.026 * top,
            i,
            f"{x:,.{digits}f}",
            ha="right" if points else "left",
            bbox=dict(facecolor=BG, edgecolor="none", pad=1),
            va="center",
            fontsize=10.5,
            color=colors[i],
            weight="bold",
        )


def panel(out, rows, phase):
    names = order(rows) if phase == "confirm" else ["D128", "B", "C8", "C32", "C128", "T1", "T4"]
    colors = COLORS if phase == "confirm" else [GRAY] + [GREEN] * 4 + [BLUE] * 2
    n = 4 if phase == "confirm" else 3
    duration = "30" if phase == "confirm" else "4"
    title = (
        "四组对照  /  哪一段优化传到了订单簿？"
        if phase == "confirm"
        else "接收端初筛  /  保持队列活跃与主动读取 TCP"
    )
    fig = chart(
        title,
        f"同机 TCP  ·  每秒 10 万条  ·  每组 {n} 轮 × {duration} 秒  ·  圆点为独立轮次，柱长和数字为各轮中位数，单位 µs",
        "紫色虚线为平均通信延迟 5 µs 目标。P99.9 表示 99.9% 行情的延迟上界。上下图的横轴刻度不同。",
        height=8.7 if n == 4 else 10,
    )
    data = subset(rows, phase)
    g = fig.add_gridspec(
        2, 2, left=0.168, right=0.977, bottom=0.10, top=0.835, hspace=0.33, wspace=0.17
    )
    for k, (key, title) in enumerate(
        [
            ("mean_us", "实际发送 → Feed　平均延迟"),
            ("send_book_mean_us", "实际发送 → Book　平均延迟"),
            ("p999_us", "实际发送 → Feed　P99.9"),
            ("send_book999_us", "实际发送 → Book　P99.9"),
        ]
    ):
        ax = fig.add_subplot(g[k // 2, k % 2])
        pts = [[float(r[key]) for r in data if r["variant"] == v] for v in names]
        check(all(len(x) == n for x in pts), "图表缺轮")
        bars(
            ax,
            list(map(label, names)),
            list(map(median, pts)),
            colors,
            title,
            points=pts,
            xlabels=k % 2 == 0,
            bound=5 if not k else None,
        )
    save(fig, out, "overview" if n == 4 else "screen")


def plot_distribution(out, rows):
    names = order(rows)
    data = subset(rows, "confirm")
    queries = {r["trial"]: r for r in data}
    allcounts = defaultdict(lambda: defaultdict(list))
    with (out / "cdf.csv").open() as f:
        for z in csv.DictReader(f):
            if z["trial"] in queries and z["boundary"] == "comm":
                r = queries[z["trial"]]
                allcounts[r["variant"]][int(z["threshold_ns"])].append(
                    int(z["below_n"]) / int(r["n"])
                )
    fig = chart(
        "5 µs 以内  /  有多少条行情真正做到了？",
        "从实际发送到 Feed 收帧  ·  左图线越靠左越快，右图同一延迟下越低越好  ·  四轮等量样本合并",
        "左侧标出严格小于 5 µs 的比例。右侧横纵轴均为对数刻度，线条在没有更慢样本时结束。",
        height=7.4,
    )
    g = fig.add_gridspec(1, 2, left=0.078, right=0.966, bottom=0.25, top=0.80, wspace=0.24)
    left = fig.add_subplot(g[0, 0])
    right = fig.add_subplot(g[0, 1])
    grid(left, "累计分布 CDF  ·  比横轴时间快的行情占比", "both")
    grid(right, "尾部分布  ·  耗时达到或超过横轴时间的行情占比", "both")
    for v, c in zip(names, COLORS):
        pts = [
            (k / 1000, 100 * sum(vs) / len(vs))
            for k, vs in sorted(allcounts[v].items())
            if len(vs) == 4 and k > 0
        ]
        x, y = np.array(pts).T
        pct = next(z for k, z in pts if k == 5)
        left.plot(x, y, lw=2.2, color=c, label=f"{v}    {pct:.3f}%")
        right.plot(x[y < 100], 100 - y[y < 100], lw=1.9, color=c)
    left.axvline(5, ls="--", lw=1.25, c=MAGENTA)
    left.set(xlim=(2, 13), ylim=(-2, 102), xlabel="通信延迟  (µs)")
    for a in [left, right]:
        a.yaxis.set_major_formatter(ticker.StrMethodFormatter("{x:g}%"))
    right.set(
        xscale="log", yscale="log", xlim=(4, 10000), ylim=(0.000005, 140), xlabel="通信延迟  (µs)"
    )
    right.yaxis.set_major_formatter(
        ticker.FuncFormatter(lambda x, _: f"{x:.6f}".rstrip("0").rstrip(".") + "%")
    )
    fig.legend(ncol=4, loc="lower center", bbox_to_anchor=(0.5, 0.087), frameon=False, fontsize=11)
    save(fig, out, "distribution")


def fast(out, summary):
    names = order(summary)
    d = {r["variant"]: r for r in subset(summary, "confirm")}
    fig = chart(
        "最快的行情  /  偶然的最低值和可重复的快端表现",
        "每秒 10 万条，实际发送到 Feed 收帧  ·  图中为四轮各自分位数的中位数  ·  单位 µs",
        "Minimum 是每轮最低值再取中位数。P1、P5 对应每轮最快 1%、5% 的延迟上界，均不代表平均值。",
        height=6.6,
    )
    ax = fig.add_axes([0.185, 0.18, 0.786, 0.59])
    fields = [("min_us", "Minimum"), ("p1_us", "P1"), ("p5_us", "P5"), ("p50_us", "P50")]
    for i, (f, title) in enumerate(fields):
        x = np.arange(4) - 0.33 + 0.22 * i
        vals = [float(d[v][f]) for v in names]
        ax.barh(x, vals, 0.17, label=title, color=[ORANGE, GREEN, BLUE, GRAY][i])
        for pos, y in zip(x, vals):
            ax.text(
                y + 0.07,
                pos,
                f"{y:.3f}",
                va="center",
                fontsize=10.2,
                weight="bold" if not i else "normal",
            )
    ax.set_yticks(range(4), list(map(label, names)))
    ax.invert_yaxis()
    ax.set_xlim(0, max(float(r["p50_us"]) for r in d.values()) * 1.14)
    ax.grid(axis="x", color=GRID)
    ax.tick_params(length=0, pad=7)
    ax.margins(y=0.03)
    fig.legend(loc="lower center", bbox_to_anchor=(0.5, 0.066), ncol=4, frameon=False)
    save(fig, out, "fastest")


def resources(out, summary):
    names = order(summary)
    d = {r["variant"]: r for r in subset(summary, "confirm")}
    fig = chart(
        "CPU 成本  /  省下了哪些操作，又增加了哪些操作？",
        "上排是发送器与 Qbook 两进程在正式窗口的 CPU 占用，100% 代表一个逻辑 CPU 的时间  ·  四轮中位数",
        "下排计数包含初始建簿、预热与保护窗口，按全部核验帧平摊。激活命令不等于操作系统唤醒次数。",
        height=8.0,
    )
    g = fig.add_gridspec(
        2, 2, left=0.17, right=0.98, bottom=0.11, top=0.81, hspace=0.38, wspace=0.20
    )
    for cell, k, title, digits in [
        (0, "total_cpu", "两进程合计  (%)", 1),
        (2, "checks_per_frame", "每条行情对应的控制信箱检查次数", 2),
        (3, "read_calls_per_frame", "每条行情对应的 TCP 读调用次数  ·  含空读", 2),
    ]:
        a = fig.add_subplot(g[cell // 2, cell % 2])
        bars(
            a,
            list(map(label, names)),
            [float(d[v][k]) for v in names],
            COLORS,
            title,
            digits=digits,
            xlabels=cell != 3,
        )
    ax = fig.add_subplot(g[0, 1])
    ax.axis("off")
    ax.set_title("各线程 CPU 占用  (%)", loc="left", pad=12, fontsize=12.5)
    for i, name in enumerate(names):
        ax.text(
            0.015,
            0.775 - i * 0.217,
            name,
            color=COLORS[i],
            ha="left",
            va="center",
            fontsize=9.6,
            weight="bold",
        )
    for j, (title, k) in enumerate(
        [
            ("发送", "pub"),
            ("发送 I/O", "pub_io"),
            ("接收 I/O", "sub_io"),
            ("Feed", "feed"),
            ("Book", "book"),
            ("Writer", "writer"),
        ]
    ):
        x = 0.20 + (j + 0.5) * 0.80 / 6
        ax.text(x, 0.93, title, ha="center", color=MUTED, fontsize=10)
        for i, name in enumerate(names):
            v = float(d[name][k + "_cpu"])
            y = 0.775 - i * 0.217
            ax.add_patch(
                plt.Rectangle(
                    (x - 0.064, y - 0.086),
                    0.128,
                    0.177,
                    color=COLORS[i],
                    alpha=0.05 + 0.13 * v / 100,
                    linewidth=0,
                )
            )
            ax.text(x, y, f"{v:.1f}", ha="center", va="center", weight="bold", color=COLORS[i])
    save(fig, out, "resources")


def parts(out, rows):
    names = order(rows)
    mapping = {
        r["trial"]: r["variant"] for r in subset(rows, "parts") if int(r["rep"]) in (4, 5, 6)
    }

    def load(file):
        d = defaultdict(list)
        for z in read(out, file):
            if z["trial"] in mapping:
                d[mapping[z["trial"]], z["stage"]].append(float(z["mean_us"]))
        check(all(len(a) == 3 for a in d.values()), "分段诊断轮数")
        return {k: sum(a) / len(a) for k, a in d.items()}

    old, extra = load("segments"), load("detail")
    fig = chart(
        "逐段计时  /  一条行情的时间花在哪里？",
        "独立诊断轮  ·  每组 3 轮，每轮 40 万帧，分段取算术平均  ·  只比较插桩版本，绝对值不能代替正式成绩",
        "发送和接收可并行。这里只拆互不重叠的阶段，未把 send() 和 recv() 的执行时间直接相加。",
        height=7.5,
    )
    ax = fig.add_axes([0.177, 0.49, 0.758, 0.294])
    left = np.zeros(4)
    y = np.arange(4)
    stacks = [
        (
            "发送端到开始写",
            ["pre_init", "init_size", "payload_copy", "dispatch", "pub_handoff", "encode"],
            "#466987",
        ),
        ("写入开始到读完", ["write_read"], "#2871b3"),
        ("解帧和批内等待", ["decode", "rx_batch"], "#ddb33a"),
        ("接收端交接", ["feed_handoff"], "#007e71"),
    ]
    for title, keys, color in stacks:
        v = np.array([sum(old[n, k] for k in keys) for n in names])
        ax.barh(y, v, left=left, color=color, height=0.65, label=title)
        for j, z in enumerate(v):
            if z > 0.42:
                ax.text(
                    left[j] + z / 2,
                    j,
                    f"{z:.3f}",
                    color="white",
                    ha="center",
                    va="center",
                    fontsize=9 if z < 0.58 else 10,
                    weight="bold",
                )
        left += v
    ax.set_yticks(y, list(map(label, names)))
    ax.set_ylim(3.55, -0.55)
    ax.tick_params(length=0, pad=6)
    ax.set_xlim(0, max(left) * 1.11)
    ax.grid(axis="x", color=GRID)
    for j, val in enumerate(left):
        check(abs(val - old[names[j], "total"]) < 1e-7, "分段闭合")
        ax.text(val + 0.07, j, f"{val:.3f} µs", va="center", weight="bold")
    ax.legend(loc="upper center", bbox_to_anchor=(0.45, 1.31), ncol=4, frameon=False)
    ax = fig.add_axes([0.072, 0.072, 0.88, 0.334])
    ax.axis("off")
    vals = [
        [n]
        + [
            f"{d[n,k]:.3f}"
            for d, k in [
                (extra, "write_span"),
                (extra, "read_span"),
                (old, "write_read"),
                (extra, "flush_fetch"),
                (extra, "fetch_feed"),
            ]
        ]
        for n in names
    ]
    matrix(
        ax,
        [
            "版本",
            "写调用 (µs)",
            "读调用 (µs)",
            "写入至读完 (µs)",
            "开始发布至取出 (µs)",
            "取出至返回 (µs)",
        ],
        vals,
        COLORS,
    )
    save(fig, out, "segments")


def matrix(ax, heads, vals, colors):
    t = ax.table(cellText=vals, colLabels=heads, cellLoc="center", bbox=[0, 0.04, 1, 0.92])
    t.auto_set_font_size(False)
    t.set_fontsize(10.8)
    for (i, j), cell in t.get_celld().items():
        cell.set_edgecolor(BG)
        cell.set_facecolor(DARK if not i else "#e8eff5" if i % 2 else "#eff4f8")
        cell.get_text().set_color("white" if not i else colors[i - 1] if not j else DARK)
        if not i or not j:
            cell.get_text().set_weight("bold")


def comparison(out, rows):
    m = {(r["phase"], r["variant"]): r for r in read(out, "milestones")}
    fig = chart(
        "Qbook 接收端  /  速度能不能重复出来？",
        "同机 TCP、每秒 10 万条  ·  延迟单位 µs  ·  通信从实际发送到 Feed 收帧，到 Book 则一直算到订单簿更新完成",
        "平均值、分位数和 CPU 为各轮中位数。小于 5 µs 的比例按全部消息计算。最右列为每百万条中到 Book 超过 1 ms 的条数。",
        width=15,
        height=9,
    )
    names = order(rows)
    palette = dict(zip(names, COLORS))
    for phase, title, y, h in [
        ("confirm", "正式比较    4 × 30 秒，每个版本共 1,200 万条", 0.59, 0.225),
        ("repeat", "反序复测    2 × 30 秒，每个版本共 600 万条", 0.336, 0.181),
        ("sustain", "持续验证    1 × 60 秒，每个版本共 600 万条", 0.081, 0.181),
    ]:
        group = [v for v in names if (phase, v) in m]
        fig.text(0.045, y + h + 0.009, title, fontsize=12.8, weight="bold")
        ax = fig.add_axes([0.044, y, 0.909, h])
        ax.axis("off")

        def values(r):
            return (
                [r["variant"]]
                + [
                    f"{float(r[k]):.3f}"
                    for k in (
                        "mean_us",
                        "p999_us",
                        "send_book_mean_us",
                        "send_book99_us",
                        "send_book999_us",
                    )
                ]
                + [
                    f'{float(r["under5_pct"]):.3f}%',
                    f'{float(r["total_cpu"]):.1f}%',
                    f'{float(r["book_over1ms_ppm"]):,.1f}',
                ]
            )

        matrix(
            ax,
            [
                "版本",
                "通信均值",
                "通信 P99.9",
                "到 Book 均值",
                "到 Book P99",
                "到 Book P99.9",
                "通信 < 5 µs",
                "两进程 CPU",
                "超 1 ms / 百万",
            ],
            [values(m[phase, v]) for v in group],
            [palette[v] for v in group],
        )
    save(fig, out, "comparison")


def burst_plot(out, rows, summary):
    figs = [r["variant"] for r in subset(summary, "burst", 100)]
    names = (
        ["D128"]
        + [v for v in order(rows)[1:] if v in figs]
        + [v for v in ("F1", "F4") if v in figs]
    )
    palette = dict(zip(order(rows), COLORS)) | {"F1": MAGENTA, "F4": "#856a36"}
    colors = [palette[v] for v in names]
    curves = defaultdict(list)
    links = {
        r["trial"]: (int(r["burst"]), r["variant"])
        for r in rows
        if r["phase"] == "burst" and r["status"] == "OK"
    }
    for z in read(out, "positions"):
        if z["trial"] in links:
            b, name = links[z["trial"]]
            curves[b, name, int(z["position"])].append(float(z["p95_us"]))
    fig = chart(
        "突发行情  /  同时到达时，后面的行情要等多久？",
        "每秒 10 万条  ·  一批内的计划时间相同  ·  曲线表示同一位置从计划发送到 Book 更新的 P95，取三轮中位数",
        "V12C 的 F1、F4 表示收到一批数据后最多再读 1 或 4 次。表格把一整轮的 P99.9 与批内最后一条的 P95 分开展示。",
        height=8.8,
    )
    g = fig.add_gridspec(1, 2, left=0.08, right=0.965, bottom=0.49, top=0.805, wspace=0.23)
    for j, b in enumerate([100, 1000]):
        ax = fig.add_subplot(g[0, j])
        grid(ax, f"每批 {b:,} 条  ·  每 {b/100:g} ms 一批", "both")
        for name, c in zip(names, colors):
            x = np.arange(1, b + 1)
            check(all(len(curves[b, name, k]) == 3 for k in x), "缺失突发轮次或批内位置")
            y = [median(curves[b, name, k]) for k in x]
            ax.plot(x, y, label=name if not j else None, lw=1.8, color=c)
        ax.set(xlabel="批内位置（从第 1 条开始）", ylabel="计划 → Book  (µs)", xlim=(1, b))
        ax.set_xticks([1] + [int(i * b / 5) for i in range(1, 6)])
    fig.legend(frameon=False, loc="lower center", bbox_to_anchor=(0.5, 0.826), ncol=len(names))
    ax = fig.add_axes([0.055, 0.07, 0.89, 0.295])
    ax.axis("off")
    d = {(int(r["burst"]), r["variant"]): r for r in summary if r["phase"] == "burst"}
    vals = [
        [v]
        + [
            f"{float(d[b,v][k]):.2f}"
            for b in [100, 1000]
            for k in (f"pos{b}_p95", "plan_book999_us")
        ]
        for v in names
    ]
    matrix(
        ax,
        ["版本", "100 条 · 末条 P95", "100 条 · P99.9", "1,000 条 · 末条 P95", "1,000 条 · P99.9"],
        vals,
        colors,
    )
    save(fig, out, "burst")


def burst_tail_plot(out, rows):
    names = order(rows) + ["F1", "F4"]
    m = {(v["variant"], int(v["burst"])): v for v in read(out, "burst-tail")}
    fig = chart(
        "最慢的千分之一  /  突发行情在哪一步等得最久？",
        "每轮保留从计划发送到 Book 最慢的 400 条  ·  三轮共 1,200 条，分段取均值  ·  数字单位为 µs",
        "每根柱子只拆同一批行情。右边数字是它们的平均总耗时。发送前的等待含批内轮到它发送的时间，也可能包含系统调度和上游背压。",
        height=9.6,
    )
    g = fig.add_gridspec(2, 1, left=0.117, right=0.963, bottom=0.101, top=0.792, hspace=0.47)
    for i, b in enumerate((100, 1000)):
        ax = fig.add_subplot(g[i, 0])
        grid(ax, f"每批 {b:,} 条　·　横轴为各段平均耗时之和 (µs)")
        records = [m[v, b] for v in names]
        check(all(int(z["runs"]) == 3 and int(z["n"]) == 1200 for z in records), "突发尾部样本")
        top = max(float(z["total_us"]) for z in records)
        y = np.arange(len(records))
        left = np.zeros(len(records))
        for k, color, title in [
            ("before_send_us", "#536d8a", "计划到实际发送"),
            ("transport_us", BLUE, "实际发送到 Feed"),
            ("after_feed_us", GREEN, "Feed 到订单簿更新"),
        ]:
            x = np.array([float(z[k]) for z in records])
            ax.barh(
                y,
                x,
                left=left,
                height=0.72,
                label=title if not i else None,
                color=color,
                edgecolor=BG,
            )
            for j, value in enumerate(x):
                if value / top > 0.026:
                    ax.text(
                        left[j] + value / 2,
                        j,
                        f"{value:.1f}",
                        ha="center",
                        va="center",
                        color="white",
                        fontsize=8.5 if value / top < 0.042 else 10,
                        weight="bold",
                    )
            left += x
        for j, value in enumerate(left):
            ax.text(
                value + top * 0.009, j, f"{value:.1f}", va="center", weight="bold", fontsize=10.5
            )
        ax.set_yticks(y, names)
        ax.set_ylim(len(y) - 0.45, -0.55)
        ax.set_xlim(0, top * 1.10)
    fig.legend(loc="lower center", bbox_to_anchor=(0.5, 0.84), ncol=3, frameon=False)
    save(fig, out, "burst-tail")


def time_plot(out, rows):
    data = subset(rows, "sustain")
    names = [r["variant"] for r in data]
    by = defaultdict(list)
    for p in read(out, "windows"):
        by[p["trial"]].append(p)
    fig = chart(
        "60 秒持续验证  /  观察平均值掩盖的延迟尖峰",
        "每点包含连续 100 ms 内计划发送的 1 万条行情  ·  上下两张图按各轮开始时间对齐，各版本独立串行运行",
        "数字标注各版本最高的窗口均值（上）和最高的窗口 P99.9（下）。纵轴使用对数刻度，紫色虚线是通信均值 5 µs 的参考线。",
        height=8.4,
    )
    g = fig.add_gridspec(2, 1, left=0.087, right=0.95, bottom=0.127, top=0.788, hspace=0.47)
    for i, (key, title) in enumerate(
        [
            ("mean_us", "实际发送 → Feed　每窗平均延迟"),
            ("send_book999_us", "实际发送 → Book　每窗 P99.9"),
        ]
    ):
        a = fig.add_subplot(g[i, 0])
        grid(a, title, "both")
        peaks = []
        for r in data:
            windows = by[r["trial"]]
            check(len(windows) == 600, "60 秒时间窗不完整")
            x = (np.arange(len(windows)) + 0.5) * 0.1
            y = np.array([float(p[key]) for p in windows])
            name = r["variant"]
            c = COLORS[order(rows).index(name)]
            a.plot(x, y, c=c, lw=1, alpha=0.88, label=label(name) if not i else None)
            peak = y.argmax()
            peaks.append((y[peak], x[peak], c, name))
        a.set_yscale("log")
        a.yaxis.set_major_formatter(ticker.StrMethodFormatter("{x:g}"))
        if not i:
            a.axhline(5, ls="--", lw=1.15, c=MAGENTA)
        a.set(xlim=(0, 60), ylabel="延迟  (µs)")
        a.set_xticks(range(0, 61, 5))
        if i:
            a.set_xlabel("本轮正式计时  (s)")
        for j, (peak, xp, c, name) in enumerate(peaks):
            a.scatter([xp], [peak], s=28, color=c, zorder=4)
            a.text(
                1 - 0.206 * j,
                1.07,
                f"{name}   {peak:.2f} µs",
                ha="right",
                color=c,
                transform=a.transAxes,
                fontsize=10.4,
            )
        a.margins(y=0.12)
    fig.legend(loc="lower center", bbox_to_anchor=(0.5, 0.845), ncol=len(names), frameon=False)
    save(fig, out, "sustain")


def stability(out, rows):
    data = subset(rows, "confirm")
    names = order(rows)
    fig = chart(
        "尾部波动  /  看清每一轮的极端延迟",
        "从实际发送到订单簿更新完成  ·  每格为一轮 30 秒，300 万条行情  ·  深色表示延迟更大或超时更多",
        "同一版本按行看四轮变化，同一轮按列比较版本。每张图各自按数值着色，超过 1 ms 的条数按线性比例着色。",
        height=8.5,
    )
    g = fig.add_gridspec(
        2, 2, top=0.81, bottom=0.10, left=0.16, right=0.965, wspace=0.14, hspace=0.39
    )
    for idx, (key, title) in enumerate(
        [
            ("send_book999_us", "P99.9  (µs)"),
            ("send_book_p9999_us", "P99.99  (µs)"),
            ("send_book_max_us", "最慢一条  (µs)"),
            ("over1ms_n", "超过 1 ms 的条数"),
        ]
    ):
        a = fig.add_subplot(g[idx // 2, idx % 2])
        a.set_title(title, loc="left", pad=10, fontsize=12.5)
        z = np.array(
            [
                [
                    float(r[key])
                    for r in sorted(
                        [r for r in data if r["variant"] == name], key=lambda r: int(r["rep"])
                    )
                ]
                for name in names
            ]
        )
        color = np.log1p(z) if idx != 3 else z
        norm = (color - color.min()) / max(0.01, float(color.max() - color.min()))
        a.imshow(0.13 + 0.8 * norm, cmap="Blues", vmin=0, vmax=1, aspect="auto")
        for (i, j), value in np.ndenumerate(z):
            a.text(
                j,
                i,
                f"{value:,.0f}" if idx == 3 else f"{value:,.2f}",
                ha="center",
                va="center",
                weight="bold",
                color="white" if norm[i, j] > 0.56 else DARK,
            )
        a.set_xticks(range(4), [f"第 {j+1} 轮" for j in range(4)])
        a.set_yticks(range(4), list(map(label, names)) if idx % 2 == 0 else [""] * 4)
        a.tick_params(length=0, pad=7)
    save(fig, out, "tail")


def diagnostics(out, rows):
    names = order(rows)
    fmt = lambda r, key: f"{float(r[key]):.3f}"
    ori = {r["trial"]: r["variant"] for r in subset(rows, "parts")}
    stages = defaultdict(list)
    for s in read(out, "detail") + read(out, "segments"):
        if s["trial"] in ori:
            stages[ori[s["trial"]], s["stage"]].append(float(s["mean_us"]))
    fig = chart(
        "可读事件对照  /  持续试读时，登记 EPOLLIN 还有多少成本？",
        "专用诊断版本  ·  两组都在检查过控制事件后直接读最多 4 次  ·  同机 TCP  ·  共三对独立运行",
        "本图的写、读执行区间允许重叠。曲线包含诊断成本，差值也会受调度和就绪队列维护影响，不能当作正式成绩。",
        height=6.4,
    )
    g = fig.add_gridspec(1, 3, left=0.068, right=0.946, bottom=0.18, top=0.74, wspace=0.28)
    for j, (k, title) in enumerate(
        [
            ("write_span", "写调用平均耗时"),
            ("write_read", "从写入到接收端读完"),
            ("total", "从实际发送到 Feed 收帧"),
        ]
    ):
        a = fig.add_subplot(g[0, j])
        grid(a, title, "y")
        for name, c in zip(["IOn", "IOff"], [GRAY, BLUE]):
            x = np.array(stages[name, k])
            check(len(x) == 3, "诊断轮数")
            a.scatter(np.arange(1, 4), x, c=c, s=30, zorder=5, label=label(name) if not j else None)
            a.plot(np.arange(1, 4), x, c=c, lw=1.6)
            for px, py in enumerate(x, 1):
                a.annotate(
                    f"{py:.3f}",
                    (px, py),
                    xytext=(
                        0,
                        10 if py >= stages["IOff" if name == "IOn" else "IOn", k][px - 1] else -16,
                    ),
                    textcoords="offset points",
                    color=c,
                    ha="center",
                    fontsize=10.8,
                    weight="bold",
                )
        a.set_xticks([1, 2, 3], ["第 1 对", "第 2 对", "第 3 对"])
        a.set(xlim=(0.68, 3.32))
        a.margins(y=0.25)
        if not j:
            a.set_ylabel("平均延迟  (µs)")
    fig.legend(loc="lower center", bbox_to_anchor=(0.5, 0.795), ncol=2, frameon=False)
    save(fig, out, "interest")


def buffers(out, rows):
    data = read(out, "operations")
    names = order(rows)
    fig = chart(
        "接收缓冲区  /  提早试读会不会增加内存分配？",
        "上表为四轮 30 秒正式对照中位数。下图单独做四对 4 秒短测，只改变解码器可保留的备用块数量。",
        "分配比例为调用 malloc 的取块次数占总取块次数的比例。库内计数覆盖整个生命周期，主动切换与延迟只计测量窗口。",
        height=8.5,
    )
    ax = fig.add_axes([0.052, 0.557, 0.90, 0.293])
    ax.axis("off")

    def op(name, key):
        x = [
            float(z[key])
            for z in data
            if z["phase"] == "confirm" and z["variant"] == name and z[key]
        ]
        return f"{median(x):.3f}" if x else "—"

    keys = [
        "read_calls_per_frame",
        "empty_per_frame",
        "hit_pct",
        "bytes_covered_pct",
        "alloc_pct",
        "feed_voluntary_s",
    ]
    matrix(
        ax,
        [
            "版本",
            "TCP 读 / 行情",
            "空试读 / 行情",
            "试读命中率 (%)",
            "覆盖字节 (%)",
            "新分配比例 (%)",
            "Feed 主动切换 / 秒",
        ],
        [[v] + [op(v, k) for k in keys] for v in names],
        COLORS,
    )
    g = fig.add_gridspec(1, 3, left=0.071, right=0.943, bottom=0.14, top=0.406, wspace=0.31)
    for j, (k, title) in enumerate(
        [
            ("alloc_pct", "新分配比例 (%)"),
            ("mean_us", "通信均值 (µs)"),
            ("book_p999_us", "发送到 Book 的 P99.9 (µs)"),
        ]
    ):
        a = fig.add_subplot(g[0, j])
        grid(a, title, "y")
        for v, c, dx in [("C128+T1", ORANGE, -0.16), ("Pool2", MAGENTA, 0.16)]:
            trials = sorted(
                [z for z in data if z["phase"] == "pool" and z["variant"] == v],
                key=lambda z: int(z["rep"]),
            )
            check([int(z["rep"]) for z in trials] == [1, 2, 3, 4], "缓冲区诊断轮数")
            vals = [float(z[k]) for z in trials]
            a.bar(
                np.arange(1, 5) + dx, vals, width=0.31, color=c, label=label(v) if not j else None
            )
            a.text(
                0.01,
                0.96 if dx < 0 else 0.85,
                f"{v}   {median(vals):.3f}",
                color=c,
                transform=a.transAxes,
                fontsize=10.5,
                ha="left",
                va="top",
                weight="bold",
            )
        a.set_ylim(0, a.get_ylim()[1] * 1.33)
        a.set_xticks([1, 2, 3, 4], [f"第 {i} 对" for i in range(1, 5)])
    fig.legend(loc="lower center", bbox_to_anchor=(0.5, 0.483), ncol=2, frameon=False)
    fig.text(
        0.5,
        0.068,
        "每个柱子是一轮，图内左上角标出四轮中位数",
        ha="center",
        fontsize=10.4,
        color=MUTED,
    )
    save(fig, out, "buffers")


def anomaly(out, rows):
    data = {r["trial"]: r for r in rows}
    cases = defaultdict(list)
    for z in read(out, "incident"):
        cases[z["example"]].append(z)
    fig = chart(
        "同样是毫秒级尖峰  /  时间花在同一段吗？",
        "横轴以标注行情的计划发送时刻为零点，每个点对应一条行情  ·  同一列的两张图共享横轴，纵轴分别标定",
        "从四组确认中按时间选取通信或收帧后耗时超过总耗时 90% 的首个异常轮，展示该类最慢片段。采样不能直接判定原因。",
        height=8.5,
    )
    g = fig.add_gridspec(
        2, len(cases), left=0.08, right=0.96, bottom=0.128, top=0.745, hspace=0.5, wspace=0.22
    )
    for j, pts in enumerate(cases.values()):
        r = data[pts[0]["trial"]]
        (worst,) = [p for p in pts if int(p["reference"])]
        xs = np.array([float(p["offset_ms"]) for p in pts])
        for i, (k, c, title) in enumerate(
            [("comm_us", BLUE, "实际发送 → Feed"), ("after_us", GREEN, "Feed → Book")]
        ):
            a = fig.add_subplot(g[i, j])
            if not i:
                a.text(
                    0,
                    1.42,
                    f"{label(r['variant'])}  ·  第 {r['rep']} 轮  ·  序号 {int(worst['seq']):,}",
                    fontsize=12,
                    weight="bold",
                    transform=a.transAxes,
                )
            y = np.array([float(p[k]) for p in pts])
            grid(a, title, "both")
            a.plot(xs, y, c=c, lw=1.25)
            a.fill_between(xs, 0, y, color=c, alpha=0.11)
            a.set(xlim=(min(xs), max(xs)), ylim=(0, max(y) * 1.14), ylabel="延迟  (µs)")
            a.axvline(0, color=MAGENTA, ls="--", lw=1.1)
            a.text(
                0.99,
                1.08,
                f"零点这条   {float(worst[k]):,.3f} µs",
                transform=a.transAxes,
                color=c,
                ha="right",
                fontsize=11,
                weight="bold",
            )
            if a.get_ylim()[1] > 1000:
                a.axhline(1000, ls=":", lw=1.1, c=ORANGE)
            if i:
                a.set_xlabel("相对计划发送时间  (ms)")
    save(fig, out, "incident")


def rows_table(heads, values):
    h = "".join("<th>" + escape(str(z)) + "</th>" for z in heads)
    b = "".join(
        "<tr>" + "".join("<td>" + escape(str(z)) + "</td>" for z in row) + "</tr>" for row in values
    )
    return f'<div class="table"><table><thead><tr>{h}</tr></thead><tbody>{b}</tbody></table></div>'


def dashboard(out, rows, summary, images):
    names = order(rows)
    data = subset(summary, "confirm")
    m = {r["variant"]: r for r in data}
    best = min(names, key=lambda n: float(m[n]["send_book_mean_us"]))
    a, b = m["D128"], m[best]

    def change(k):
        return 100 * (float(b[k]) / float(a[k]) - 1)

    def table(data):
        return rows_table(
            [
                "版本",
                "轮次",
                "通信均值",
                "通信 P99",
                "通信 P99.9",
                "通信 P99.99",
                "发送到 Book 均值",
                "发送到 Book P99.9",
                "计划到 Book P99.9",
                "CPU 合计",
                "到 Book >1 ms",
            ],
            [
                [label(r["variant"]), r["runs"]]
                + [
                    f"{float(r[k]):.3f}"
                    for k in (
                        "mean_us",
                        "p99_us",
                        "p999_us",
                        "p9999_us",
                        "send_book_mean_us",
                        "send_book999_us",
                        "plan_book999_us",
                    )
                ]
                + [f'{float(r["total_cpu"]):.1f}%', r["ms_count"]]
                for r in data
            ],
        )

    count = sum(int(r["n"]) for r in rows)
    ver = sum(int(r["verified"]) for r in rows)
    noise = read(out, "noise")
    noisy = next(float(r["short_pct"]) for r in noise if r["metric"] == "send_book999_us")
    cards = [
        ("通信均值", f'{float(b["mean_us"]):.3f} µs', f'较基线 {change("mean_us"):+.1f}%'),
        (
            "发送到 Book 均值",
            f'{float(b["send_book_mean_us"]):.3f} µs',
            f'较基线 {change("send_book_mean_us"):+.1f}%',
        ),
        (
            "到 Book P99.9",
            f'{float(b["send_book999_us"]):.3f} µs',
            f'较基线 {change("send_book999_us"):+.1f}%',
        ),
        ("两进程 CPU", f'{float(b["total_cpu"]):.1f}%', f'基线 {float(a["total_cpu"]):.1f}%'),
    ]
    head = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Qbook 接收端实验 · V11 / V12</title>
<style>body{font:16px/1.76 system-ui,"Microsoft YaHei",sans-serif;color:#173047;background:#f4f7fa;margin:0}
main{max-width:1190px;margin:auto;padding:28px 4vw 48px}
header{background:#143147;color:white;padding:28px 4%;border-radius:12px}
h1{font-size:clamp(24px,3.3vw,36px);line-height:1.35;margin:14px 0}h2{font-size:22px;margin:6px 0 12px}
header p{color:#d9e6f2;margin:8px 0 0}header small{color:#94dfce;letter-spacing:1.3px}
a{color:#075b8d;text-decoration:none;border-bottom:1px solid #adcbda}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:10px;margin:14px 0}
article,section{background:white;padding:17px;border:1px solid #dbe5ee;border-radius:10px}article b{display:block;font-size:26px;color:#006b63}
section{margin:16px 0;padding:20px 2.8%;scroll-margin:50px}
img{width:100%;display:block;margin:16px auto 0}small{color:#546a7d}
nav{display:flex;gap:12px;flex-wrap:wrap;padding:6px;font-size:15px}p{max-width:78em}
.table{overflow:auto}table{border-collapse:collapse;font-size:14px;width:100%;font-variant-numeric:tabular-nums}td,th{border-bottom:1px solid #e2e9ef;white-space:nowrap;text-align:right;padding:9px}
th{background:#e8f0f6;color:#234860}td:first-child,th:first-child{text-align:left}tbody tr:hover{background:#f2f6f9}
details{margin:16px 0}summary{cursor:pointer;font-weight:600;color:#105679}.links{display:flex;flex-wrap:wrap;gap:13px;font-size:14px}
@media(max-width:650px){.cards{grid-template-columns:repeat(2,1fr)}article{padding:10px}article b{font-size:19px}section{padding:12px}}</style><main>"""
    intro = f"""<header><small>QBOOK　/　ZeroMQ　/　V7D128 → V11 &amp; V12</small>
    <h1>接收端少等一次，行情能快多少？</h1>
    <p>同机 TCP 回环 · 两个进程 · Release · 100 个品种 · MBO 种子 42 · 10 万条/秒。共完成 {len(rows)} 轮，核验 {ver:,} 帧，正式计时 {count:,} 帧。含试跑、基线、诊断和对照，下面各阶段分别统计。</p></header>
    <p>四组 30 秒对照里，按发送到 Book 的平均延迟比较，<b>{label(best)}</b> 用时最短。下面四个数字来自这个版本，各取四轮的中位数。所有比较都从上一次的 V7D128 实验版出发，原生产路径未改。测试在同一台机器完成，跨服务器的延迟需要实测。</p>"""
    intro += (
        '<div class="cards">'
        + "".join(f"<article><small>{k}</small><b>{v}</b>{z}</article>" for k, v, z in cards)
        + "</div>"
    )
    intro += '<nav><a href="comparison-zh.csv">中文 CSV</a><a href="#summary">对照表</a><a href="#segments">分段</a><a href="#tail">尾延迟</a><a href="#sustain">长测</a><a href="#buffers">内存分配</a><a href="#burst">突发</a><a href="#data">下载表格</a></nav>'
    intro += f"""<section id="summary"><h2>先看相同负载下的四组结果</h2>
    <p>所有版本都保留 V7D128 的发送端优化。V11B 让 Feed 在空队列上继续观察有没有新行情，V11C 还减少控制信箱检查。C128 最多连续跳过 127 次符合条件的空转检查。V12B 在 epoll 没发现事件时尝试直接读取，T1 和 T4 分别最多读 1 和 4 次。两项一起启用的版本写成组合。</p>
    {table([m[n] for n in names])}
    <p><small>延迟单位为微秒。均值和分位数先在单轮内计算再取中位数，超过 1 毫秒的条数按轮累加。起点在实际调用发送封装之前，Feed 指完整帧已交给应用，Book 指订单簿更新完成。计划起点多算了发送器晚发的时间。Writer 独立执行，五类 Parquet 都在结束后校验。</small></p>
    <p>相同版本重复短测，发送到 Book 的 P99.9 相对差取绝对值后中位数是 {noisy:.1f}%。请结合每一轮的散点、超过 1 ms 的条数和持续验证一起判断。这里的变化率比较两组中位数，配对变化率另见 <a href="changes.csv">changes.csv</a>。</p></section>"""
    paired = {(r["variant"], r["metric"]): r for r in read(out, "decisions")}
    goals = []
    for v in names:
        r = m[v]

        def relative(metric):
            if v == "D128":
                return "基线"
            info = paired[v, metric]
            return f'{float(info["median_paired_change"]):+.1f}%（{info["lower"]}/{info["pairs"]}）'

        goals.append(
            [
                v,
                f'{r["mean_below5_runs"]}/{r["runs"]}',
                f'{float(r["overall_below5_pct"]):.3f}%',
                relative("mean_us"),
                relative("send_book_mean_us"),
                relative("send_book999_us"),
                f'{float(r["worst_send_book_us"])/1000:.3f}',
            ]
        )
    intro += "<section><h2>均值达到 5 微秒，和每条都足够快有多大差别？</h2>"
    intro += "<p>第一列次数按每轮通信均值判断，第二列比例按 1,200 万条行情逐条判断。后三项变化率在相同轮次与基线配对后取中位数，括号里是快于基线的轮数。最后一列是四轮里实际最慢的一条。</p>"
    intro += rows_table(
        [
            "版本",
            "均值 < 5 µs",
            "单条 < 5 µs",
            "通信均值变化",
            "到 Book 均值变化",
            "到 Book P99.9 变化",
            "最慢到 Book (ms)",
        ],
        goals,
    )
    decision = paired.get((best, "send_book999_us"), {})
    if decision.get("verdict") == "noisy":
        intro += "<p>基线自身的尾延迟波动超过预设的 5% 容差。即使候选版本的 P99.9 中位数更低，也无法据此确认尾部持续改善。</p>"
    pair = names[-1]
    trials = {
        (r["phase"], r["rep"], r["variant"]): r
        for r in rows
        if r["phase"] in ("confirm", "repeat", "sustain") and r["status"] == "OK"
    }
    pairs = [(r, trials[p, i, "D128"]) for (p, i, v), r in trials.items() if v == pair]
    avg = sum(
        float(candidate["send_book_mean_us"]) < float(base["send_book_mean_us"])
        for candidate, base in pairs
    )
    tails = sum(
        float(candidate["send_book999_us"]) < float(base["send_book999_us"])
        for candidate, base in pairs
    )
    under = sum(float(candidate["mean_us"]) < 5 for candidate, base in pairs)
    intro += (
        f"<p>连同后面的反序复测和持续验证，{pair} 与基线共有 {len(pairs)} 对均匀输入实验。"
        f"发送到订单簿更新平均更快的有 {avg} 对，P99.9 更低的有 {tails} 对，通信均值低于 5 微秒的有 {under} 轮。"
        "这里逐对比较胜负，未把不同运行时长的消息混在一起计算分位数。</p>"
    )
    intro += "</section>"
    if subset(summary, "repeat"):
        intro += (
            "<section><h2>追加反序复测</h2><p>针对尾部波动，单独重跑对照。此表独立保留，不替换最早四组数据。</p>"
            + table(subset(summary, "repeat"))
            + "</section>"
        )
    descriptions = {
        "comparison": (
            "同一方案换个时段还快吗？",
            "D128 是原有 V7D128。C128 只改接收交接，T1 只改 TCP 试读。对比同一行的均值与尾延迟，再看相同版本在另外两张表中是否保持优势。每组样本量不同，最后一列已换算成每百万条的超时数量。",
        ),
        "overview": (
            "四组正式对照",
            "柱子越短越快，圆点分得越开，轮次间的波动越大。上面是平均耗时，下面是最慢千分之一的分界。两个终点一起改善，才能说明通信收益传到了订单簿。",
        ),
        "tail": (
            "尾部稳定吗？",
            "看同一行的颜色变化，再看右下角 1 毫秒以上的条数。即便每 300 万条里有几百条特别慢，P99.9 依然可能很好看。",
        ),
        "distribution": (
            "快端、中间和尾部",
            "左图在 5 微秒竖线处读出达标比例，右图显示慢于给定阈值的比例。4 轮等量样本在这里合并，因此与单轮分位数的中位数会有差别。",
        ),
        "fastest": (
            "最低值有多常见？",
            "比较 Minimum、P1、P5 和 P50。最快的一条只代表出现过，P1 和 P5 能说明类似速度覆盖了多少条行情。",
        ),
        "sustain": (
            "一次连续 60 秒的表现",
            "对齐的是每轮开始后的相对时间。轮次串行运行，一个版本的第 10 秒与另一个版本的第 10 秒并非同一时刻。",
        ),
        "incident": (
            "放大一个异常片段",
            "同一条消息分别画出发送到接收、接收到更新。两个子图共用横轴，纵轴独立。对照这两段就能判断大头出现在哪里。",
        ),
        "resources": (
            "付出了多少 CPU？",
            "两个进程的总 CPU 包含发送器、两端 I/O、行情接收、订单簿、写入和其他线程。持续轮询时，CPU 占用接近不变也可能伴随更多系统调用。",
        ),
        "screen": (
            "短测如何选出候选？",
            "每组独立运行 3 轮。在各系列里，先看发送到 Book 的 P99.9 中位数是否超过基线 5%，同档再比较发送到 Book 均值。这里仅用来挑候选。",
        ),
        "segments": (
            "时间实际省在了哪里？",
            "在相同的诊断库里逐帧记录。对于一条行情，取包含最后一个字节的写入及读取。一次读到多帧时这些帧共用读时间，所以调用时间按帧加权。表中的写、读可发生重叠。",
        ),
        "interest": (
            "TCP 就绪通知值得省吗？",
            "两组都持续做有上限的非阻塞读取，接收端对稳定连接分别保留和屏蔽内核 EPOLLIN 关注。比较同一轮次的两点，只用于排查就绪通知成本。",
        ),
        "burst-tail": (
            "慢行情在发送之前等了多久？",
            "每轮都按计划到 Book 选出最慢的 400 条，再回头看这批行情的每段耗时。不同版本各自选取慢样本。图里是这些样本的平均用时，P99.9 表示进入这组样本附近的分界。详细数字见 burst-tail.csv。",
        ),
        "buffers": (
            "读得更积极，反而要反复申请内存？",
            "试读命中率按调用次数算，覆盖率按字节算。一次试读可能什么也读不到，也可能读出多条行情。下一次试读开始时，前一块内存可能仍被上一条消息引用。下方保留相同的主动读取方式，再允许解码器保留两个备用块。对比申请次数、平均值与尾部，判断减少分配是否也能降低延迟。",
        ),
        "burst": (
            "把同样的行情集中发送",
            "批内位置从 1 开始，末条越晚，对策略来说整批信息可用的时间也越晚。这里只改变计划到达节奏，沿用每秒 10 万条总量。",
        ),
    }
    body = ""
    for key in images:
        title, caption = descriptions[key]
        body += f'<section id="{key}"><h2>{title}</h2><p>{caption}</p><a href="{key}.png"><img src="{key}.png" alt="{title}"></a>'
        if key == "burst-tail":
            (z,) = [
                item
                for item in read(out, "burst-tail")
                if item["variant"] == pair and item["burst"] == "1000"
            ]
            body += (
                f'<p>每批 1,000 条时，{pair} 选出的 {int(z["n"]):,} 条慢行情，平均用了 {float(z["total_us"]):.1f} µs。'
                f'其中 {float(z["before_send_us"]):.1f} µs 发生在实际调用发送之前，占 {float(z["before_send_pct"]):.1f}%。'
                "下一步可以单独记录发送器等到下一次调用、执行发送和遇到背压的时间，确认这段等待从哪里来。"
                "本机模拟的批内发送顺序会影响这一比例，不能把它直接套用到交易所的网络延迟上。</p>"
            )
        if key == "sustain":
            body += table(subset(summary, "sustain"))
            slow = [z for z in read(out, "stalls") if z["phase"] == "sustain"]
            body += "<p>把超过 1 毫秒的行情按相邻序号连起来看。同一段里的几百条慢行情可能在等同一件事。下面逐条判断时间主要花在哪里，只有某一段占这条行情总耗时九成以上才归入该段，其余列为混合。一次连续积压可能跨越两个时间窗。</p>"
            body += rows_table(
                [
                    "版本",
                    "超 1 ms 条数",
                    "连续段数",
                    "最长一段条数",
                    "受影响的 100 ms 窗口",
                    "主要在收帧前",
                    "主要在收帧后",
                    "混合",
                ],
                [
                    [
                        z["variant"],
                        z["slow"],
                        z["episodes"],
                        z["longest"],
                        f'{z["affected"]} / {z["windows"]}',
                        z["communication_dominates"],
                        z["after_feed_dominates"],
                        z["mixed"],
                    ]
                    for z in slow
                ],
            )
        if key == "buffers":
            body += "<p>下表的比例是每轮申请新块的次数除以解码器取块总次数。同一轮的两行分别对应关闭和启用两块备用缓冲，括号中的调用次数不含未重新取块的空读。</p>"
            body += rows_table(
                [
                    "配置",
                    "轮次",
                    "新分配（取块总数）",
                    "新分配比例",
                    "备用命中",
                    "Feed 主动切换/秒",
                    "通信平均 µs",
                    "到 Book 平均 µs",
                    "到 Book P99.9 µs",
                    "CPU",
                ],
                [
                    [
                        z["variant"],
                        z["rep"],
                        f'{int(z["allocs"]):,}（{int(z["alloc_calls"]):,}）',
                        f'{float(z["alloc_pct"]):.3f}%',
                        z["spare_hits"],
                        f'{float(z["feed_voluntary_s"]):.2f}',
                        *[
                            f"{float(z[k]):.3f}"
                            for k in ("mean_us", "send_book_mean_us", "book_p999_us")
                        ],
                        f'{float(z["total_cpu_pct"]):.1f}%',
                    ]
                    for z in read(out, "operations")
                    if z["phase"] == "pool"
                ],
            )
        if key == "resources":
            trial_ids = {r["trial"]: r["variant"] for r in rows if r["phase"] == "perf"}
            cpu = read(out, "perf-stat")
            body += '<details><summary>查看 Perf 在线程级别记录的计数</summary><p>每个版本另测 5 秒。IPC 表示每个 CPU 周期平均完成的指令数。线程空转时的指令也算进去，不能把这些计数直接当作行情的业务计算量。用户态采样见 <a href="hotspots.csv">hotspots.csv</a>。采样轮不参与延迟排名。</p>'

            def cnt(v):
                return "N/A" if v == "N/A" else f"{float(v):,.0f}"

            def ipc(v):
                return "N/A" if v == "N/A" else f"{float(v):.2f}"

            roles = {"pub": "发送", "pub_io": "发送 I/O", "sub_io": "接收 I/O", "feed": "Feed"}
            body += (
                rows_table(
                    [
                        "方案",
                        "线程",
                        "TID",
                        "Cycles",
                        "Instructions",
                        "IPC",
                        "Branch Misses",
                        "上下文切换",
                        "采样数",
                    ],
                    [
                        [
                            trial_ids[z["trial"]],
                            roles[z["role"]],
                            z["tid"],
                            cnt(z["cycles"]),
                            cnt(z["instructions"]),
                            ipc(z["ipc"]),
                            cnt(z["branch_misses"]),
                            cnt(z["context_switches"]),
                            z["samples"],
                        ]
                        for z in cpu
                    ],
                )
                + "</details>"
            )
        body += "</section>"
    detail = rows_table(
        [
            "阶段",
            "配置",
            "每批",
            "轮次",
            "均值",
            "P99",
            "P99.9",
            "发送到 Book 均值",
            "发送到 Book P99.9",
            "CPU",
            "超过 1 ms",
        ],
        [
            [r[k] for k in ["phase", "variant", "burst", "rep"]]
            + [
                f"{float(r[k]):.3f}"
                for k in ["mean_us", "p99_us", "p999_us", "send_book_mean_us", "send_book999_us"]
            ]
            + [f'{float(r["total_cpu"]):.1f}%', r["over1ms_n"]]
            for r in rows
        ],
    )
    links = "".join(f'<a href="{p.name}">{p.name}</a>' for p in sorted(out.glob("*.csv")))
    foot = f'<section id="data"><h2>检查每一轮</h2><details><summary>展开 {len(rows)} 轮数据，延迟单位为 µs</summary>{detail}</details><p class="links">{links}</p></section></main></html>'
    (out / "index.html").write_text(head + intro + body + foot, encoding="utf-8")


def render(out):
    data = read(out, "trials")
    summary = read(out, "summary")
    panel(out, data, "screen")
    panel(out, data, "confirm")
    comparison(out, data)
    fast(out, summary)
    resources(out, summary)
    plot_distribution(out, data)
    parts(out, data)
    stability(out, data)
    burst_plot(out, data, summary)
    burst_tail_plot(out, data)
    diagnostics(out, data)
    buffers(out, data)
    time_plot(out, data)
    images = ["comparison", "overview", "tail", "distribution", "fastest", "sustain"]
    if (out / "incident.csv").exists():
        anomaly(out, data)
        images.append("incident")
    images += ["resources", "screen", "segments", "buffers", "interest", "burst", "burst-tail"]
    dashboard(out, data, summary, images)
    return ["index.html"] + [k + ".png" for k in images]


def package(out, names):
    """独立目录只从 CSV 重绘并逐字节比较。归档只包含图表和表格。"""
    from tempfile import TemporaryDirectory
    from html.parser import HTMLParser
    import shutil

    class Links(HTMLParser):
        def handle_starttag(self, tag, attrs):
            for k, v in attrs:
                if k in ("href", "src") and not v.startswith("#"):
                    check(Path(v).name == v and v in assets, "缺失图表或数据 " + v)

    csvs = sorted(f.name for f in out.glob("*.csv"))
    assets = csvs + names + ["windows.svg"]
    with TemporaryDirectory() as scratch:
        folder = Path(scratch)
        for file in csvs:
            shutil.copyfile(out / file, folder / file)
        check(render(folder) == names, "重绘清单不符")
        for file in names:
            check((out / file).read_bytes() == (folder / file).read_bytes(), file + " 重绘有差异")
    Links().feed((out / "index.html").read_text())
    archive = out / "charts-and-data.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for file in assets:
            check(not (out / file).is_symlink(), file)
            z.write(out / file, file)
    with zipfile.ZipFile(archive) as z:
        check(z.testzip() is None and z.namelist() == assets, "压缩包不完整")
        for file in assets:
            check(z.read(file) == (out / file).read_bytes(), "文件哈希不符")
    print(len(names) - 1, "PNG", len(csvs), "CSV，离线网页、逐窗 SVG 和压缩包复核通过")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("out", type=Path)
    p.add_argument("--font", type=Path)
    p.add_argument("--bold", type=Path, help="中文粗体文件")
    p.add_argument("--package", action="store_true")
    args = p.parse_args()
    if args.bold:
        font_manager.fontManager.addfont(args.bold)
    setup(args.font)
    names = render(args.out)
    if args.package:
        package(args.out, names)
