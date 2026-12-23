"""归档和逐单元格复查。总览有中文边界，详细表保留脚本使用的列名。"""

import math
import re
import unicodedata

import openpyxl
import xlsxwriter
from combo_audit import need
from next_plots import collect
from next_tables import FIELDS, HEADLINE, summary_rows

NAVY = "#173653"
MUTED = "#476781"
TEAL = "#007F73"
GOLD = "#AB5019"
PALE = "#E3F4F0"
ICE = "#EAF2F8"
NUM = "#,##0.0000;[Red]-#,##0.0000;0"
DELTA = "+0.00%;[Red]-0.00%;0.00%"
PLAIN = "#,##0.0000;-#,##0.0000;0"


# 从数据区读取 CSV 时只解析内部生成的有限数字，不将长时间戳变成 Excel 浮点。
def number(t):
    if t in ("", "None") or t is None:
        return None
    if not isinstance(t, str):
        return t
    if t in ("True", "False"):
        return t == "True"
    if re.fullmatch(r"[+-]?\d+", t):
        return int(t) if len(t.lstrip("+-")) <= 15 else t
    if re.fullmatch(r"[+-]?(?:\d*\.\d+|\d+\.?)(?:[Ee][+-]?\d+)?", t):
        x = float(t)
        return x if math.isfinite(x) else t
    return t


def width(t):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in str(t))


def workbook(root, comparison, data):
    path = root / "writer-next.xlsx"
    book = xlsxwriter.Workbook(path, {"strings_to_urls": False, "strings_to_formulas": False})
    book.set_properties({"title": "Qbook Writer 实验数据", "comments": "直接由已核验的独立轮次生成"})

    def style(**a):
        return book.add_format(
            dict(
                {
                    "font_name": "Microsoft YaHei",
                    "font_size": 10,
                    "font_color": NAVY,
                    "valign": "vcenter",
                },
                **a,
            )
        )

    banner = style(bold=True, bg_color=NAVY, font_color="white", font_size=16, indent=1)
    memo = style(font_color=MUTED, bg_color=ICE, text_wrap=True, indent=1)
    label = style(bold=True, font_color="white", bg_color=MUTED, align="center")
    sub = style(bold=True, font_color="white", bg_color=TEAL, indent=1, font_size=11)
    title = style(font_color="white", bold=True, bg_color=NAVY, indent=1, font_size=12)
    edge = style(font_color=MUTED, bg_color=ICE, indent=1, text_wrap=True)
    digits = style(num_format=PLAIN, align="right")
    digits_new = style(num_format=PLAIN, align="right", bg_color=PALE, font_color=TEAL, bold=True)
    pos = style(num_format="+0.00%;-0.00%;0.00%", font_color=GOLD, align="right")
    neg = style(num_format="+0.00%;-0.00%;0.00%", font_color=TEAL, align="right")
    header = style(font_color="white", bg_color=TEAL, bold=True, text_wrap=True, indent=1)
    std = style(align="left", indent=1)
    wrapped = style(align="left", indent=1, text_wrap=True)
    dim = style(align="center", font_color=MUTED)
    num = style(num_format=PLAIN)
    integer = style(num_format="#,##0")
    links = style(underline=True, font_color=TEAL, indent=1)
    checked = []

    def sheet(name, color=TEAL):
        s = book.add_worksheet(name)
        s.set_tab_color(color)
        s.hide_gridlines(2)
        s.set_zoom(90)
        s.set_landscape()
        s.fit_to_pages(1, 0)
        s.set_default_row(19)
        s.set_footer("&LQBOOK    /    WRITER      •      " + name + "&R&P  /  &N")
        return s

    home = sheet("先看这里")
    guide = sheet("读表说明")
    home.set_column("A:A", 38)
    home.set_column("B:B", 12)
    home.set_column("C:H", 15)
    home.set_column("I:I", 17)
    home.freeze_panes(5, 2)
    home.merge_range("A1:I1", "QBOOK   /   Writer  ·  从行情更新到批写回调", banner)
    home.set_row(0, 39)
    home.merge_range(
        "A2:I2",
        f"Release  ·  每组独立进程交替运行。完成 {len(data)} 轮，正式取样 {sum(x['n'] for x in data):,} 条，计入初始化、预热与保护后共核验 {sum(x['verified'] for x in data):,} 条。",
        memo,
    )
    home.set_row(1, 29)
    home.merge_range(
        "A3:I3",
        "以已优化订单列的 V9 为起点。组合版再改撤单及成交的编码与压缩，允许 4 批在途。每类满 1,024 行或首行到 10 ms 就申请交批。",
        memo,
    )
    home.set_row(2, 31)
    home.merge_range("A4:B4", "三项改变对不同负载的影响", title)
    home.merge_range("C4:E4", "10 万条/秒   ·   3 轮 × 15 秒", title)
    home.merge_range("F4:H4", "125 万条/秒   ·   4 轮 × 15 秒", sub)
    home.write("I4", "高负载逐对比较", label)
    home.set_row(3, 26)
    home.write_row(
        4,
        0,
        ["指标", "单位", "V9", "组合版", "相对变化", "V9", "组合版", "相对变化", "数值下降对数"],
        label,
    )
    home.set_row(4, 23)
    values = {(v["phase"], v["metric"]): v for v in summary_rows(comparison)}

    def fill(r, c, phase, key):
        t = values[phase, key]
        a, b = t["baseline_median"], t["candidate_median"]
        home.write_number(r, c, a, digits)
        home.write_number(r, c + 1, b, digits_new)
        if a != 0:
            d = (b - a) / a
            home.write_number(r, c + 2, d, pos if d > 0 else neg)
        else:
            home.write(r, c + 2, "—", dim)
        checked.extend([(r + 1, c + 1, a), (r + 1, c + 2, b)])

    for j, key in enumerate(HEADLINE):
        r = 5 + j
        home.set_row(r, 24)
        home.write(r, 0, FIELDS[key][0], std)
        home.write(r, 1, FIELDS[key][1], dim)
        fill(r, 2, "normal", key)
        fill(r, 5, "high", key)
        item = values["high", key]
        home.write(r, 8, f"{item['lower_count']} / {item['pairs']}", dim)
    home.merge_range(
        "A16:I16",
        "每秒 125 万条，60 秒   /   左边首次，先测 V9。右边补测，先测组合版。两次结果分开保留。",
        sub,
    )
    home.set_row(15, 26)
    home.write_row(16, 0, ["指标", "单位", "V9", "组合版", "相对变化"], label)
    home.write_row(16, 5, ["V9 补测", "组合版补测", "相对变化", "下降对数"], label)
    for j, key in enumerate(HEADLINE):
        r = 17 + j
        home.set_row(r, 23)
        home.write(r, 0, FIELDS[key][0], std)
        home.write(r, 1, FIELDS[key][1], dim)
        fill(r, 2, "steady", key)
        fill(r, 5, "recheck", key)
        count = values["steady", key]["lower_count"] + values["recheck", key]["lower_count"]
        home.write(r, 8, f"{count} / 2", dim)
    home.merge_range(
        "A28:I28", "点下面的名字，切换到可筛选的实验数据。原表精度保留在 CSV 中。", title
    )
    home.set_row(27, 26)
    guide.set_column("A:A", 29)
    guide.set_column("B:B", 108)
    guide.merge_range("A1:B1", "先确定从哪一刻开始计时，再比较延迟", banner)
    guide.set_row(0, 36)
    guide.freeze_panes(1, 1)
    notes = [
        (
            "怎么读计时边界",
            "market 从 Feed Thread 接收到订单簿更新。writer 从订单簿更新到前台 Writer Add 返回。batch 从订单簿更新到它所在批次的写入回调。",
        ),
        (
            "计划、实际与批写",
            "due_batch 从原计划发送到该类文件的回调。send_batch 从实际调用发送开始。scheduled_book 是计划发送到更新。send_book 是实际发送到更新。",
        ),
        (
            "单位与排序",
            "时间列后缀 us 是微秒，ms 是毫秒。p999 是 P99.9，p9999 是 P99.99。完整链路按最近秩计算，样本不足一个尾部观察时留空。分阶段表的时间列均为微秒。",
        ),
        (
            "怎样选样",
            "正式时段按计划序号选延迟，跨窗写完的行情仍计入。吞吐按每阶段完成时刻计数。每轮两端有独立预热和保护，服务结束后读回五份文件。",
        ),
        (
            "速率与正确性",
            "sender 检查每秒发送量与目标误差在 1% 内，以及末秒相对首秒的发送迟到中位数增幅不超过 1 ms。whole_window 另要求接收、更新、Add 和写入整窗均速在 1% 内。",
        ),
        (
            "为什么有偏差",
            "整窗通过仍可能短时堵塞。sec_outside 统计超过 1% 偏差的秒数。initial_unwritten、final_unwritten 是两端已更新尚未回调的条数，消化预热遗留会令当秒输出多于输入。",
        ),
        (
            "队满等待",
            "record_blocks 为 Record Queue 满导致的重试段数。record_block_ms 为该重试与测量窗口重合的毫秒数。peak_unadded 和 peak_unwritten 是每 100 ms 的抽样峰值，不能当成精确队列长度。",
        ),
        (
            "交接与写入",
            "drain 是申请到取得位置。post 是发布探针到后台开始写。write_pct 是 WriteTable 覆盖的墙钟比例。drain_pct 是正式窗口的等位占比，两者可重叠。",
        ),
        (
            "在途数量",
            "K 含已交出、仍在写或仍在等待的批次。K=0 是上轮原交接，只容纳 1 批。K=1 是新实现只容纳 1 批的对照。K=2、4 增加的是位置。始终只有一个后台写线程。",
        ),
        (
            "时限与关停",
            "时限从该文件首行追加起算，前台循环每 16 次检查。到时申请，不保证准时写完。回调不含最终关闭、fsync 或断电安全。close_ms 单列关停时间。",
        ),
        (
            "阻塞分解",
            "stalls 中 front 描述 Book 等 Record Queue 时 Writer 前台在做什么。gate 进一步分解前台等位。bg 为同一时段内后台在做什么。三个视角相互重叠。",
        ),
        (
            "列策略",
            "V9 沿用上一轮的订单新编码。C 再改撤单，T 再改成交，E 两者都改。新编码对序号与时间用差分，订单编号直接写，成交价格按字节拆分，ZSTD 使用 -1。",
        ),
        (
            "回放缩写",
            "K 字典，D 差分，P 直接写，B 按字节拆分。末位 Z 是 ZSTD 默认级别，F 是 -1。第一位管序号和时间，第二位管订单号，成交第三位管价格。revert 单独恢复一列。",
        ),
        (
            "看懂实验名",
            "E_4_OCT_10 表示新编码、最多四批、三类文件都设 10 ms。O 是订单，C 是撤单，T 是成交。none 不提前写，clock 只检查时钟。",
        ),
        (
            "统计范围",
            "bytes_event 是五份文件总字节数除以整轮原始行情数，含初始化、预热和保护，快照计入体积。RSS 含测量探针。CPU 每 100% 为一个逻辑核。",
        ),
        (
            "数据与机器",
            "MBO 100 个品种，固定种子 42。每百条新增 35、修改 20、撤单 35、成交 10。Feed 使用 low_latency，队列各 16,384。批上限 1,024，快照 3 秒，指标 100 ms。",
        ),
        (
            "复验",
            "各轮独立进程，以启动顺序保存，按相同轮号配对。对照表的 change_pct 是两组中位数的相对变化，median_paired_delta 是逐对做差后取中位数。实验在同机 TCP 上进行。",
        ),
        (
            "回放范围",
            "回放复用既有两组积压样本及一组新样本。除本机接收时间外逐字段匹配，重复读取相同样本，仅用来比较列编码。服务的测量行数与回放行数分别核算。",
        ),
    ]
    for i, (k, v) in enumerate(notes, 1):
        guide.set_row(i, 43)
        guide.write(i, 0, k, edge)
        guide.write(i, 1, v, wrapped)
    tabs = [
        ("实验清单", "checks/scenarios.csv", "每种负载的实验数量和整窗检查结果"),
        ("复验对比", "overview.csv", "核心指标。变化为相对 V9 的百分数，负数表示指标下降"),
        ("运行质量", "checks/validation.csv", "各轮的数据正确性与速率分开检查，包含跨窗尾批"),
        ("每轮重点", "focus.csv", "每轮的输入、吞吐、延迟、资源和初末积压，保留异常轮次"),
        (
            "成交与订单分段",
            "stages.csv",
            "全部三类记录，实际耗时按微秒计。各阶段均值可相加，分位数不可相加",
        ),
        (
            "延迟超限",
            "limits.csv",
            "各版本按正式窗口的计划发送到批写回调分档，按记录数合并。数值落在界限时记入左侧档",
        ),
        (
            "每秒完成",
            "per_second.csv",
            "每一秒各阶段实际完成多少条，无预热和保护。输出可以包含预热时开始的上一批",
        ),
        (
            "60秒曲线",
            "steady_series.csv",
            "横轴 start_ms 为测量窗偏移，每行覆盖 100 ms，延迟列单位为微秒",
        ),
        (
            "行情尖峰",
            "spikes.csv",
            "比较高负载下每轮行情 P99.9，以及 100 ms 窗口的中位数、峰值与超过阈值的窗口数",
        ),
        ("60秒补测", "recheck_series.csv", "先跑组合版，再跑 V9。测量边界与首次相同，单独展示。"),
        (
            "每百毫秒对照",
            "windows.csv",
            "按墙钟切分队满和批写时间。最长耗时取跨入该窗的完整批次，跨窗批次两窗均计。行情按计划时刻归属。",
        ),
        (
            "长停顿",
            "delays.csv",
            "正式时段开始、耗时至少 20 ms 的 WriteTable 与首段重叠的队满重试。从正式窗口开始计算，单位毫秒。",
        ),
        (
            "每毫秒积压",
            "zoom.csv",
            "长停顿附近按墙钟时刻统计完成数。尾延迟按计划发送序号归属，每窗 1,250 条。",
        ),
        ("交批时间线", "timeline.csv", "图 07 的原始时刻，单位毫秒，负数表示从预热延续"),
        (
            "批次同到",
            "checks/deadline_audit.csv",
            "triple_100us 为三类到期时间跨度在 100 微秒内的成交定时批次",
        ),
        (
            "队满分解",
            "stalls.csv",
            "Record Queue 重试窗口与前后台各阶段重叠。三个视角不能相加，详见读表说明",
        ),
        (
            "各文件表现",
            "by_file.csv",
            "每轮订单、成交、撤单三类文件的批次及延迟。n 为纳入延迟统计的记录数",
        ),
        (
            "编码回放",
            "codec/replay_summary.csv",
            "相同原始列多次回放，64 批预热、512 批测量，每种 3 轮中位数",
        ),
        (
            "回放逐对",
            "codec/replay_paired.csv",
            "按同源文件、类型和相同组内轮号配对，saving_pct 正数表示减少",
        ),
        ("回放各轮", "codec/replay_trials.csv", "单独观察编码，不包含接收、建簿和入队"),
        ("列特征", "codec/replay_columns.csv", "每批不同值数量、零值比例和平均相邻差的绝对值"),
        (
            "全部对照",
            "comparisons.csv",
            "按相同场景分版本汇总，保存配对数、下降对数、中位数、极值和相对变化",
        ),
        ("逐对数据", "paired.csv", "每一对使用相同的阶段、输入、轮次编号、持续时间与发包方式"),
        ("分组中位数", "summary.csv", "所有版本与全部指标。min 和 max 前缀表示不同轮次的极值"),
        (
            "全部轮次",
            "trials.csv",
            "全部轮次完整指标。epoch 纳秒时间戳按文本保存，读取原始值请使用 CSV",
        ),
        ("定时测试", "checks/timeout.csv", "空队列、停机、持续忙、到期和满批边界核验"),
        (
            "交接测试",
            "checks/slots_integrated.csv",
            "正常读回和真实文件写入异常传播。注入错误时非零退出符合预期",
        ),
        (
            "满额异常",
            "checks/slots_mock.csv",
            "所有位置已占时，后台写入失败能否通知前台并正常回收线程",
        ),
        ("环境", "checks/parameters.csv", "配置、构建版本、发送器校准和运行环境"),
        ("试跑记录", "checks/preflight.csv", "试跑和断点恢复问题的处理。试跑未纳入正式结果"),
    ]
    sheet_sizes = {}
    for name, file, desc in tabs:
        if file in ("delays.csv", "zoom.csv") and not (root / file).exists():
            continue
        if not (root / file).exists():
            need(file.startswith("codec/") or file == "checks/preflight.csv", str(file))
            continue
        items = collect(root / file)
        need(items, "空表 " + file)
        ix = len(sheet_sizes)
        s = sheet(name, MUTED if ix >= 10 else TEAL)
        keys = list(items[0])
        last = len(keys) - 1
        s.merge_range(0, 0, 0, max(1, min(6, last)), name + "    /    " + desc, title)
        s.set_row(0, 32)
        s.write_row(1, 0, keys, header)
        s.set_row(1, 35)
        s.freeze_panes(2, min(2, last))
        s.repeat_rows(0, 1)
        s.autofilter(1, 0, len(items) + 1, last)
        for j, key in enumerate(keys):
            w = max(
                width(key) + 5,
                max(
                    [width(t[key]) + 2 for t in items[:200] if isinstance(number(t[key]), str)] + [15]
                ),
            )
            s.set_column(j, j, min(64, w))
        if name in ("环境", "试跑记录"):
            s.set_column(0, 0, 27)
            s.set_column(1, 1, 96 if name == "环境" else 54)
        for i, r in enumerate(items, 2):
            if name in ("环境", "试跑记录"):
                s.set_row(i, 52)
            for j, field in enumerate(keys):
                v = number(r[field])
                if v is None:
                    continue
                f = (
                    integer
                    if type(v) is int
                    else num
                    if type(v) is float
                    else wrapped
                    if name in ("环境", "试跑记录")
                    else None
                )
                s.write(i, j, v, f)
        if "change_pct" in keys:
            c = keys.index("change_pct")
            s.conditional_format(
                2,
                c,
                len(items) + 1,
                c,
                {
                    "type": "cell",
                    "criteria": "<",
                    "value": 0,
                    "format": style(font_color=TEAL, bg_color=PALE),
                },
            )
        for col in ("whole_window", "both_windows_ok", "all_ok"):
            if col in keys:
                j = keys.index(col)
                s.conditional_format(
                    2,
                    j,
                    len(items) + 1,
                    j,
                    {
                        "type": "cell",
                        "criteria": "==",
                        "value": "FALSE",
                        "format": style(bg_color="#FFE7CF", font_color=GOLD),
                    },
                )
        sheet_sizes[name] = (len(items) + 2, len(keys))
    for j, n in enumerate(["读表说明", *sheet_sizes]):
        rr, cc = divmod(j, 3)
        home.merge_range(28 + rr, cc * 3, 28 + rr, cc * 3 + 2, "", links)
        home.write_url(28 + rr, cc * 3, f"internal:'{n}'!A1", links, n)
    home.set_zoom(90)
    home.set_portrait()
    home.fit_to_pages(1, 1)
    book.close()
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        for k, (nr, nc) in sheet_sizes.items():
            need((wb[k].max_row, wb[k].max_column) == (nr, nc), "工作表尺寸 " + k)
        # 流式复核关键页，防止导出的数字发生格式或单位错误。
        values = list(wb["先看这里"].values)
        for r, c, x in checked:
            need(
                math.isclose(values[r - 1][c - 1], x, rel_tol=1e-12, abs_tol=1e-10),
                "Excel 概览值不符",
            )
        need(
            [r[0] for r in list(wb["全部轮次"].values)[2:]] == [x["name"] for x in data],
            "Excel 轮次不符",
        )
    finally:
        wb.close()
    return len(sheet_sizes) + 2
