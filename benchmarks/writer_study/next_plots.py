"""所有图仅依赖轻量表格。时间统一从单调钟差分，图中单位随坐标标明。"""

import csv
import os
from collections import defaultdict
from pathlib import Path
from statistics import median

import matplotlib as mpl
import numpy as np

mpl.use("Agg")
from matplotlib import font_manager as fm
from matplotlib import pyplot as plt
from matplotlib.patches import Rectangle
from matplotlib.ticker import FuncFormatter
from next_plan import BASE, ENC

N = "#173653"
SLATE = "#536f87"
TEAL = "#007f73"
BLUE = "#267cba"
GOLD = "#c05c20"
PLUM = "#7353a2"
LINE = "#dfe8ed"
TINT = "#f1f6f9"
COLORS = [SLATE, BLUE, PLUM, TEAL]
FONT = os.environ.get("QW_FONT", str(Path(os.environ.get("QW_SCRATCH", ".")) / "Noto.otf"))
fm.fontManager.addfont(FONT)
mpl.rcParams.update(
    {
        "font.family": fm.FontProperties(fname=FONT).get_name(),
        "font.size": 11,
        "axes.unicode_minus": False,
        "text.color": N,
        "xtick.color": SLATE,
        "ytick.color": N,
        "axes.labelcolor": N,
        "axes.titlecolor": N,
        "axes.spines.left": False,
        "axes.spines.bottom": False,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "xtick.major.size": 0,
        "ytick.major.size": 0,
        "axes.axisbelow": True,
        "axes.titlepad": 11,
        "axes.titlelocation": "left",
        "axes.titlesize": 13,
    }
)


def collect(path):
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def fmt(x):
    if x == 0:
        return "0"
    if abs(x) >= 1000:
        return f"{x:,.1f}"
    if abs(x) >= 100:
        return f"{x:,.2f}"
    if abs(x) >= 1:
        return f"{x:.2f}"
    if abs(x) < 0.0001:
        return "<0.0001"
    return f"{x:.4f}".rstrip("0").rstrip(".")


def page(number, title, sub, note):
    fig = plt.figure(figsize=(14, 8.5), facecolor="white")
    fig.text(
        0.04,
        0.945,
        "QBOOK    /    WRITER      •      " + number,
        fontsize=11,
        color=TEAL,
        weight="normal",
    )
    fig.text(0.04, 0.874, title, fontsize=22, weight="normal")
    fig.text(0.04, 0.824, sub, fontsize=11.8, color=SLATE)
    fig.add_artist(plt.Line2D([0.04, 0.96], [0.093, 0.093], color=LINE))
    fig.text(0.04, 0.047, note, fontsize=10.5, color=SLATE)
    return fig


def grid(fig, j):
    return fig.add_axes([0.129 + 0.474 * (j % 2), 0.522 - 0.35 * (j // 2), 0.329, 0.212])


def bars(fig, idx, title, labels, values, colors=None, raw=None, log=False):
    ax = grid(fig, idx)
    ax.set_title(title)
    ax.grid(axis="x", color=LINE)
    ax.set_yticks(range(len(labels)), labels)
    ax.set_ylim(len(labels) - 0.4, -0.6)
    ax.tick_params(axis="y", pad=10)
    if raw is None:
        ax.barh(range(len(labels)), values, color=colors or COLORS[: len(labels)], height=0.56)
        maxv = max(max(values), 0.001)
        ax.set_xlim(0, maxv * 1.23)
        for j, v in enumerate(values):
            ax.text(v + 0.018 * maxv, j, fmt(v), va="center", size=10.8)
        ax.xaxis.set_major_locator(mpl.ticker.MaxNLocator(5, steps=[1, 2, 2.5, 5, 10]))
    else:
        maximum = max(max(x) for x in raw)
        minimum = min(min(x) for x in raw)
        if log and minimum > 0:
            ax.set_xscale("log")
            ax.xaxis.set_major_formatter(FuncFormatter(lambda x, i: f"{x:g}"))
            ax.minorticks_off()
            ax.set_xlim(minimum * 0.65, maximum * 1.42)
        else:
            ax.set_xlim(-0.022 * maximum if minimum == 0 else 0, max(0.01, maximum) * 1.09)
        for j, vals in enumerate(raw):
            c = (colors or COLORS)[j]
            ax.plot([min(vals), max(vals)], [j, j], lw=1.4, color=c, alpha=0.55)
            ax.scatter(
                vals,
                j + np.linspace(-0.095, 0.095, len(vals)),
                s=44,
                edgecolor=c,
                facecolor="white",
                lw=1.55,
                zorder=3,
            )
            ax.scatter([values[j]], [j], marker="D", s=47, color=c, zorder=4)
            ax.text(
                1.02, j, fmt(values[j]), transform=ax.get_yaxis_transform(), va="center", size=10.3
            )
    return ax


def finish(root, fig, name):
    fig.savefig(root / (name + ".png"), dpi=155, facecolor="white")
    plt.close(fig)


def vals(data, phase, labels, key, scale=1, rate=None):
    samples = [
        [
            float(x[key]) / scale
            for x in data
            if x["phase"] == phase and x["label"] == name and (not rate or x["rate"] == rate)
        ]
        for name in labels
    ]
    if not all(samples):
        raise ValueError((phase, labels, key))
    return [median(v) for v in samples], samples


def screening(root, data):
    def groups(phase, ids, names, fig, fields, colors=None):
        for j, (title, key, scale, style) in enumerate(fields):
            v, raw = vals(data, phase, ids, key, scale)
            bars(
                fig, j, title, names, v, colors=colors, raw=raw if style else None, log=style == "log"
            )

    fig = page(
        "01    编码策略",
        "两类文件分别换编码，哪一步省下的时间更多？",
        "125 万条/秒  ·  每轮 4 秒 × 3 轮  ·  保持 V9 订单编码、单交接位置和 1,024 行批次  ·  数字为各轮中位数",
        "批写占比是后台执行 WriteTable 的墙钟时间占比。后台 CPU 以一个逻辑核为 100%。文件体积含初始化、预热、保护和快照。",
    )
    groups(
        "encode",
        [BASE, "C_0_none_0", "T_0_none_0", ENC],
        ["V9", "只改撤单", "只改成交", "两类都改"],
        fig,
        [
            ("A   后台批写占正式窗口比例（%）", "write_pct", 1, None),
            ("B   后台线程 CPU（%）", "bg_cpu", 1, None),
            ("C   前台等待交接位置的时间占比（%）", "drain_pct", 1, None),
            ("D   全部文件平均每条行情的字节数", "bytes_event", 1, None),
        ],
    )
    finish(root, fig, "01_encoding")
    fig = page(
        "02    交接容量",
        "前台少等了多久，后台又多等了多久？",
        "125 万条/秒  ·  新编码，固定 1,024 行  ·  每组 3 轮 × 4 秒  ·  在途批数包含正在写的那一批  ·  原单槽与新单槽对照交接机制的成本",
        "下排横轴为对数刻度。空心点表示各轮，实心菱形和右侧数字表示中位数。Writer Add 返回时，该批记录可能仍在等待写入。",
    )
    groups(
        "slots",
        [ENC, "E_1_none_0", "E_2_none_0", "E_4_none_0"],
        ["原单槽", "新单槽", "最多 2 批", "最多 4 批"],
        fig,
        [
            ("A   前台等待交接位置的时间占比（%）", "drain_pct", 1, None),
            ("B   批次交出到后台开写，平均耗时（µs）", "post_mean_us", 1, None),
            ("C   订单簿更新 → Writer Add  P99（µs）", "writer_p99_us", 1, "log"),
            ("D   Feed 接收 → 订单簿更新  P99.9（µs）", "market_p999_us", 1, "log"),
        ],
    )
    finish(root, fig, "02_handoff")


def deadlines(root, data):
    fig = page(
        "03    超时交批",
        "同一个 10 毫秒时限，给哪些文件用？",
        "10 万条/秒  ·  V9 原交接、原编码  ·  每轮 4 秒 × 3 轮  ·  上排从计划发送开始计时，终点是对应批次的写入回调",
        "只读时钟组不提前提交，用于观察检查时钟的额外开销。交批时限从该文件第一行进入缓冲区起算，随后还要排队和写入。",
    )
    groupset = [BASE, "V9_0_clock_10", "V9_0_T_10", "V9_0_CT_10", "V9_0_OCT_10"]
    labels = ["满批提交", "只读时钟", "仅成交", "成交＋撤单", "三类全部"]
    colors = [SLATE, "#94a9bb", BLUE, TEAL, GOLD]
    for i, (key, title, scale) in enumerate(
        [
            ("trades_due_batch_p999_us", "A   成交批写 P99.9（ms）", 1000),
            ("cancels_due_batch_p999_us", "B   撤单批写 P99.9（ms）", 1000),
            ("calls_s", "C   后台每秒开始写入的批次数", 1),
            ("bytes_event", "D   全部文件平均每条行情的字节数", 1),
        ]
    ):
        bars(fig, i, title, labels, vals(data, "timer", groupset, key, scale)[0], colors)
    finish(root, fig, "03_timeout")
    fig = page(
        "04    到期与交接",
        "当三种记录几乎同时到期，增加交接位置有用吗？",
        "10 万条/秒  ·  撤单和成交使用新编码  ·  三类文件各设 10 ms 交批时限  ·  每种方案 3 轮，正式测量各 4 秒",
        "同步按三类截止时刻最大差不超过 100 µs 统计。右下图为空心点显示各轮、菱形显示中位数。时间单位 µs 为微秒，ms 为毫秒。",
    )
    ids = ["E_0_OCT_10", "E_2_OCT_10", "E_4_OCT_10"]
    names = ["原单槽", "最多 2 批", "最多 4 批"]
    audit = collect(root / "checks/deadline_audit.csv")
    nums = []
    for key in ids:
        sel = [x for x in audit if x["label"] == key and x["phase"] == "sync"]
        nums.append(
            100 * sum(int(x["triple_100us"]) for x in sel) / sum(int(x["trade_anchors"]) for x in sel)
        )
    colors = [SLATE, BLUE, TEAL]
    bars(fig, 0, "A   成交批中与另两类同步到期的比例（%）", names, nums, colors)
    for i, (key, title, scale) in enumerate(
        [
            ("drain_pct", "B   前台等待交接位置的时间占比（%）", 1),
            ("writer_p99_us", "C   订单簿更新 → Writer Add  P99（µs）", 1),
            ("trades_due_batch_p999_us", "D   计划发送 → 成交批写回调  P99.9（ms）", 1000),
        ],
        1,
    ):
        v, raw = vals(data, "sync", ids, key, scale)
        bars(fig, i, title, names, v, colors, raw if i == 3 else None)
    finish(root, fig, "04_alignment")
    fig = page(
        "05    等待时限",
        "写得更早，需要多花多少 CPU 和磁盘空间？",
        "10 万条/秒  ·  新编码、最多 4 批在途  ·  每组 3 轮 × 4 秒  ·  仅成交、两类和三类分别指成交、再加撤单、再加订单",
        "延迟从原计划发送算起。较短的时限会产生更多小批次。文件空间包含页、列和文件尾等额外信息，写入回调不等于断电安全。",
    )
    ids = ["E_4_T_10", "E_4_CT_10", "E_4_OCT_20", "E_4_OCT_10", "E_4_OCT_5"]
    names = ["仅成交 10 ms", "两类 10 ms", "三类 20 ms", "三类 10 ms", "三类 5 ms"]
    colors = [SLATE, PLUM, BLUE, TEAL, GOLD]
    for j, (key, title, scale) in enumerate(
        [
            ("trades_due_batch_p999_us", "A   成交批写 P99.9（ms）", 1000),
            ("orders_due_batch_p999_us", "B   订单批写 P99.9（ms）", 1000),
            ("bg_cpu", "C   后台线程 CPU（%）", 1),
            ("bytes_event", "D   全部文件平均每条行情的字节数", 1),
        ]
    ):
        bars(fig, j, title, names, vals(data, "timegrid", ids, key, scale)[0], colors)
    finish(root, fig, "05_tradeoff")


def burst(root, data):
    fig = page(
        "06    突发行情",
        "每毫秒集中发送 1,250 条行情，队列能缓冲多少？",
        "平均 125 万条/秒  ·  每组 3 轮 × 4 秒  ·  固定 1,024 行批次  ·  V9 沿用订单列优化，其余组另优化撤单和成交",
        "每个空心点表示独立一轮，菱形和右侧数字为中位数。A、B、C 横轴取对数。计划发送包含发送器分批发出的时间。",
    )
    ids = [BASE, ENC, "E_2_none_0", "E_4_none_0"]
    names = ["V9", "新编码", "最多 2 批", "最多 4 批"]
    for j, (key, title, scale) in enumerate(
        [
            ("scheduled_book_p999_us", "A   计划发送 → 订单簿更新  P99.9（ms）", 1000),
            ("market_p999_us", "B   Feed 接收 → 订单簿更新  P99.9（µs）", 1),
            ("writer_p99_us", "C   订单簿更新 → Writer Add  P99（µs）", 1),
            ("drain_pct", "D   前台等待交接位置的时间占比（%）", 1),
        ]
    ):
        v, raw = vals(data, "burst", ids, key, scale)
        bars(fig, j, title, names, v, raw=raw, log=j < 3)
    finish(root, fig, "06_burst")


def alignment(root, data):
    import gzip

    from next_audit import write

    fig = page(
        "07    一次真实的交接过程",
        "三个文件的倒计时，为什么会排到一起？",
        "新编码  ·  每秒 10 万条  ·  每类从首行起计时 10 ms  ·  取各自第一轮正式窗口最初 32 ms，标注到期时刻",
        "圆点为达到 10 ms 的时刻，横条是后台写入。空档也可能包含等前台检查、等位置和准备交接。两个实验的时间轴各自从零开始。",
    )
    records = []
    for j, (label, title) in enumerate(
        [("E_0_OCT_10", "A   原来只有一个位置"), ("E_2_OCT_10", "B   最多两批在途")]
    ):
        row = next(
            x for x in data if x["phase"] == "sync" and x["index"] == 1 and x["label"] == label
        )
        folder = root / "trials" / row["name"]
        origin = int(collect(folder / "publisher.csv")[0]["origin"]) + 10**9 * row["warm"]
        with gzip.open(folder / "groups.csv.gz", "rt") as f:
            groups = [
                g
                for g in csv.DictReader(f)
                if g["trigger"] == "timeout" and 0 <= int(g["deadline"]) - origin < 32 * 10**6
            ]
        ax = fig.add_axes([0.118, 0.53 - j * 0.35, 0.805, 0.195])
        ax.set_title(title)
        ax.set(xlim=(-0.1, 32.3), ylim=(-0.6, 2.85), xticks=range(0, 33, 4))
        ax.set_yticks([2, 1, 0], ["订单", "撤单", "成交"])
        ax.set_xlabel("正式测量开始后经过的时间（ms）", labelpad=3)
        ax.grid(axis="x", color=LINE)
        for g in groups:
            key = ["orders", "cancels", "trades"].index(g["file"])
            y = 2 - key
            c = [BLUE, GOLD, TEAL][key]
            rec = dict(name=row["name"], file=g["file"], rows=g["rows"])
            for field in (
                "first",
                "deadline",
                "request",
                "grant",
                "post",
                "write",
                "end",
                "callback",
            ):
                rec[field + "_ms"] = (int(g[field]) - origin) / 1e6
            records.append(rec)
            t = rec["deadline_ms"]
            ax.scatter([t], [y], s=30, c=c, zorder=3)
            ax.plot([t, rec["write_ms"]], [y, y], color=SLATE, lw=1, ls=":")
            ax.barh(
                y,
                rec["end_ms"] - rec["write_ms"],
                left=rec["write_ms"],
                color=c,
                alpha=0.85,
                height=0.28,
            )
            ax.text(t, y + 0.24, f"{t:.3f}", ha="center", size=10, color=c)
    write(root / "timeline.csv", records)
    finish(root, fig, "07_timeline")


def comparison(root, data, phase, rate, ids, names, number, title, subtitle, filename, fields):
    fig = page(
        number,
        title,
        subtitle,
        "每个空心点代表独立一轮，菱形与右侧数字表示各轮中位数。延迟横轴标注单位，µs 为微秒，ms 为毫秒。所有点都保留。",
    )
    for j, (key, what, scale, log) in enumerate(fields):
        v, raw = vals(data, phase, ids, key, scale, rate)
        bars(fig, j, what, names, v, [SLATE, TEAL, BLUE, PLUM], raw=raw, log=log)
    finish(root, fig, filename)


def confirm(root, data):
    from next_plan import FINAL, S4

    comparison(
        root,
        data,
        "normal",
        100000,
        [BASE, S4, FINAL],
        ["V9", "编码＋4 批", "再加 10 ms"],
        "08    常态复验",
        "常态运行时，哪一段真正受益？",
        "10 万条/秒  ·  5 秒预热，15 秒测量，2 秒保护  ·  各 3 轮  ·  下排延迟为对数刻度",
        "08_normal",
        [
            ("trades_due_batch_p999_us", "A   计划发送 → 成交批写  P99.9（ms）", 1000, False),
            ("bytes_event", "B   全部文件平均每条行情的字节数", 1, False),
            ("writer_p99_us", "C   订单簿更新 → Writer Add  P99（µs）", 1, True),
            ("market_p999_us", "D   Feed 接收 → 订单簿更新  P99.9（µs）", 1, True),
        ],
    )
    comparison(
        root,
        data,
        "high",
        1250000,
        [BASE, FINAL],
        ["V9", "组合版"],
        "09    高负载复验",
        "高负载下，批写成本和行情延迟分别怎么变？",
        "125 万条/秒  ·  V9 与组合版交替运行 4 对，每轮 15 秒  ·  组合版使用新编码、最多 4 批在途、10 ms 交批  ·  下排为对数刻度",
        "09_high",
        [
            ("write_pct", "A   后台批写占正式窗口的比例（%）", 1, False),
            ("bg_cpu", "B   后台线程 CPU（%）", 1, False),
            ("batch_p999_us", "C   订单簿更新 → 批写回调  P99.9（ms）", 1000, True),
            ("market_p999_us", "D   Feed 接收 → 订单簿更新  P99.9（µs）", 1, True),
        ],
    )


def stages(root, data):
    from next_audit import write
    from next_plan import FINAL

    parts = []
    for x in data:
        if x["phase"] != "detail":
            continue
        for r in collect(root / "trials" / x["name"] / "stages.csv"):
            parts.append(dict(rate=x["rate"], label=x["label"], **r))
    write(root / "stages.csv", parts)
    fig = page(
        "10    逐笔诊断",
        "一条成交记录的时间花在哪里？",
        "从订单簿更新到批写回调  ·  每种条件单独诊断 4 秒，全量打点  ·  逐笔求差后取均值，单位为微秒（µs）",
        "各行是互不重叠的时间段，可以相加。分位数不能这样相加。诊断探针有额外开销，正式性能比较见常态和高负载复验图。",
    )
    table = [
        ("book_pop", "订单簿更新 → Writer 出队"),
        ("pop_append", "出队 → 追加到列缓冲"),
        ("fill", "追加 → 申请交批（等其他记录）"),
        ("drain", "申请 → 获得交接位置"),
        ("prepare", "整理列缓冲并发布批次"),
        ("bg_wait", "发布 → 后台开始写"),
        ("write", "后台 WriteTable"),
        ("callback", "写入结束 → 回调"),
    ]
    names = ["10 万  ·  V9", "10 万  ·  组合版", "125 万  ·  V9", "125 万  ·  组合版"]
    cols = []
    for rate in [100000, 1250000]:
        for label in [BASE, FINAL]:
            numbers = {
                p["stage"]: float(p["mean"])
                for p in parts
                if p["label"] == label and p["rate"] == rate and p["file"] == "trades"
            }
            cols.append([numbers[k] for k, _ in table])

    def cell(x, y, w, h, c):
        fig.add_artist(
            Rectangle(
                (x, y), w, h, facecolor=c, edgecolor="none", transform=fig.transFigure, zorder=0
            )
        )

    cell(0.04, 0.708, 0.92, 0.062, N)
    fig.text(0.055, 0.729, "处理阶段", fontsize=12, color="white")
    for j, x in enumerate(names):
        fig.text(0.400 + j * 0.159, 0.729, x, ha="center", color="white", fontsize=12)
    for i, (_, name) in enumerate([*table, ("sum", "从订单簿更新到回调的平均时间")]):
        y = 0.65 - i * 0.059
        cell(0.04, y, 0.92, 0.058, "#deeeea" if i == len(table) else TINT if i % 2 == 0 else "white")
        fig.text(0.055, y + 0.018, name, fontsize=11.5)
        for j, values in enumerate(cols):
            val = sum(values) if i == len(table) else values[i]
            fig.text(
                0.400 + j * 0.159,
                y + 0.018,
                f"{val:,.3f}",
                color=TEAL if j % 2 else N,
                ha="center",
                fontsize=12,
            )
    finish(root, fig, "10_stages")


def steady(root, data, phase="steady"):
    from next_audit import write
    from next_plan import FINAL

    fig = page(
        "11    60 秒首次验证" if phase == "steady" else "20    60 秒反序复验",
        "同一负载持续一分钟，延迟会一直很低吗？"
        if phase == "steady"
        else "这次先跑组合版，再跑 V9，尖峰还会出现吗？",
        "每秒 125 万条  ·  每个版本独立跑一次  ·  每点 100 ms，按计划序号计算延迟，每窗 125,000 条  ·  纵轴均为对数刻度",
        "上下图是不同轮次，横轴均为各自开始后的时间。每窗 P99.9 用来寻找尖峰，整轮 P99.9 由全部 7,500 万条直接计算。",
    )
    points = []
    series = {}
    for name, label in [("V9", BASE), ("组合版", FINAL)]:
        x = next(v for v in data if v["phase"] == phase and v["label"] == label)
        values = collect(root / "trials" / x["name"] / "series.csv")
        points.extend(dict(version=name, **v) for v in values)
        series[name] = (x, values)
    for i, (name, (x, values)) in enumerate(series.items()):
        ax = fig.add_axes([0.097, 0.522 - i * 0.35, 0.84, 0.21])
        title = f"{name}   ·   整轮行情更新 P99.9 为 {fmt(x['market_p999_us'])} µs，Writer Add P99.9 为 {fmt(x['writer_p999_us'])} µs"
        ax.set_title(title)
        ax.set_yscale("log")
        ax.set_xlim(0, 60)
        ax.set_ylabel("延迟（µs）")
        ax.minorticks_off()
        ax.yaxis.set_major_formatter(FuncFormatter(lambda x, i: f"{x:g}"))
        ax.grid(color=LINE)
        ax.set_xlabel("测量时间（秒）", labelpad=4)
        for key, legend, c in [
            ("writer_p999_us", "订单簿更新 → Writer Add", GOLD),
            ("market_p999_us", "Feed 接收 → 订单簿更新", TEAL),
        ]:
            ax.plot(
                [float(v["start_ms"]) / 1000 + 0.05 for v in values],
                [float(v[key]) for v in values],
                label=legend,
                lw=1.1,
                color=c,
            )
        if not i:
            fig.legend(
                *ax.get_legend_handles_labels(),
                frameon=False,
                ncol=2,
                fontsize=10.7,
                loc="upper right",
                bbox_to_anchor=(0.972, 0.982),
            )
    limits = (min(ax.get_ylim()[0] for ax in fig.axes), max(ax.get_ylim()[1] for ax in fig.axes))
    for ax in fig.axes:
        ax.set_ylim(*limits)
    write(root / (phase + "_series.csv"), points)
    finish(root, fig, "11_steady" if phase == "steady" else "20_recheck")


def sparse(root, data):
    fig = page(
        "12    清淡行情",
        "每秒只有 1,000 条成交，等多久才能写完？",
        "1 万条行情/秒，成交占 10%  ·  3 轮 × 4 秒  ·  每轮正好 4,000 条成交  ·  对于样本很少的整批写入，优先看慢记录的实际数量",
        "A、B 以正式窗口内计划发送的成交为准，回调晚于窗口的也计入。各柱为三轮中位数。每条字节数包含 10 万条初始建簿记录。",
    )
    ids = [BASE, "E_4_none_0", "E_4_OCT_20", "E_4_OCT_10"]
    names = ["V9", "编码＋4 批", "再加 20 ms", "再加 10 ms"]
    for j, (key, title, scale) in enumerate(
        [
            ("trades_over_100ms", "A   超过 100 ms 才完成批写的成交（条）", 1),
            ("trades_due_batch_p99_us", "B   计划发送 → 成交批写  P99（ms）", 1000),
            ("bg_cpu", "C   后台线程 CPU（%）", 1),
            ("bytes_event", "D   全部文件平均每条行情的字节数", 1),
        ]
    ):
        bars(fig, j, title, names, vals(data, "sparse", ids, key, scale)[0])

    finish(root, fig, "12_sparse")


def controls(root, data):
    from next_plan import S4

    fig = page(
        "13    对照 · 编码和交接",
        "写得快和腾得快，是同一件事吗？",
        "125 万条/秒  ·  所有组都等到 1,024 行才交批  ·  每轮 4 秒 × 3 轮  ·  只改编码、只增加交接位置和同时修改两项分别对照",
        "A 按 WriteTable 实际覆盖窗口的时长计算。B 是等待交接位置的时长占比。下排空心点为单轮，菱形为各轮中位数，横轴取对数。",
    )
    ids = [BASE, "V9_4_none_0", ENC, S4]
    names = ["V9", "仅 4 批", "仅新编码", "编码＋4 批"]
    for j, (key, title, scale) in enumerate(
        [
            ("write_pct", "A   后台批写时间占比（%）", 1),
            ("drain_pct", "B   前台等待交接位置的时间占比（%）", 1),
            ("writer_p99_us", "C   订单簿更新 → Writer Add  P99（µs）", 1),
            ("batch_p999_us", "D   订单簿更新 → 批写回调  P99.9（ms）", 1000),
        ]
    ):
        v, raw = vals(data, "cross", ids, key, scale)
        bars(fig, j, title, names, v, raw=raw if j >= 2 else None, log=j >= 2)
    finish(root, fig, "13_cross")
    fig = page(
        "14    对照 · 交接容量",
        "同样一段交接代码，只多给一个位置会怎样？",
        "10 万条/秒  ·  三类文件都设 10 ms 交批，使用相同的新编码  ·  每种容量 3 轮 × 4 秒  ·  两个位置中包含后台正在写的那一批",
        "A 按三轮成交定时批合并计算，三类到期时间相差不超过 100 µs 计一次。B 为中位数。下排空心点为单轮，菱形为中位数。",
    )
    ids = ["E_1_OCT_10", "E_2_OCT_10"]
    names = ["最多 1 批", "最多 2 批"]
    records = collect(root / "checks/deadline_audit.csv")
    nums = []
    for key in ids:
        cohort = [x for x in records if x["phase"] == "mechanism" and x["label"] == key]
        nums.append(
            100
            * sum(int(x["triple_100us"]) for x in cohort)
            / sum(int(x["trade_anchors"]) for x in cohort)
        )
    colors = [SLATE, TEAL]
    bars(fig, 0, "A   同时到期的成交批占比（%）", names, nums, colors)
    for j, (key, title, scale) in enumerate(
        [
            ("drain_pct", "B   前台等待交接位置的时间占比（%）", 1),
            ("writer_p99_us", "C   订单簿更新 → Writer Add  P99（µs，对数）", 1),
            ("trades_due_batch_p999_us", "D   计划发送 → 成交批写  P99.9（ms）", 1000),
        ],
        1,
    ):
        v, raw = vals(data, "mechanism", ids, key, scale)
        bars(fig, j, title, names, v, colors, raw=raw if j >= 2 else None, log=j == 2)
    finish(root, fig, "14_capacity")


def overview(root, comparison, data):
    from next_tables import FIELDS, HEADLINE, summary_rows

    tab = {(x["phase"], x["metric"]): x for x in summary_rows(comparison)}
    total = sum(x["verified"] for x in data)
    ok = sum(t["all_ok"] for t in data)
    fig = page(
        "00    实验总览",
        "从收到行情到写完一批，哪一段变快了？",
        "V9 已优化订单编码，前台自旋、后台单线程写入。组合版再优化撤单和成交，最多 4 批在途，满 1,024 行或到 10 ms 就申请交批。",
        "变化按各轮中位数计算。CPU 以一个逻辑核为 100%。批写终点是回调，未测断电安全。分阶段单次诊断和两对 60 秒长测另列。",
    )

    def cell(x, y, w, h, c):
        fig.add_artist(
            Rectangle(
                (x, y), w, h, facecolor=c, edgecolor="none", transform=fig.transFigure, zorder=0
            )
        )

    def word(x, y, v, c=N, ha="left", sz=11.3):
        fig.text(x, y, str(v), va="center", ha=ha, fontsize=sz, color=c)

    start = 0.04
    cell(start, 0.694, 0.338, 0.096, N)
    word(0.053, 0.744, "指标与计时边界", "white", sz=13)
    for i, (phase, load) in enumerate(
        [
            ("normal", "10 万条/秒     ·     3 轮 × 15 秒"),
            ("high", "125 万条/秒     ·     4 轮 × 15 秒"),
        ]
    ):
        x = 0.378 + i * 0.291
        cell(x, 0.74, 0.291, 0.05, SLATE if i == 0 else TEAL)
        cell(x, 0.694, 0.291, 0.046, "#e5eff5" if i == 0 else "#dff1ec")
        word(x + 0.1455, 0.767, load, "white", "center", 12)
        for j, key in enumerate(["V9", "组合版", "相对变化"]):
            word(x + 0.086 + j * 0.095, 0.717, key, N, "right")
    names = [
        "接收 → 订单簿更新  P99.9",
        "更新 → Writer Add  P99",
        "计划发送 → 成交批写  P99.9",
        "更新 → 所有行情批写  P99.9",
        "后台执行批写的时间占比",
        "前台等待交接位置的时间占比",
        "后台线程 CPU",
        "前台和后台合计 CPU",
        "每条行情分摊的文件空间",
    ]
    for j, key in enumerate(HEADLINE):
        y = 0.638 - 0.055 * j
        cell(0.04, y, 0.92, 0.054, TINT if j % 2 == 0 else "white")
        word(0.052, y + 0.027, names[j])
        word(0.361, y + 0.027, FIELDS[key][1], SLATE, "right", 10.6)
        for i, phase in enumerate(["normal", "high"]):
            item = tab[phase, key]
            x = 0.378 + i * 0.291
            for k, attr in enumerate(["baseline_median", "candidate_median"]):
                v = item[attr]
                word(x + 0.086 + 0.095 * k, y + 0.027, fmt(v), N, "right")
            v = item["change_pct"]
            txt = (
                "—"
                if v is None
                else f"{v:+.2f}%"
                if -99.995 < v < -99.94
                else ("↓ >99.99%" if -100 < v <= -99.995 else f"{v:+.1f}%")
            )
            word(x + 0.276, y + 0.027, txt, TEAL if v is not None and v < 0 else GOLD, "right")
    for x in (0.378, 0.669):
        fig.add_artist(plt.Line2D([x, x], [0.198, 0.74], color=LINE, linewidth=1.1))
    word(
        0.04,
        0.146,
        f"含短测与诊断共 {len(data)} 轮   /   每轮均完成文件读回   /   共核验 {total:,} 条行情（含初始化、预热与保护）   /   {ok} 轮通过整窗速率检查",
        SLATE,
        sz=11,
    )
    finish(root, fig, "00_summary")


def guard(root, data):
    from next_plan import FINAL, S4

    comparison(
        root,
        data,
        "guard",
        1000000,
        [BASE, S4, FINAL],
        ["V9", "编码＋4 批", "再加 10 ms"],
        "15    中间负载",
        "每秒 100 万条时，10 ms 时限还会起作用吗？",
        "各 3 轮 × 4 秒  ·  成交约 10 万条/秒，凑满 1,024 条理论需要约 10.24 ms  ·  下排为对数刻度",
        "15_guard",
        [
            ("timeout_calls", "A   在正式窗口内因到期申请交批的次数", 1, False),
            ("trades_due_batch_p999_us", "B   计划发送 → 成交批写  P99.9（ms）", 1000, False),
            ("writer_p99_us", "C   订单簿更新 → Writer Add  P99（µs）", 1, True),
            ("market_p999_us", "D   Feed 接收 → 订单簿更新  P99.9（µs）", 1, True),
        ],
    )


def stall_view(root, data, stalls):
    from next_tables import SCENES

    blocked = sorted(
        [x for x in stalls if x["record_block_ms"] > 0],
        key=lambda v: v["record_block_ms"],
        reverse=True,
    )
    if not blocked:
        return
    picked = blocked[:7]
    fig = page(
        "16    背压与停顿",
        "Book 因队列塞满而等待时，Writer 正在做什么？",
        f"{len(stalls)} 轮中有 {len(blocked)} 轮发生 Record Queue 满重试。按每轮重试总时长列出最长的 {len(picked)} 轮，各自归一到 100%，左侧标明实际总时长。",
        "两图观察同一时段，不能相加。后台开写前的空档从上一批回调和本批交出两者中较晚的时刻算起。等待原因还需线程调度证据。",
    )
    for j, fields in enumerate(
        [
            [
                ("sum_front_wait_ms", "等后台交接位置", GOLD),
                ("sum_front_prepare_ms", "整理并交批", PLUM),
                ("sum_front_other_ms", "其余时间", LINE),
            ],
            [
                ("sum_bg_write_ms", "WriteTable 内", TEAL),
                ("sum_bg_ready_gap_ms", "已交出，未开写", BLUE),
                ("other", "其余时间", LINE),
            ],
        ]
    ):
        ax = fig.add_axes([0.283 + j * 0.348, 0.236, 0.308, 0.473])
        ax.set_title(["A   Writer 前台", "B   写文件的后台"][j])
        ax.set_yticks([])
        ax.set_ylim(len(picked) - 0.5, -0.6)
        ax.set_xlim(0, 100)
        ax.set_xticks([0, 25, 50, 75, 100], ["0", "25%", "50%", "75%", "100%"])
        ax.set_axisbelow(True)
        ax.grid(axis="x", color=LINE)
        for i, v in enumerate(picked):
            total = v["record_block_ms"]
            if j == 0:
                ax.text(
                    -0.087,
                    i - 0.13,
                    f"{SCENES[v['phase']]}  ·  第 {next(r['index'] for r in data if r['name'] == v['name'])} 轮",
                    transform=ax.get_yaxis_transform(),
                    ha="right",
                    va="center",
                    fontsize=11.2,
                )
                ax.text(
                    -0.087,
                    i + 0.19,
                    f"{v['label']}    /    {total:.3f} ms",
                    transform=ax.get_yaxis_transform(),
                    ha="right",
                    va="center",
                    fontsize=9.8,
                    color=SLATE,
                )
            x = 0
            for key, title, color in fields:
                w = (100 - x) if key == "other" else v[key] * 100 / total
                ax.barh(i, w, height=0.55, left=x, color=color)
                if w >= 17:
                    ax.text(
                        x + 0.5 * w,
                        i,
                        f"{w:.1f}%",
                        ha="center",
                        va="center",
                        fontsize=10,
                        color=N if color == LINE else "white",
                    )
                x += w
        for idx, (key, title, color) in enumerate(fields):
            ax.text(
                [0.0, 0.399, 0.751][idx], -0.13, "■", transform=ax.transAxes, color=color, fontsize=12
            )
            ax.text([0.044, 0.443, 0.795][idx], -0.13, title, transform=ax.transAxes, fontsize=9.8)
    finish(root, fig, "16_stalls")


def events(root, data):
    from next_audit import write
    from next_plan import FINAL, S4

    bins = defaultdict(lambda: [0, 0, 0, 0])
    for row in collect(root / "by_file.csv"):
        p = (row["phase"], row["label"], int(row["rate"]), row["file"])
        for j, k in enumerate(("n", "over_10ms", "over_20ms", "over_100ms")):
            bins[p][j] += int(row[k])
    counts = []
    for (phase, label, r, f), (n, t10, t20, t100) in bins.items():
        assert n >= t10 >= t20 >= t100 >= 0
        counts.append(
            dict(
                phase=phase,
                rate=r,
                label=label,
                file=f,
                n=n,
                within_10ms=n - t10,
                over10_to20ms=t10 - t20,
                over20_to100ms=t20 - t100,
                over100ms=t100,
                over_10ms_pct=t10 * 100 / n,
                over_20ms_pct=t20 * 100 / n,
                over_100ms_pct=t100 * 100 / n,
            )
        )
    write(root / "limits.csv", counts)
    normal = [
        next(
            x
            for x in counts
            if x["phase"] == "normal" and x["label"] == label and x["file"] == "trades"
        )
        for label in [BASE, S4, FINAL]
    ]
    n = normal[0]["n"]
    assert all(x["n"] == n for x in normal)
    fig = page(
        "17    成交延迟分布",
        f"同样 {n / 10000:g} 万条成交，多少能在 10 毫秒内写完？",
        "每秒 10 万条行情  ·  各版本合并 3 轮 × 15 秒内的实际成交数  ·  从计划发送到对应 Parquet 批写回调",
        "上图是每档占比，下表是实际条数。10 ms 只规定何时申请交批，后面仍要排队和写入。批写回调不代表已安全写入物理磁盘。",
    )
    names = ["V9", "编码＋4 批", "再加 10 ms"]
    ax = fig.add_axes([0.154, 0.52, 0.773, 0.207])
    ax.set_yticks(range(3), names)
    ax.set_ylim(2.57, -0.56)
    ax.set_xticks(range(0, 101, 20), [f"{x}%" for x in range(0, 101, 20)])
    ax.set_xlim(0, 100)
    ax.grid(axis="x", color=LINE)
    groups = [
        ("within_10ms", "≤ 10 ms", TEAL),
        ("over10_to20ms", "10 到 20 ms", BLUE),
        ("over20_to100ms", "20 到 100 ms", SLATE),
        ("over100ms", "> 100 ms", GOLD),
    ]
    for i, x in enumerate(normal):
        start = 0
        for field, txt, color in groups:
            width = x[field] * 100 / n
            ax.barh(i, width, left=start, height=0.6, color=color)
            if width >= 7:
                ax.text(
                    start + width / 2,
                    i,
                    f"{width:.2f}%",
                    ha="center",
                    va="center",
                    color="white",
                    fontsize=11,
                )
            start += width
        y = 0.305 - i * 0.068
        fig.add_artist(
            Rectangle(
                (0.075, y),
                0.85,
                0.065,
                facecolor=TINT if i % 2 == 0 else "white",
                edgecolor="none",
                transform=fig.transFigure,
            )
        )
        fig.text(0.09, y + 0.022, names[i], size=12)
        for k, (field, txt, color) in enumerate(groups):
            fig.text(0.342 + 0.163 * k, y + 0.022, f"{x[field]:,}", size=12, color=color, ha="center")
            if not i:
                fig.text(0.342 + 0.163 * k, 0.393, "■  " + txt, color=color, ha="center", size=11.5)
    fig.text(0.09, 0.393, "版本", size=11.5)
    finish(root, fig, "17_trades")


def resources(root, data):
    from next_plan import FINAL

    fig = page(
        "18    线程 CPU",
        "后台省下的 CPU，整个 Writer 也省下来了吗？",
        "125 万条/秒  ·  15 秒交替复验 4 对，60 秒持续验证 2 对  ·  每对内上下两行分别是 V9 和组合版  ·  100% 表示一个逻辑 CPU",
        "前台消费记录并组批，空闲时自旋，等待交接位置时可能阻塞。后台负责写入。两者相加是运行时间占比之和，无法区分有效计算和自旋。",
    )
    ax = fig.add_axes([0.177, 0.165, 0.715, 0.566])
    ax.set_xlim(0, 200)
    ax.set_ylim(16.34, -0.74)
    ax.set_xticks([0, 50, 100, 150, 200], ["0", "50%", "100%", "150%", "200%"])
    ax.grid(axis="x", color=LINE)
    ticks = []
    names = []
    for i in range(6):
        for k, key in enumerate([BASE, FINAL]):
            sample = next(
                x
                for x in data
                if x["phase"] == ("high" if i < 4 else "steady" if i == 4 else "recheck")
                and x["index"] == (i + 1 if i < 4 else 1)
                and x["label"] == key
            )
            y = 2.9 * i + k
            ticks.append(y)
            names.append(
                (f"第 {i + 1} 对" if i < 4 else "长测" if i == 4 else "补测")
                + ("    V9" if not k else "    组合版")
            )
            x = 0
            for metric, color in [("writer_cpu", SLATE), ("bg_cpu", TEAL)]:
                v = sample[metric]
                ax.barh(y, v, left=x, height=0.8, color=color)
                ax.text(x + v / 2, y, f"{v:.1f}%", ha="center", va="center", color="white", size=11)
                x += v
            ax.text(x + 2, y, f"{x:.1f}%", va="center", size=11, color=N)
    ax.set_yticks(ticks, names)
    fig.text(0.18, 0.76, "■  前台 Writer", color=SLATE, size=12)
    fig.text(0.32, 0.76, "■  后台写文件", color=TEAL, size=12)
    fig.text(0.49, 0.76, "右侧数字为两者之和", color=N, size=11)
    finish(root, fig, "18_cpu")


def pairs(root, data):
    from next_audit import write
    from next_plan import FINAL

    pairs = []
    export = []
    for index in range(6):
        name = "补测" if index == 5 else "长测" if index == 4 else f"第 {index + 1} 对"
        pair = []
        for key in [BASE, FINAL]:
            entry = next(
                x
                for x in data
                if x["phase"] == ("recheck" if index == 5 else "steady" if index == 4 else "high")
                and x["index"] == (1 if index >= 4 else index + 1)
                and x["label"] == key
            )
            ts = collect(root / "trials" / entry["name"] / "series.csv")
            spikes = [float(z["market_p999_us"]) for z in ts]
            export.append(
                dict(
                    name=entry["name"],
                    pair=name,
                    seconds=entry["seconds"],
                    market_p999_us=entry["market_p999_us"],
                    over_1ms=entry["over_1ms"],
                    record_blocks=entry["record_blocks"],
                    feed_blocks=entry["feed_blocks"],
                    window_n=len(ts),
                    window_median_us=median(spikes),
                    window_worst_us=max(spikes),
                    windows_over100us=sum(z > 100 for z in spikes),
                    windows_over1ms=sum(z > 1000 for z in spikes),
                    peak_window_ms=int(ts[spikes.index(max(spikes))]["start_ms"]),
                    worst_sending_late_us=entry["late_max_us"],
                )
            )
            pair.append(entry)
        pairs.append((name, pair))
    write(root / "spikes.csv", export)
    fig = page(
        "19    配对复验",
        "后台写得更快时，订单簿也能更及时地更新吗？",
        "125 万条/秒  ·  前四对各测 15 秒，后两对各测 60 秒  ·  左边数字为 V9，右边为组合版  ·  绿色表示下降，橙色表示上升",
        "每一行来自两次独立运行，箭头表示改动方向。批写按批计，Add 与行情按记录计。后两行样本量更大，超 1 ms 条数仅适合同一行内比较。",
    )
    columns = [
        (0.215, "批写平均时间", "每批 WriteTable  (µs)", "write_mean_us", 1),
        (0.415, "前台处理 P99", "更新 → Writer Add  (µs)", "writer_p99_us", 1),
        (0.625, "行情更新 P99.9", "Feed 接收 → 更新  (µs)", "market_p999_us", 1),
        (0.85, "慢行情数量", "接收 → 更新超过 1 ms  (条)", "over_1ms", 1),
    ]
    fig.add_artist(
        Rectangle(
            (0.035, 0.66), 0.93, 0.115, facecolor=N, edgecolor="none", transform=fig.transFigure
        )
    )
    for x, a, b, _, _ in columns:
        fig.text(x, 0.725, a, ha="center", color="white", size=12)
        fig.text(x, 0.68, b, ha="center", color="#d5e5ec", size=10.5)
    for i, (name, group) in enumerate(pairs):
        y = 0.576 - i * 0.085
        fig.add_artist(
            Rectangle(
                (0.035, y),
                0.93,
                0.083,
                facecolor="#deeeea" if i >= 4 else TINT if not i % 2 else "white",
                edgecolor="none",
                transform=fig.transFigure,
            )
        )
        fig.text(0.05, y + 0.032, name, size=11.5)
        for x, a, b, key, _ in columns:
            p, q = (t[key] for t in group)
            txt = f"{p:,}  →  {q:,}" if key == "over_1ms" else f"{p:,.2f}  →  {q:,.2f}"
            fig.text(
                x,
                y + 0.032,
                txt,
                ha="center",
                size=11.5,
                color=TEAL if q < p else GOLD if q > p else SLATE,
            )
    finish(root, fig, "19_pairs")
