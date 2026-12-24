"""从 Writer 实验汇总 CSV 重绘每批 WriteTable 耗时图和 Excel。"""

import argparse
import csv
import os
from math import ceil, isclose, isfinite
from pathlib import Path
from unicodedata import east_asian_width

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import xlsxwriter
from matplotlib import font_manager
from matplotlib.patches import Rectangle
from matplotlib.patheffects import withStroke

INK, MUTED, LINE, PALE = "#142F48", "#4C6579", "#D8E3EB", "#EFF5F8"
GREEN, ORANGE = "#00796E", "#BC471D"
GROUPS = {"history": "历史测量", "base": "本次对照", "probe": "本次分段计时"}


FIELDS = {
    "seq": "序列号",
    "order_id": "订单编号",
    "price": "价格",
    "qty": "订单数量",
    "new_qty": "修改后数量",
    "event_ns": "交易所事件时间",
    "recv_ns": "本机接收时间",
    "instrument_id": "品种编号",
    "side": "买卖方向",
    "type": "订单类型",
    "action": "订单操作",
}
PARTS = {
    "prep_us": ("列准备与编码", "#3668A0"),
    "codec_us": ("压缩器管理", "#9A64A6"),
    "compress_us": ("ZSTD 压缩", GREEN),
    "other_us": ("组织与收尾", "#8D9EB1"),
    "write_us": ("write 调用", "#DA753B"),
}
EXTRA = {
    "bytes": "写入字节数",
    "input_bytes": "ZSTD 输入字节数",
    "first_us": "字典页压缩",
    "second_us": "数据页压缩",
}
BOUNDARY = "从本列开始创建压缩器计到下一列开始创建压缩器，末列计到 WriteTable 返回。含列间交接，不含首列开始前的工作。"


def font():
    file = Path(
        os.environ.get(
            "QW_FONT",
            Path(os.environ.get("QW_SCRATCH", ".")) / "NotoSansCJKsc-Regular.otf",
        )
    )
    if file.is_file():
        font_manager.fontManager.addfont(file)
        return font_manager.FontProperties(fname=file).get_name()
    for name in (
        "Noto Sans CJK SC",
        "Microsoft YaHei",
        "Source Han Sans SC",
        "WenQuanYi Zen Hei",
    ):
        if name in font_manager.get_font_names():
            return name
    raise RuntimeError(
        "请用 QW_FONT 指定支持中文的字体路径，例如 NotoSansCJKsc-Regular.otf"
    )


def read(path, fields):
    with path.open(encoding="utf-8-sig", newline="") as src:
        rows = list(csv.DictReader(src))
    if not rows:
        raise ValueError(f"{path} 为空")
    for row in rows:
        for field in fields:
            value = float(row[field])
            if not isfinite(value) or value < 0:
                raise ValueError(f"{path} 的 {field} 无效")
            row[field] = value
    return rows


def load(root):
    stages = read(
        root / "stages.csv", ["mean_us", "share_pct", "p50_us", "p99_us", "slow_us"]
    )
    runs = read(root / "runs.csv", ["mean_us", "p50_us", "p99_us"])
    totals = {}
    for run in runs:
        run["batches"] = int(run["batches"])
        if run["batches"] <= 0 or run["kind"] not in GROUPS:
            raise ValueError(f"轮次数据无效 {run}")
    for kind in GROUPS:
        group = [r for r in runs if r["kind"] == kind]
        count = sum(r["batches"] for r in group)
        if not count:
            raise ValueError(f"缺少 {kind} 数据")
        totals[kind] = sum(r["batches"] * r["mean_us"] for r in group) / count, count
    total = totals["probe"][0]
    # CSV 可以保留到纳秒，允许各分项独立舍入。
    if total <= 0 or not isclose(
        sum(s["mean_us"] for s in stages), total, abs_tol=0.001 * len(stages)
    ):
        raise ValueError("分段均值之和与按批数加权的 WriteTable 总均值不符")
    if any(abs(s["mean_us"] * 100 / total - s["share_pct"]) > 0.01 for s in stages):
        raise ValueError("阶段占比与耗时不符")
    columns = read(root / "columns.csv", [*PARTS, *EXTRA])
    if [c["field"] for c in columns] != list(FIELDS):
        raise ValueError("列名或顺序与 orders.parquet 不符")
    for row in columns:
        row["total"] = sum(row[k] for k in PARTS)
    start = next(s["mean_us"] for s in stages if s["key"] == "start")
    if not isclose(sum(c["total"] for c in columns) + start, total, abs_tol=0.03):
        raise ValueError("逐列合计与 WriteTable 总均值不符")
    pages = read(
        root / "pages.csv", ["window_chunks", "window_rows", "window_dictionary_values"]
    )
    first = next(r["batches"] for r in runs if r["run"] == "probe-1")
    for row, page in zip(columns, pages, strict=True):
        if (
            row["field"] != page["column"]
            or page["window_chunks"] != first
            or page["window_rows"] != 1024 * first
        ):
            raise ValueError("文件页结构与计时窗口不对应")
        row["distinct"] = page["window_dictionary_values"] / first
    return stages, runs, totals, columns


def wrap(note, limit=52):
    """按全角和半角的大致宽度为阶段注释断行。"""
    lines, line, width = [], "", 0
    for char in note:
        size = 2 if east_asian_width(char) in "WFA" else 1
        if line and width + size > limit and char not in "，。）；、":
            lines.append(line)
            line, width = "", 0
        line += char
        width += size
    return [*lines, line]


def canvas(height, caption, color):
    width = 1060
    fig = plt.figure(figsize=(width / 72, height / 72))
    ax = fig.add_axes([0, 0, 1, 1], xlim=(0, width), ylim=(height, 0))
    ax.axis("off")

    def text(x, y, label, size=11, color=INK, align="left", bold=False):
        ax.text(
            x,
            y,
            label,
            size=size,
            color=color,
            ha=align,
            va="center",
            path_effects=[withStroke(linewidth=size * 0.024, foreground=color)]
            if bold
            else [],
        )

    def rect(x, y, w, h, color):
        ax.add_patch(Rectangle((x, y), w, h, color=color, linewidth=0))

    rect(33, 19, 4, 13, color)
    text(
        46,
        25,
        "QBOOK    /    PARQUET    /    " + caption,
        10,
        color,
        bold=True,
    )
    text(
        1026,
        25,
        "V3    ·    目标 125 万条 / 秒    ·    orders.parquet    ·    1,024 行 / 批     ·     单位为微秒（µs）",
        10,
        MUTED,
        "right",
    )
    return fig, text, rect


def chart(root, stages, totals, tail=False):
    mean, n = totals["probe"]
    slow = sum(s["slow_us"] for s in stages)
    heights = [54 if tail else 44 + 13 * (len(wrap(s["note"])) - 1) for s in stages]
    # 以点为单位固定各列位置，说明超过一行时仅增加对应行高。
    fig, text, rect = canvas(
        226 + sum(heights),
        "02     慢批分析" if tail else "01     阶段耗时",
        ORANGE if tail else GREEN,
    )
    if tail:
        title = f"最慢的 1% 批次，WriteTable 平均多花 {slow - mean:,.3f} µs"
        subtitle = f"按整批耗时从高到低选出前 {ceil(n / 100):,} 批，逐阶段对比这组慢批与全部 {n:,} 批的均值。"
    else:
        title = f"WriteTable 写入一批订单，平均耗时 {mean:,.3f} µs"
        subtitle = f"本次分段计时共 {n:,} 个满批。每批包含 1,024 条订单记录，图中各阶段均值相加得到整批均值。"
    text(33, 60, title, 23, bold=True)
    text(34, 91, subtitle, 12, MUTED)

    y = 113
    rect(33, y, 994, 29, PALE)
    text(44, y + 14, "阶段" if tail else "阶段及计时范围", 11, MUTED)
    if tail:
        for x, shade, name in ((255, GREEN, "全部批次"), (367, ORANGE, "最慢 1%")):
            rect(x, y + 10, 17, 8, shade)
            text(x + 24, y + 14, name, 11, shade)
        headers = [(756, "全部均值"), (885, "慢批均值"), (1015, "均值差")]
        x0, right = 255, 634
    else:
        text(335, y + 14, "每批平均耗时", 11, MUTED)
        headers = [(685, "均值"), (788, "占比"), (899, "P50"), (1015, "P99")]
        x0, right = 335, 581
    for x, label in headers:
        text(x, y + 14, label, 11, MUTED, "right")
    scale = (right - x0) / max(
        s[k] for s in stages for k in (["mean_us", "slow_us"] if tail else ["mean_us"])
    )
    y += 29
    for s, h in zip(stages, heights):
        cy = y + h / 2
        avg, sub = s["mean_us"], s["slow_us"]
        if tail:
            text(44, cy, s["label"], 13, bold=True)
            rect(x0, cy - 11, avg * scale, 9, GREEN)
            rect(x0, cy + 2, sub * scale, 9, ORANGE)
            values = [
                (f"{avg:,.3f}", GREEN),
                (f"{sub:,.3f}", ORANGE),
                (f"{sub - avg:+,.3f}", INK),
            ]
        else:
            text(44, y + 14, s["label"], 12.5, bold=True)
            for i, line in enumerate(wrap(s["note"])):
                text(44, y + 31 + i * 13, line, 9.7, MUTED)
            rect(x0, cy - 7, avg * scale, 14, GREEN)
            values = [
                (f"{avg:,.3f}", GREEN),
                (f"{s['share_pct']:.2f}%", INK),
                (f"{s['p50_us']:,.3f}", MUTED),
                (f"{s['p99_us']:,.3f}", MUTED),
            ]
        for (x, _), (value, shade) in zip(headers, values):
            text(x, cy, value, 12.3, shade, "right", bold=shade in (GREEN, ORANGE))
        y += h
        rect(33, y, 994, 0.6, LINE)
    if tail:
        summary = (
            f"全部批次平均   {mean:,.3f} µs",
            f"最慢 1% 平均   {slow:,.3f} µs",
            f"整批均值差   {slow - mean:+,.3f} µs",
        )
        note = "所有阶段都取自同一组慢批。均值差包含这组批次的全部变化，不能单独据此判断变慢的原因。"
    else:
        history, base = totals["history"], totals["base"]
        summary = (
            f"历史均值   {history[0]:,.3f} µs（{history[1]:,} 批）",
            f"本次对照   {base[0]:,.3f} µs（{base[1]:,} 批）",
            f"分段计时   {mean:,.3f} µs（{n:,} 批）",
        )
        note = "各阶段只在本次分段计时中测量，包含探针开销。P50 和 P99 分别取各阶段的中位数和第 99 百分位数，不能跨阶段相加。"
    rect(33, y + 12, 994, 32, INK)
    for x, label in zip((196, 530, 862), summary):
        text(x, y + 28, label, 11.8, "white", "center")
    text(34, y + 62, note, 10.4, MUTED)
    path = root / ("slow.png" if tail else "stages.png")
    fig.savefig(path, dpi=160)
    plt.close(fig)
    return path


def column_chart(root, columns, totals):
    fig, text, rect = canvas(228 + 34 * len(columns), "03     逐列计时", "#3668A0")
    longest = max(columns, key=lambda c: c["total"])
    top = sorted(columns, key=lambda c: -c["total"])[:2]
    title = " 和 ".join(FIELDS[c["field"]] for c in top)
    text(
        33,
        60,
        f"{title}两列合计，每批用时 {sum(c['total'] for c in top):.1f} µs",
        23,
        bold=True,
    )
    text(34, 91, BOUNDARY, 11.7, MUTED)
    rect(33, 113, 994, 29, PALE)
    text(44, 127, "字段", 11, MUTED)
    text(143, 127, "含义", 11, MUTED)
    for x, (label, shade) in zip((249, 357, 453, 548, 646), PARTS.values()):
        rect(x, 122, 11, 11, shade)
        text(x + 16, 127, label, 10.5)
    text(798, 127, "列均值", 11, MUTED, "right")
    text(908, 127, "其中压缩", 11, MUTED, "right")
    text(1015, 127, "每批不同值", 11, MUTED, "right")
    scale = 453 / longest["total"]
    y = 142
    for c in columns:
        text(44, y + 17, c["field"], 11.5, bold=True)
        text(143, y + 17, FIELDS[c["field"]], 10.7, MUTED)
        x = 249
        for key, (_, shade) in PARTS.items():
            w = c[key] * scale
            rect(x, y + 9, w, 16, shade)
            x += w
        text(798, y + 17, f"{c['total']:,.3f}", 11.8, INK, "right", bold=True)
        text(908, y + 17, f"{c['compress_us']:,.3f}", 11.8, GREEN, "right")
        text(1015, y + 17, f"{c['distinct']:,.1f}", 11.8, MUTED, "right")
        y += 34
        rect(33, y, 994, 0.6, LINE)
    rect(33, y + 12, 994, 32, INK)
    combined = sum(c["total"] for c in columns)
    mean, count = totals["probe"]
    text(
        44,
        y + 28,
        f"逐列合计   {combined:,.3f} µs           首列开始前   {mean - combined:,.3f} µs           整批均值   {mean:,.3f} µs           分段计时   {count:,} 批",
        11.8,
        "white",
    )
    text(
        34,
        y + 62,
        "条形长度表示三轮的平均耗时。最右列仅取首轮正式窗口，读回每批 1,024 行，统计这一列有多少种不同的值，再取平均。",
        10.4,
        MUTED,
    )
    path = root / "columns.png"
    fig.savefig(path, dpi=160)
    plt.close(fig)
    return path


def workbook(root, stages, runs, totals, columns, plots):
    with xlsxwriter.Workbook(
        root / "writer-stages.xlsx", {"strings_to_formulas": False}
    ) as book:

        def fmt(**args):
            return book.add_format(
                {
                    "font_name": "Microsoft YaHei",
                    "font_size": 10,
                    "font_color": INK,
                    "valign": "vcenter",
                }
                | args
            )

        title = fmt(font_color="white", bg_color=INK, font_size=15, bold=True, indent=1)
        header = fmt(
            font_color="white",
            bg_color=GREEN,
            text_wrap=True,
            bold=True,
            align="center",
        )
        note = fmt(text_wrap=True, indent=1, bg_color=PALE, font_color=MUTED)
        numeric = fmt(num_format="#,##0.000")
        pct = fmt(num_format="0.00%")
        diff = fmt(num_format="+#,##0.000;-#,##0.000;0.000", font_color=ORANGE)
        integer = fmt(num_format="#,##0")
        word = fmt(text_wrap=True)
        nav = fmt(underline=True, font_color="#205F9C", align="center")

        def sheet(name, heading, explanation, labels, widths):
            ws = book.add_worksheet(name)
            ws.hide_gridlines(2)
            ws.set_landscape()
            ws.fit_to_pages(1, 1)
            ws.set_default_row(24)
            ws.set_row(0, 36)
            ws.set_row(1, 42)
            ws.set_row(2, 34)
            ws.merge_range(0, 0, 0, len(labels) - 1, heading, title)
            ws.merge_range(1, 0, 1, len(labels) - 1, explanation, note)
            ws.write_row(2, 0, labels, header)
            for j, width in enumerate(widths):
                ws.set_column(j, j, width)
            ws.freeze_panes(3, 1)
            return ws

        total, n = totals["probe"]
        cpu = read(root / "cpu.csv", ["n", "mean_us", "p50_us", "p99_us", "cpu_us"])
        if [c["group"] for c in cpu] != ["all", "slow"] or [c["n"] for c in cpu] != [
            n,
            ceil(n / 100),
        ]:
            raise ValueError("分组批数与 CPU 数据不符")
        data = sheet(
            "阶段",
            "WriteTable    /    1,024 行订单的分段计时",
            f"共 {n:,} 批，按整批耗时取最慢 1%（{ceil(n / 100):,} 批）。均值差取慢批均值减全部均值。"
            "各阶段 P50、P99 单独计算，不能相加。图为生成时的快照。单位为微秒（µs）。",
            [
                "阶段",
                "全部均值",
                "耗时占比",
                "P50",
                "P99",
                "慢批均值",
                "均值差",
                "计时范围",
                "字段名",
            ],
            [22, 14, 13, 12, 12, 14, 14, 42, 17],
        )
        for i, s in enumerate(stages, 3):
            data.set_row(i, 44)
            data.write(i, 0, s["label"], word)
            data.write(i, 1, s["mean_us"], numeric)
            data.write(i, 2, s["share_pct"] / 100, pct)
            data.write_row(i, 3, [s["p50_us"], s["p99_us"], s["slow_us"]], numeric)
            data.write_formula(
                i, 6, f"=F{i + 1}-B{i + 1}", diff, s["slow_us"] - s["mean_us"]
            )
            data.write_row(i, 7, [s["note"], s["key"]], word)
        end = len(stages) + 3
        data.write(end, 0, "整批合计", header)
        data.write_row(end, 3, [cpu[0]["p50_us"], cpu[0]["p99_us"]], numeric)
        slow = sum(s["slow_us"] for s in stages)
        for j, col, style, value in [
            (1, "B", numeric, total),
            (2, "C", pct, 1),
            (5, "F", numeric, slow),
            (6, "G", diff, slow - total),
        ]:
            data.write_formula(end, j, f"=SUM({col}4:{col}{end})", style, value)
        data.conditional_format(
            3, 2, end - 1, 2, {"type": "data_bar", "bar_color": "#87D3C5"}
        )
        for j, name in enumerate(
            [
                "阶段图",
                "慢批图",
                "逐列图",
                "逐轮",
                "逐列",
                "CPU",
                "分轮阶段",
                "慢批明细",
            ]
        ):
            data.write_url(end + 2, j, f"internal:'{name}'!A1", nav, name)
        data.merge_range(
            end + 4,
            0,
            end + 4,
            8,
            "V3（PAUSE + 后台写入）目标每秒 125 万条行情，每轮预热 5 秒、测量 15 秒、保护 2 秒。此处只统计 orders.parquet 满批。",
            note,
        )
        data.merge_range(
            end + 5,
            0,
            end + 5,
            8,
            "WriteTable 从调用到返回计时，包含探针开销。等待凑批、前台生成 Table、最终 Close 都在计时区间外，返回也不能证明断电安全。",
            note,
        )

        trials = sheet(
            "逐轮",
            "对照与分段计时    /    各轮独立统计",
            "合并均值按每轮满批数加权。历史测量和本次对照没有阶段明细。读回数用于核验整轮数据，与入选的订单满批数分开统计。耗时单位为微秒（µs）。",
            ["轮次", "组别", "标记", "满批数", "均值", "P50", "P99", "读回数"],
            [37, 21, 14, 13, 15, 15, 15, 18],
        )
        for i, r in enumerate(runs, 3):
            trials.write_row(i, 0, [r["run"], GROUPS[r["kind"]], r["kind"]], word)
            trials.write(i, 3, r["batches"], integer)
            trials.write_row(i, 4, [r["mean_us"], r["p50_us"], r["p99_us"]], numeric)
            verified = r["verified"]
            trials.write(
                i, 7, int(verified) if verified.isdigit() else verified, integer
            )
        end = 3 + len(runs)
        trials.autofilter(2, 0, end - 1, 7)
        trials.write_row(
            end + 1, 0, ["按批数加权", "组别", "标记", "满批数", "合并均值"], header
        )
        for i, (kind, (value, count)) in enumerate(totals.items(), end + 2):
            trials.write_row(i, 1, [GROUPS[kind], kind], word)
            trials.write_formula(
                i, 3, f"=SUMIF(C4:C{end},C{i + 1},D4:D{end})", integer, count
            )
            trials.write_formula(
                i,
                4,
                f"=SUMPRODUCT(--(C4:C{end}=C{i + 1}),D4:D{end},E4:E{end})/D{i + 1}",
                numeric,
                value,
            )

        cols = sheet(
            "逐列",
            "orders.parquet    /    每批各列的平均耗时",
            BOUNDARY
            + "耗时单位为微秒（µs）。两页压缩均计入 ZSTD。不同值按首轮正式窗口逐批取平均。",
            [
                "字段",
                "含义",
                "列均值",
                *[label for label, _ in PARTS.values()],
                *EXTRA.values(),
                "首轮每批不同值",
            ],
            [18, 18, 13, 15, 14, 14, 14, 14, 14, 16, 14, 14, 21],
        )
        for i, row in enumerate(columns, 3):
            cols.write_row(i, 0, [row["field"], FIELDS[row["field"]]], word)
            cols.write_formula(i, 2, f"=SUM(D{i + 1}:H{i + 1})", numeric, row["total"])
            cols.write_row(
                i, 3, [row[k] for k in [*PARTS, *EXTRA, "distinct"]], numeric
            )
        cols.autofilter(2, 0, 2 + len(columns), 3 + len(PARTS) + len(EXTRA))
        cols.conditional_format(
            3, 2, 2 + len(columns), 2, {"type": "data_bar", "bar_color": "#87D3C5"}
        )

        compute = sheet(
            "CPU",
            "整批耗时与后台线程 CPU 时间",
            "耗时单位为微秒（µs）。CPU 时间在 WriteTable 计时区间外侧读数，覆盖范围稍宽。耗时减 CPU 时间可能为负，不能作为精确的阻塞时间。",
            [
                "分组",
                "批数",
                "平均耗时",
                "P50",
                "P99",
                "平均 CPU 时间",
                "耗时减 CPU 时间",
            ],
            [19, 12, 17, 16, 16, 20, 23],
        )
        for i, row in enumerate(cpu, 3):
            compute.write(
                i, 0, "全部批次" if row["group"] == "all" else "最慢 1%", word
            )
            compute.write(i, 1, row["n"], integer)
            compute.write_row(
                i,
                2,
                [
                    float(row[k])
                    for k in (
                        "mean_us",
                        "p50_us",
                        "p99_us",
                        "cpu_us",
                        "wall_minus_cpu_us",
                    )
                ],
                numeric,
            )

        labels = [s["label"] for s in stages]
        for detail in (False, True):
            keys = [
                k + ("_ns" if detail else "_us")
                for k in ["wall", "cpu", *[s["key"] for s in stages]]
            ]
            source = "slow_batches.csv" if detail else "stage_by_run.csv"
            rows = read(root / source, keys)
            if detail and len(rows) != ceil(n / 100):
                raise ValueError("慢批明细数量不符")
            table = sheet(
                "慢批明细" if detail else "分轮阶段",
                "最慢 1%    /    按整批耗时降序排列"
                if detail
                else "分段计时    /    每轮的平均耗时",
                (
                    "单位为纳秒（ns）。批号是这一轮完整写入序列中从 0 开始的编号，包含所有文件类型。"
                    if detail
                    else "单位为微秒（µs）。按 WriteTable 开始时间选取测量窗口内的订单满批。"
                )
                + "后台线程 CPU 时间单列，计算整批耗时时只累加各阶段。",
                ["轮次"]
                + (["批号"] if detail else [])
                + ["整批耗时", "CPU 时间", *labels],
                [14] * (3 + int(detail)) + [17] * len(labels),
            )
            for i, row in enumerate(rows, 3):
                table.write(i, 0, row["run"], word)
                if detail:
                    table.write(i, 1, int(row["batch"]), integer)
                table.write_row(
                    i,
                    1 + int(detail),
                    [row[k] for k in keys],
                    integer if detail else numeric,
                )
            if detail:
                table.fit_to_pages(1, 0)
                table.repeat_rows(0, 2)
                table.autofilter(2, 0, 2 + len(rows), 1 + len(keys))

        for name, path in zip(("阶段图", "慢批图", "逐列图"), plots, strict=True):
            ws = book.add_worksheet(name)
            ws.hide_gridlines(2)
            ws.set_landscape()
            ws.fit_to_pages(1, 1)
            ws.write_url(0, 0, "internal:'阶段'!A1", nav, "返回数据")
            ws.set_column(0, 0, 14)
            ws.insert_image(1, 0, str(path), {"x_scale": 0.8, "y_scale": 0.8})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results_dir", type=Path)
    root = parser.parse_args().results_dir
    stages, runs, totals, columns = load(root)
    plt.rcParams["font.family"] = font()
    plots = [chart(root, stages, totals, tail) for tail in (False, True)]
    plots.append(column_chart(root, columns, totals))
    workbook(root, stages, runs, totals, columns, plots)


if __name__ == "__main__":
    main()
