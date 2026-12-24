"""编码与压缩对照图。图中的耗时、占比和字节数各有独立的计量边界。"""

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.lines import Line2D
from matplotlib.patches import Rectangle
from matplotlib.patheffects import withStroke
from matplotlib.ticker import MaxNLocator
from stage_report import GREEN, INK, LINE, MUTED, ORANGE, PALE, font

BLUE, PURPLE = "#3265A0", "#86549E"
ARM = {"A": BLUE, "B": GREEN}
CODECS = {"default": "ZSTD 默认", "fast": "ZSTD 快速", "snappy": "Snappy", "none": "不压缩"}
VERSIONS = {
    "V3": "全部列使用字典",
    "V4": "四列改为 PLAIN",
    "V5": "V4 的 seq、event_ns 改为 Delta",
    "V6": "V5 的 recv_ns 也改为 Delta",
    "V7": "仅 price 改为 PLAIN",
    "V8": "仅 price 改为字节流拆分",
    "V9": "V6 的 price 改为字节流拆分",
    "V10": "V6 的 price 改为 PLAIN",
}
W = 1080


def configure():
    plt.rcParams.update({"font.family": font(), "axes.unicode_minus": False, "text.color": INK})


def num(v):
    if v == 0:
        return "0"
    if 0 < abs(v) < 0.1:
        return f"{v:.3g}"
    return f"{v:,.2f}" if abs(v) < 1000 else f"{v:,.1f}"


class Chart:
    """使用印刷点统一控制中文图、表头和脚注的位置。"""

    def __init__(self, h, topic, tag, title, note):
        self.h = h
        self.fig = plt.figure(figsize=(W / 72, h / 72))
        self.rect(30, 18, 4, 14, GREEN)
        self.text(44, 25, "QBOOK    /    WRITER    /    " + topic, 10, GREEN, bold=True)
        self.text(1050, 25, tag, 10, MUTED, "right")
        self.text(30, 60, title, 22, bold=True)
        self.text(31, 91, note, 11.5, MUTED)

    def text(self, x, y, s, size=11, color=INK, ha="left", bold=False):
        self.fig.text(
            x / W,
            1 - y / self.h,
            s,
            size=size,
            color=color,
            ha=ha,
            va="center",
            path_effects=[withStroke(linewidth=0.025 * size, foreground=color)] if bold else [],
        )

    def rect(self, x, y, w, h, color):
        self.fig.add_artist(
            Rectangle(
                (x / W, 1 - (y + h) / self.h),
                w / W,
                h / self.h,
                lw=0,
                facecolor=color,
                transform=self.fig.transFigure,
                zorder=-2,
            )
        )

    def axes(self, x, y, w, h):
        ax = self.fig.add_axes([x / W, 1 - (y + h) / self.h, w / W, h / self.h])
        ax.spines[:].set_visible(False)
        ax.grid(color=LINE, lw=0.6, axis="y")
        ax.set_axisbelow(True)
        ax.tick_params(length=0, pad=5, colors=MUTED, labelsize=9)
        return ax

    def header(self, labels, y=113):
        self.rect(30, y, 1020, 31, PALE)
        for x, s, *anchor in labels:
            self.text(x, y + 15, s, 10.8, MUTED, anchor[0] if anchor else "right", True)

    def save(self, root, name, *notes):
        y = self.h - 20 - 17 * (len(notes) - 1)
        self.rect(30, y - 17, 1020, 0.8, LINE)
        for i, note in enumerate(notes):
            self.text(31, y + i * 17, note, 10.1, MUTED)
        path = root / f"{name}.png"
        self.fig.savefig(path, dpi=144)
        plt.close(self.fig)
        return path


def sweep(root, rows, compression):
    """固定压缩方法比较编码，或在同一编码下更换压缩方法。"""
    if compression:
        multi = {r["variant"] for r in rows if r["codec"] != "default"}
        rows = [r for r in rows if r["variant"] in multi]
        topic, title = "压缩方式", "固定列编码，比较压缩速度与写出量"
        note = "各版本分别与自己的默认 ZSTD 比较。条形表示每批实际经过的时间，细线覆盖各轮均值的最小值到最大值。"
        footer = "不压缩仍要完成列编码、页头组织与文件写入。CPU 列为本线程在 WriteTable 内的平均用时。"
    else:
        rows = [r for r in rows if r["codec"] == "default"]
        topic, title = "列编码", "固定默认 ZSTD，比较各版本写一批订单的耗时"
        note = "条形表示每批实际经过的时间，细线覆盖各轮均值的最小值到最大值。变化率以 V3 为基准，负值表示用时减少。"
        footer = "V4 的四列为 seq、event_ns、recv_ns 和 order_id。Delta 编码相邻值之差，字节流拆分把同一字节位置的数据排在一起。"
    base = {r["variant"]: r for r in rows if r["codec"] == "default"}
    size = rows[0]["batches"]
    repeats = " 或 ".join(str(n) for n in sorted({r["reps"] for r in rows}))
    chart = Chart(
        211 + 43 * len(rows),
        topic,
        f"采集回放    /    文件输出    /    每组 {repeats} 轮    /    每轮 {size:,} 批    /    每批 1,024 行",
        title,
        note,
    )
    chart.header(
        [
            (40, "版本", "left"),
            (88, "压缩方式" if compression else "列编码变动", "left"),
            (302, "每批平均耗时", "left"),
            (625, "均值 / µs"),
            (715, "均值变化"),
            (822, "P99 / µs"),
            (927, "CPU / µs"),
            (1039, "字节 / 行"),
        ]
    )
    scale = 226 / max(r["high_us"] for r in rows)
    for i, r in enumerate(rows):
        version, codec = r["variant"], r["codec"]
        ref = base[version if compression else "V3"]
        color = BLUE if r is ref else GREEN
        y = 165 + 43 * i
        chart.text(40, y, version, 12, color, bold=True)
        chart.text(88, y, CODECS[codec] if compression else VERSIONS[version], 11)
        chart.rect(302, y - 8, scale * r["mean_us"], 11, color)
        lo, hi = [302 + scale * r[key] for key in ("low_us", "high_us")]
        chart.rect(lo, y + 8, hi - lo, 1, MUTED)
        for x in (lo, hi):
            chart.rect(x - 0.5, y + 5.5, 1, 6, MUTED)
        delta = r["mean_us"] / ref["mean_us"] - 1
        chart.text(625, y, num(r["mean_us"]), 12, color, "right", True)
        chart.text(715, y, "基准" if r is ref else f"{delta:+.1%}", 11.5, color, "right")
        for x, key in [(822, "p99_us"), (927, "cpu_us"), (1039, "bytes_row")]:
            chart.text(x, y, num(r[key]), 11.5, INK, "right")
        chart.rect(30, y + 21, 1020, 0.6, LINE)
    return chart.save(
        root,
        "compression" if compression else "encoding",
        footer,
        "各项先按轮统计，再取各轮中位数。字节 / 行只计测量批次写出量，整文件大小见成本图。计时不含预热、Close 和读回。",
    )


def controls(root, rows):
    groups = {(r["variant"], r["codec"], r["input"], r["sink"]): r for r in rows}
    pairs = [(r["variant"], r["codec"]) for r in rows if r["sink"] == "file" and r["input"] == "captured"]
    if all(k[2:] == ("captured", "file") for k in groups):
        return None
    chart = Chart(
        210 + 32 * len(pairs),
        "对照条件",
        "WriteTable    /    每批 1,024 行    /    各轮均值的中位数",
        "改变输出目标或输入分布，耗时差距还有多大？",
        "采集回放来自同一份服务输出。扰动输入改变时间间隔、订单编号与价格分布，用于观察编码对数据规律的依赖。",
    )
    columns = [
        ("captured", "file", "采集 · 文件"),
        ("captured", "memory", "采集 · 内存"),
        ("stress", "file", "扰动 · 文件"),
        ("stress", "memory", "扰动 · 内存"),
    ]
    chart.header(
        [(40, "版本", "left"), (93, "压缩", "left")]
        + [(240 + 204 * j, s + "   µs / 批", "left") for j, (_, _, s) in enumerate(columns)]
    )
    scale = 114 / max(r["mean_us"] for r in rows)
    for i, (ver, codec) in enumerate(pairs):
        y = 160 + 32 * i
        chart.text(40, y, ver, 11.3, bold=True)
        chart.text(93, y, CODECS[codec], 11.3)
        for j, (source, sink, _) in enumerate(columns):
            row = groups.get((ver, codec, source, sink))
            x = 240 + 204 * j
            if row:
                chart.rect(x, y - 5, scale * row["mean_us"], 10, BLUE if j < 2 else GREEN)
            chart.text(x + 182, y, num(row["mean_us"]) if row else "—", 11, INK if row else MUTED, "right")
        chart.rect(30, y + 16, 1020, 0.6, LINE)
    return chart.save(
        root,
        "controls",
        "四列共用从零开始的线性尺度。内存组写入预先分配的 Arrow 缓冲区，文件组走文件输出路径，两者的差值还会受缓存与调度影响。",
        "横线表示未测该组合。采集与扰动组的预热、测量批次数分别列在工作簿中，跨分布结果仅作敏感性检查。",
    )


def tradeoff(root, rows):
    chart = Chart(
        578,
        "CPU 与文件大小",
        "采集回放    /    文件输出    /    每批 1,024 行",
        "每批消耗多少 CPU 时间，最后生成多大的文件？",
        "越靠左，写一批所用的线程 CPU 时间越短。越靠下，关闭后的 orders.parquet 越小。虚线交点是 V3 配合默认 ZSTD 的结果。",
    )
    ax = chart.axes(87, 155, 930, 308)
    ax.grid(color=LINE, lw=0.6, axis="x")
    colors = dict(zip(CODECS, [BLUE, GREEN, ORANGE, PURPLE]))
    symbols = dict(zip(CODECS, ["o", "D", "s", "^"]))
    for i, (codec, name) in enumerate(CODECS.items()):
        chart.text(36 + 176 * i, 121, name, 11.5, colors[codec], bold=True)
        chart.fig.add_artist(
            Line2D(
                [(25 + 176 * i) / W],
                [1 - 121 / chart.h],
                marker=symbols[codec],
                color=colors[codec],
                markersize=7,
            )
        )
    chart.text(1017, 121, "标注为列编码版本", 10.5, MUTED, "right")
    points = [(r["cpu_us"], r["total_bytes"] / 2**20) for r in rows]
    for r, (x, y) in zip(rows, points):
        c = r["codec"]
        if (r["variant"], c) == ("V3", "default"):
            ax.axhline(y, ls="--", color=MUTED, lw=0.9)
            ax.axvline(x, ls="--", color=MUTED, lw=0.9)
        ax.scatter(x, y, s=74, marker=symbols[c], color=colors[c], edgecolor="white", lw=1, zorder=4)
    ax.margins(x=0.075, y=0.15)
    ax.set_xlabel("线程 CPU 均值（µs / 批）", labelpad=9)
    ax.set_ylabel("完整文件大小（MiB）", labelpad=12)
    # 点簇中先避开所有标记，再沿邻近方向找可放置版本号的空位。
    positions = ax.transLimits.transform(points) * [930, 308]
    placed = []
    for i, (r, p, xy) in enumerate(zip(rows, positions, points, strict=True)):
        others = np.delete(positions, i, axis=0) - p
        for distance in range(23, 350, 9):
            found = False
            for angle in -np.arange(16) * np.pi / 8:
                dx, dy = distance * np.cos(angle), distance * np.sin(angle)
                x, y = p + (dx, dy)
                # 引线从点簇外侧引出，避免穿过另一个相邻版本的标记。
                vector = np.array([dx, dy])
                t = np.clip(others @ vector / distance**2, 0, 1)
                if np.any((t > 0) & (np.linalg.norm(others - t[:, None] * vector, axis=1) < 6)):
                    continue
                if (
                    16 < x < 914
                    and 9 < y < 299
                    and all(abs(x - a) > 21 or abs(y - b) > 15 for a, b in positions)
                    and all(abs(x - a) > 29 or abs(y - b) > 18 for a, b in placed)
                ):
                    found = True
                    break
            if found:
                break
        if not found:
            raise ValueError("成本图标注过密")
        placed.append((x, y))
        color = colors[r["codec"]]
        ax.annotate(
            r["variant"],
            xy,
            xytext=(dx, dy),
            textcoords="offset points",
            va="center",
            ha="center",
            color=color,
            size=10,
            zorder=5,
            bbox={"boxstyle": "round,pad=0.12", "lw": 0, "fc": "white", "alpha": 0.9},
            arrowprops={"arrowstyle": "-", "color": color, "lw": 0.7, "shrinkB": 4},
        )
    return chart.save(
        root,
        "tradeoff",
        "各点取各轮中位数。CPU 时间只覆盖测量批次的 WriteTable，不含打开、预热、关闭与读回。文件大小包含预热行组、文件头和页脚。",
        "两轴均使用线性刻度。1 MiB = 1,048,576 字节。完整数值和相对基准的变化可在工作簿的“回放汇总”中查看。",
    )


def replay_charts(root, rows):
    main = [r for r in rows if r["input"] == "captured" and r["sink"] == "file"]
    charts = {
        "列编码图": sweep(root, main, False),
        "压缩图": sweep(root, main, True),
        "成本图": tradeoff(root, main),
    }
    if path := controls(root, rows):
        charts["条件对照图"] = path
    return charts


def arm_name(r):
    return f"{r['arm']}    {r['variant']} · {CODECS[r['codec']]}"


def legend(rows):
    names = list(dict.fromkeys(arm_name(r) for r in rows))
    return "    /    ".join(names) if len(names) == 2 else "各轮方案详见服务逐轮表"


def rate_name(rate):
    return f"{rate / 1e4:g} 万条 / 秒"


def status(r):
    if not r["send_ok"]:
        return "发送"
    return "" if r["rate_ok"] else "处理"


def rates(root, rows):
    # 高目标下即使整窗平均速率合格，最后一刻仍可能有大量计划事件未完成。
    highest = max(r["rate"] for r in rows)
    last = max(
        (r for r in rows if r["rate"] == highest and r["rate_ok"]),
        key=lambda r: r["unfinished_added"],
        default=None,
    )
    note = "各轮速率与偏离目标的秒数见工作簿的“速率与尾窗”。"
    if last is not None:
        pending = last["unfinished_added"]
        before = last["unfinished_book"]
        note = (
            f"在目标 {rate_name(highest)} 且通过检查的轮次中，第 {last['pair']} 对 {last['arm']} 窗尾待 Add 最多。"
            f"共 {pending:,} 条，其中 {before:,} 条尚未更新，{pending - before:,} 条已更新、尚未 Add。"
        )
    chart = Chart(
        261 + 32 * len(rows),
        "目标与实际速率",
        legend(rows) + "    /    每秒平均值取整显示",
        "各阶段每秒处理多少条，测量结束时还剩多少条？",
        "左侧按实际完成时间统计每秒平均条数。右侧是截至正式窗末应处理的累计行情数减去各阶段累计完成量，含积压和在途记录。",
    )
    chart.text(35, 121, "目标与配对", 10.5, MUTED)
    chart.text(393, 121, "正式窗内平均速度（条 / 秒）", 10.5, BLUE, "center", True)
    chart.text(827, 121, "窗尾按计划尚未完成（条）", 10.5, GREEN, "center", True)
    columns = [
        (101, "目标"),
        (160, "组别"),
        (260, "发送"),
        (358, "接收"),
        (456, "更新"),
        (554, "Add"),
        (652, "批写"),
        (754, "待更新"),
        (841, "待 Add"),
        (928, "待批写"),
        (1039, "速率检查"),
    ]
    chart.header(columns, 134)
    for i, r in enumerate(rows):
        y = 181 + i * 32
        if r["pair"] % 2:
            chart.rect(30, y - 16, 1020, 32, "#F5F8FB")
        chart.text(101, y, f"{r['rate'] / 1e4:g} 万", 11, INK, "right")
        chart.text(160, y, f"{r['pair']} · {r['arm']}", 11, ARM[r["arm"]], "right", True)
        for (x, _), k in zip(
            columns[2:-1],
            [
                "sent_s",
                "received_s",
                "book_s",
                "added_s",
                "written_s",
                "unfinished_book",
                "unfinished_added",
                "unfinished_written",
            ],
            strict=True,
        ):
            emphasize = r is last and k == "unfinished_added"
            if emphasize:
                chart.rect(x - 77, y - 12, 85, 24, "#FFE9D4")
            color = ORANGE if emphasize else BLUE if k.endswith("_s") else GREEN
            chart.text(x, y, f"{r[k]:,.0f}", 11.3, color, "right", emphasize)
        issue = status(r)
        chart.text(
            1039, y, issue + "未过" if issue else "通过", 11, ORANGE if issue else GREEN, "right", True
        )
    return chart.save(
        root,
        "rates",
        "发送检查要求每秒发送量偏差不超过 1%，首尾两秒迟到中位数的增量不超过 1 ms。处理检查要求整窗接收、更新与 Add 的平均速度偏差均不超过 1%。",
        "只有发送和处理检查都满足才记为通过。批写按对应批次的成功回调计数，未纳入速率检查。窗尾尚未完成的工作仍可在后续阶段完成。",
        note,
    )


def service_table(root, data, kind):
    latency = kind == "latency"
    if latency:
        topic, title = "服务延迟", "从接收、更新到批写返回，各段尾部延迟是多少？"
        heads = [
            ("market_p99_us", "Book  P99"),
            ("market_p999_us", "Book  P99.9"),
            ("writer_p99_us", "Writer  P99"),
            ("writer_p999_us", "Writer  P99.9"),
            ("batch_p999_us", "批写  P99.9"),
            ("send_book_p999_us", "发送至更新 P99.9"),
            ("scheduled_book_p999_us", "计划至更新 P99.9"),
        ]
        note = "Book 从接收计到订单簿更新。Writer 从更新计到 Add 返回。批写从更新计到对应批次写完。右两列分别从实际发送和计划发送时刻计到更新。"
        footer = "单位为微秒（µs）。每列单独从零开始画条形。P99.9 表示 99.9% 的样本在该时间内完成。不同区间的分位数不能相加。"
    else:
        topic, title = "积压与资源", "积压出现时，Book 受阻多久，Writer 使用多少 CPU？"
        heads = [
            ("peak_feed_pending_exact", "待更新峰值 / 条"),
            ("peak_unadded_exact", "待 Add 峰值 / 条"),
            ("record_block_ms", "Book 受阻 / ms"),
            ("drain_pct", "Drain 占时 / %"),
            ("bg_cpu", "后台 CPU / %"),
            ("writer_total_cpu", "Writer 总 CPU / %"),
        ]
        note = "按逐笔时间戳取峰值。待更新为接收量减 Book 完成量，待 Add 为 Book 完成量减 Add 完成量。差值包含在途记录，不能直接当作队列长度。"
        footer = "Book 受阻指推入 RecordQueue 重试的时间。Drain 占时按正式窗裁切。Writer 总 CPU 合并前后台，单个逻辑核满载记作 100%。每列单独从零起画。"
    rates = sorted({r["rate"] for r in data})
    n_ok = sum(r["send_ok"] and r["rate_ok"] for r in data)
    chart = Chart(
        226 + 36 * len(data) + 39 * len(rates),
        topic,
        f"完整服务    /    发送与速率均通过 {n_ok} / {len(data)} 轮",
        title,
        note,
    )
    width = 861 / len(heads)
    chart.header(
        [(40, "配对", "left"), (92, "方案", "left")]
        + [(1040 - width * (len(heads) - 1 - i), s) for i, (_, s) in enumerate(heads)]
    )
    y = 144
    for rate in rates:
        cohort = [r for r in data if r["rate"] == rate]
        chart.text(
            40,
            y + 19,
            f"目标 {rate_name(rate)}    /    正式窗 {cohort[0]['n'] / rate:g} 秒",
            11.5,
            bold=True,
        )
        for x, sample in [(420, cohort[0]), (698, cohort[1])]:
            chart.text(x, y + 19, arm_name(sample), 11.5, ARM[sample["arm"]], bold=True)
        y += 39
        for r in cohort:
            color = ARM[r["arm"]]
            if r["pair"] % 2:
                chart.rect(30, y, 1020, 36, "#F5F8FB")
            flag = f"  {status(r)}未过" if status(r) else ""
            chart.text(40, y + 17, f"{r['pair']} · {r['order']}", 10.3, MUTED)
            chart.text(92, y + 17, r["arm"], 12.5, color, bold=True)
            chart.text(111, y + 17, flag, 10.5, ORANGE, bold=True)
            for i, (key, _) in enumerate(heads):
                x = 1040 - width * (len(heads) - 1 - i)
                maximum = max(t[key] for t in data)
                value = r[key]
                if maximum:
                    chart.rect(x - width + 17, y + 27, (width - 17) * value / maximum, 4, color)
                chart.text(
                    x,
                    y + 13,
                    f"{value:,}" if key.startswith("peak_") else num(value),
                    11.2,
                    color,
                    "right",
                    True,
                )
            y += 36
    return chart.save(
        root,
        kind,
        footer,
        "配对栏的 AB 或 BA 表示实际运行顺序。橙色标注未通过的检查，先看发送，再看处理。未通过的轮次仅用于诊断。",
    )


def handoff(root, rows):
    chart = Chart(
        243 + 33 * len(rows),
        "批次交接",
        legend(rows) + "    /    交接等待按正式窗边界裁切",
        "前台进入 Drain 时，后台还在写上一批订单吗？",
        "前台交出新批次前要等后台空闲。把 Drain 时间与上一批 orders 的 WriteTable 时间对齐，就能量出两者重合的部分。",
    )
    pieces = [
        ("与上一批订单写入重合", GREEN),
        ("上一批为订单，其余 Drain 时间", BLUE),
        ("上一批是其他文件", "#A3B1C3"),
    ]
    for x, (label, color) in zip([34, 260, 554], pieces):
        chart.rect(x, 118, 17, 9, color)
        chart.text(x + 25, 122, label, 10.7, MUTED)
    chart.header(
        [
            (40, "目标 / 秒", "left"),
            (120, "配对", "left"),
            (192, "Drain 占正式窗的比例", "left"),
            (641, "合计 / %"),
            (738, "重合 / ms"),
            (822, "合计 / ms"),
            (928, "P99 / µs"),
            (1040, "P99.9 / µs"),
        ],
        y=145,
    )
    peak = max(r["drain_pct"] for r in rows) or 1
    for i, r in enumerate(rows):
        y = 192 + i * 33
        chart.text(40, y, f"{r['rate'] / 1e4:g} 万")
        flag = " *" if status(r) else ""
        chart.text(
            120, y, f"{r['pair']} · {r['arm']}{flag}", 11.5, ORANGE if flag else ARM[r["arm"]], bold=True
        )
        x = 192
        total, orders, overlap = r["drain_ms"], r["drain_orders_ms"], r["overlap_orders_ms"]
        for (_, color), value in zip(pieces, [overlap, orders - overlap, total - orders]):
            width = (value / total if total else 0) * r["drain_pct"] * 370 / peak
            chart.rect(x, y - 6, width, 12, color)
            x += width
        for x, key in [
            (641, "drain_pct"),
            (738, "overlap_orders_ms"),
            (822, "drain_ms"),
            (928, "drain_p99_us"),
            (1040, "drain_p999_us"),
        ]:
            chart.text(
                x, y, "—" if r[key] is None else num(r[key]), 11.2, GREEN if x == 738 else INK, "right"
            )
        chart.rect(30, y + 16, 1020, 0.6, LINE)
    return chart.save(
        root,
        "handoff",
        "条形从零起，长度按正式窗占比缩放。重合时间只表示两段计时同时发生。未重合的部分也可能包含调度或唤醒开销。",
        "P99 与 P99.9 按窗内开始的完整 Drain 调用统计，样本不足时用横线标出。星号 * 表示该轮发送或速率未通过，配置和检查详情见服务逐轮表。",
    )


def timeline(root, rate, rows, series):
    pairs = sorted({r["pair"] for r in rows})
    metrics = [
        ("market_p999_us", "Book P99.9", "µs"),
        ("writer_p999_us", "Writer P99.9", "µs"),
        ("end_feed_pending", "尚未更新", "条"),
        ("end_unadded", "尚未 Add", "条"),
        ("end_unwritten", "尚未批写", "条"),
        ("record_block_ms", "Book 受阻", "ms"),
        ("drain_ms", "交接 Drain", "ms"),
    ]
    seconds = int(rows[0]["n"] / rate)
    chart = Chart(
        234 + 103 * len(metrics),
        "时间序列",
        f"目标 {rate_name(rate)}    /    每点 100 ms    /    横轴为正式窗起点后的秒数",
        "相同目标速率下，按正式窗起点对齐各轮的延迟与积压",
        "每列是一对先后运行的实验，同一行共用纵轴。延迟按计划发送序号分窗，积压取实际段末值，受阻和 Drain 仅计落入该段的时长。",
    )
    for i, r in enumerate(rows[:2]):
        x = 31 + i * 265
        if r["arm"] == "A":
            chart.rect(x, 119, 22, 3, ARM["A"])
        else:
            for offset in (0, 9, 18):
                chart.rect(x + offset, 119, 6, 3, ARM["B"])
        chart.text(x + 32, 120, arm_name(r), 11, ARM[r["arm"]], bold=True)
    chart.text(1049, 120, "橙色标注未通过检查的轮次与检查项", 10, MUTED, "right")
    width = 904 / len(pairs)
    for j, (key, label, unit) in enumerate(metrics):
        y = 171 + 103 * j
        chart.text(31, y + 29, label, 11.2, bold=True)
        values = [s[key] for r in rows for s in series[r["name"]]]
        highest = max(values)
        ymax = max(1, highest * 1.04)
        ticks = [t for t in MaxNLocator(3, integer=unit == "条").tick_values(0, ymax) if 0 <= t <= ymax]
        log_axis = unit == "µs" and min(values) > 0 and highest / min(values) > 100
        if log_axis:
            low = int(np.floor(np.log10(min(values))))
            high = int(np.ceil(np.log10(highest)))
            ticks = 10.0 ** np.arange(low, high + 1, max(1, int(np.ceil((high - low) / 3))))
        chart.text(31, y + 47, unit + (" · 对数" if log_axis else ""), 10, MUTED)
        for i, pair in enumerate(pairs):
            ab = [r for r in rows if r["pair"] == pair]
            x = 146 + i * width
            if j == 0:
                flag = "".join(f"   ·   {r['arm']} {status(r)}未过" for r in ab if status(r))
                chart.text(
                    x + (width - 15) / 2,
                    151,
                    f"第 {pair} 对   {' → '.join(ab[0]['order'])}{flag}",
                    10.2 if flag else 11,
                    ORANGE if flag else INK,
                    "center",
                    True,
                )
            ax = chart.axes(x, y, width - 15, 75)
            ax.set_xlim(0, seconds)
            if log_axis:
                ax.set_yscale("log")
                ax.set_ylim(10.0**low, 10.0**high)
                ax.minorticks_off()
            else:
                ax.set_ylim(-ymax * 0.025, ymax)
            ax.set_xticks(np.linspace(0, seconds, 4 if seconds % 3 == 0 else 5))
            ax.set_yticks(ticks, [f"{t / 1e3:g}k" if t >= 1e3 else f"{t:g}" for t in ticks])
            ax.tick_params(labelleft=i == 0, labelbottom=j + 1 == len(metrics))
            ax.grid(axis="x", color=LINE, lw=0.4)
            for r in ab:
                s = series[r["name"]]
                ax.plot(
                    [(w["start_ms"] + 100) / 1000 for w in s],
                    [w[key] for w in s],
                    color=ARM[r["arm"]],
                    lw=1.3,
                    alpha=0.9,
                    ls="-" if r["arm"] == "A" else "--",
                    marker="o",
                    markersize=2.7,
                    markevery=[-1],
                    clip_on=False,
                )
    return chart.save(
        root,
        f"series-{rate}",
        "实线为 A，虚线为 B。尚未更新从接收量起算，尚未 Add 和尚未批写从更新量起算，均含在途事件。标为对数的纵轴按倍数读，k 表示千。",
        "这里对齐的是测量进度，不能把不同轮次同一秒的尖峰解释成同一次外部扰动。工作簿“时序”保留每个窗口的数值。",
    )


def service_charts(root, rows, series):
    charts = {
        "速率图": rates(root, rows),
        "服务延迟图": service_table(root, rows, "latency"),
        "积压图": service_table(root, rows, "pressure"),
        "批次交接图": handoff(root, rows),
    }
    for rate in sorted({r["rate"] for r in rows}):
        cohort = [r for r in rows if r["rate"] == rate]
        charts[f"时序图{rate / 1e4:g}万"] = timeline(root, rate, cohort, series)
    return charts
