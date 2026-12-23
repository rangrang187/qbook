"""从 trials.csv 独立重绘固定发布端的 Qbook 接收实验，生成离线网页和图表包。"""

import argparse
import os
from collections import defaultdict
from html import escape
from html.parser import HTMLParser
from importlib import import_module
from math import isfinite
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
import zipfile

plot = import_module("plot-receive")
check = plot.check
VARIANTS = ("Baseline", "V1", "V2", "V3")
COLOR = dict(zip(VARIANTS, plot.COLORS))
PHASES = {
    "normal": "常规",
    "low": "低负载",
    "high": "高负载",
    "burst": "突发",
    "sustain": "持续",
}


def points(rows, metric):
    values = [float(r[metric]) for r in rows]
    check(all(isfinite(x) and x >= 0 for x in values), metric + " 数据无效")
    return values


def value(rows, metric, digits=3):
    if not rows or any(r[metric] in ("", "NA", "N/A") for r in rows):
        return "—"
    return f"{median(points(rows, metric)):,.{digits}f}"


def condition(key):
    phase, rate, burst, seconds, warm, guard = key
    cadence = f"每批 {burst:,} 条" if burst > 1 else "均匀"
    return f"{PHASES[phase]} · {rate:,} 条/秒 · {cadence} · {seconds} 秒"


def collect(rows):
    groups = defaultdict(dict)
    seen = set()
    for row in rows:
        phase, name = row["phase"], row["variant"]
        if phase == "smoke":
            continue
        check(phase in PHASES and name in VARIANTS, "未知阶段或配置")
        key = (
            phase,
            *(int(row[k]) for k in ("rate", "burst", "seconds", "warm", "guard")),
        )
        if row["status"].lower() == "ok":
            identity = key, name, row["rep"]
            check(identity not in seen, "有效轮次重复")
            seen.add(identity)
            groups[key].setdefault(name, []).append(row)
        else:
            groups.setdefault(key, {})
    order = sorted(groups, key=lambda k: (list(PHASES).index(k[0]), k[1:]))
    return {k: {v: groups[k][v] for v in VARIANTS if groups[k].get(v)} for k in order}


def panel(out, data, key, name, title, metrics):
    fig = plot.chart(
        title,
        condition(key)
        + "   |   白点是每轮结果，柱长与右侧数值是各轮中位数，各图横轴刻度独立。",
        "实际发送从调用发送函数前开始，Feed 为收齐消息，Book 为订单簿更新完成。CPU 的 100% 约等于一个逻辑核。",
        width=15,
        height=8.5,
    )
    g = fig.add_gridspec(
        2, 2, left=0.12, right=0.97, bottom=0.10, top=0.83, hspace=0.36, wspace=0.22
    )
    for i, (metric, label, digits) in enumerate(metrics):
        ax = fig.add_subplot(g[i // 2, i % 2])
        pts = [points(rows, metric) for rows in data.values()]
        plot.bars(
            ax,
            list(data),
            list(map(median, pts)),
            [COLOR[v] for v in data],
            label,
            points=pts,
            digits=digits,
        )
    plot.save(fig, out, name)


def sustained(out, groups, normal, long):
    """同一横轴下列出短测和复测的独立轮次，右侧数字为每组中位数。"""
    check(normal[1:3] == long[1:3], "长短测负载不一致")
    rows, labels, colors = [], [], []
    for v in VARIANTS:
        for key in (normal, long):
            runs = groups[key].get(v)
            if runs:
                labels.append(f"{v}    {len(runs)} × {key[3]} s")
                rows.append(runs)
                colors.append(COLOR[v])
    fig = plot.chart(
        "复测  /  延长测量后，延迟差距还在吗？",
        f"每秒 {normal[1]:,} 条   |   标签为版本、轮次 × 每轮秒数。白点是各轮结果，彩条和右侧数值是各组中位数。",
        "同一个小图共用横轴。短测和复测分别汇总。两轮结果的中位数为两者的平均，无法反映极端差距，请同时看白点和逐轮图。",
        width=15,
        height=10.5,
    )
    g = fig.add_gridspec(
        2, 2, left=0.16, right=0.97, bottom=0.08, top=0.86, hspace=0.33, wspace=0.15
    )
    for i, (metric, title) in enumerate(
        [
            ("send_book_mean_us", "实际发送 → Book   平均值 / µs"),
            ("send_book99_us", "实际发送 → Book   P99 / µs"),
            ("send_book999_us", "实际发送 → Book   P99.9 / µs"),
            ("receiver_cpu", "Qbook 进程   CPU / %"),
        ]
    ):
        ax = fig.add_subplot(g[i // 2, i % 2])
        pts = [points(runs, metric) for runs in rows]
        plot.bars(
            ax,
            labels,
            list(map(median, pts)),
            colors,
            title,
            points=pts,
            digits=1 if metric == "receiver_cpu" else 3,
            xlabels=i % 2 == 0,
        )
    plot.save(fig, out, "sustain")


def distribution(out, data, key):
    fig = plot.chart(
        "一条行情从发送到更新，快的时候有多快？",
        condition(key)
        + "   |   单位 µs，每列取独立轮次的中位数。最小值和最大值也按此规则汇总。",
        "P1 表示最快 1% 的延迟上界，P5 表示最快 5% 的上界。每轮的最小值只能说明当轮曾经达到过这个速度。",
        width=15,
        height=10,
    )
    for top, title, heads, metrics in [
        (
            0.64,
            "实际发送 → Book    从发送到订单簿更新完成",
            ["最小值", "P1", "P5", "P50", "平均值"],
            [
                "send_book_min_us",
                "send_book_p1_us",
                "send_book_p5_us",
                "send_book_p50_us",
                "send_book_mean_us",
            ],
        ),
        (
            0.35,
            "实际发送 → Feed    从发送到收齐消息",
            ["最小值", "P1", "P5", "P50", "平均值"],
            ["min_us", "p1_us", "p5_us", "p50_us", "mean_us"],
        ),
        (
            0.06,
            "实际发送 → Feed    较慢的行情和极端值",
            ["P99", "P99.9", "P99.99", "最大值"],
            ["p99_us", "p999_us", "p9999_us", "max_us"],
        ),
    ]:
        ax = fig.add_axes([0.044, top, 0.91, 0.215])
        ax.axis("off")
        ax.set_title(title, loc="left", pad=7)
        plot.matrix(
            ax,
            ["版本", *heads],
            [
                [v, *(value(rows, metric) for metric in metrics)]
                for v, rows in data.items()
            ],
            [COLOR[v] for v in data],
        )
    plot.save(fig, out, "fastest")


def workloads(out, groups):
    """相同条件横向比较，空白组合不可从其他阶段借用。"""
    cols = [
        ("send_book_mean_us", "发出到 Book 平均"),
        ("send_book99_us", "发出到 Book P99"),
        ("send_book999_us", "发出到 Book P99.9"),
        ("plan_book999_us", "计划到 Book P99.9"),
        ("receiver_cpu", "Qbook CPU %"),
    ]
    labels, vals, colors = [], [], []
    for key, data in groups.items():
        for v, rows in data.items():
            labels.append(condition(key) if v == next(iter(data)) else "")
            vals.append(
                [
                    v,
                    str(len(rows)),
                    *(value(rows, m, 1 if m == "receiver_cpu" else 3) for m, _ in cols),
                ]
            )
            colors.append(COLOR[v])
    height = 2.15 + 0.415 * len(vals)
    fig = plot.chart(
        "负载与突发  /  不同到达节奏下的订单簿更新延迟",
        "单位 µs，按工况和版本分别取有效轮次中位数。计划起点把发送前排队也计入，实际发出起点从调用发送函数前算起。",
        "n 为有效轮数。低负载每轮只有 4,000 条，最慢 0.1% 仅约 4 条。Qbook 进程 CPU 不含发送器。异常轮见离线网页与 trials.csv。",
        width=17.5,
        height=max(5, height),
    )
    h = fig.get_figheight()
    ax = fig.add_axes([0.036, 0.42 / h, 0.93, 1 - 1.46 / h])
    ax.axis("off")
    table = ax.table(
        cellText=[[label, *v] for label, v in zip(labels, vals)],
        colLabels=["工况", "版本", "n", *(title for _, title in cols)],
        colWidths=[0.29, 0.075, 0.035, 0.126, 0.122, 0.124, 0.124, 0.104],
        cellLoc="center",
        bbox=[0, 0, 1, 1],
    )
    table.auto_set_font_size(False)
    table.set_fontsize(10.3)
    band = 0
    for i in range(len(vals) + 1):
        if i and labels[i - 1]:
            band = 1 - band
        for j in range(8):
            cell = table[i, j]
            cell.set_edgecolor(plot.BG)
            cell.set_facecolor(plot.DARK if not i else "#e6eef5" if band else "#f0f5f8")
            text = cell.get_text()
            text.set_color("white" if not i else colors[i - 1] if j == 1 else plot.DARK)
            if not i or j in (1, 5):
                text.set_weight("bold")
    plot.save(fig, out, "workloads")


def high_load(out, runs):
    """高负载保留超出速率容差的轮次，避免只剩表现较好的局部样本。"""
    runs.sort(key=lambda r: (int(r["rep"]), VARIANTS.index(r["variant"])))
    (rate,) = {int(r["rate"]) for r in runs}
    headers = [
        "版本",
        "轮次",
        "速率合格",
        "发送/s",
        "接收/s",
        "Book/s",
        "Add/s",
        "未更新峰值",
        "未 Add 峰值",
        "P99 (ms)",
        "> 1 ms 占比",
    ]
    vals = []
    rates = ("sent_s", "received_s", "book_s", "added_s")
    for row in runs:
        state = {"ok": "是", "off_target": "否", "late": "发送滞后"}[
            row["status"].lower()
        ]
        vals.append(
            [
                row["variant"],
                row["rep"],
                state,
                *(f"{float(row[k]):,.0f}" for k in rates),
                f'{int(row["recv_book_peak"]):,}',
                f'{int(row["book_add_peak"]):,}',
                f'{float(row["send_book99_us"]) / 1000:,.3f}',
                f'{100 * int(row["over1ms_n"]) / int(row["n"]):.3f}%',
            ]
        )
    fig = plot.chart(
        f"每秒 {rate:,} 条  /  全部 {len(runs)} 轮的完成速率与积压",
        "每秒条数按正式窗口取平均，橙底数值超出目标 ±1%。合格还检查逐秒发送。最后两列从实际发送算到订单簿更新完成。",
        "未更新指 Feed 收齐后仍未完成 Book 更新，未 Add 指 Book 更新后仍未完成 Writer Add。峰值包括正在处理的消息，不能当作队列深度。",
        width=17.6,
        height=max(5.8, 2 + 0.49 * len(runs)),
    )
    ax = fig.add_axes([0.041, 0.087, 0.918, 0.76])
    ax.axis("off")
    plot.matrix(ax, headers, vals, [COLOR[r["variant"]] for r in runs])
    matrix = ax.tables[0]
    for i, row in enumerate(runs, 1):
        for j, key in enumerate(rates, 3):
            if abs(float(row[key]) - rate) > rate * 0.01:
                matrix[i, j].set_facecolor("#ffe3ca")
                matrix[i, j].get_text().set_weight("bold")
        if row["status"].lower() != "ok":
            matrix[i, 2].get_text().set_color(plot.ORANGE)
            matrix[i, 2].get_text().set_weight("bold")
    plot.save(fig, out, "high")


def tail(out, groups):
    rows = [
        r
        for key, data in groups.items()
        if key[0] in ("normal", "sustain")
        for runs in data.values()
        for r in runs
    ]
    rows.sort(key=lambda r: (r["phase"], int(r["rep"]), VARIANTS.index(r["variant"])))
    h = max(5, 2.1 + 0.39 * len(rows))
    fig = plot.chart(
        "逐轮复核  /  看看中位数背后的波动",
        "实际发送到订单簿更新，单位 µs。超过 1 ms 一列是该轮的消息数，测量时长不同时请对照正式样本数。",
        "P99.9 表示该轮至少 99.9% 的行情在此时间内完成更新。极慢的少数行情可能只出现在最大值和超时计数中。",
        width=15.6,
        height=h,
    )
    ax = fig.add_axes([0.044, 0.4 / h, 0.91, 1 - 1.4 / h])
    ax.axis("off")
    plot.matrix(
        ax,
        [
            "版本",
            "工况 / 轮次",
            "正式样本数",
            "平均值",
            "P99",
            "P99.9",
            "最大值",
            "超过 1 ms",
        ],
        [
            [
                r["variant"],
                PHASES[r["phase"]] + " / " + r["rep"],
                f'{int(r["n"]):,}',
                *(
                    value([r], metric)
                    for metric in (
                        "send_book_mean_us",
                        "send_book99_us",
                        "send_book999_us",
                        "send_book_max_us",
                    )
                ),
                f'{int(r["over1ms_n"]):,}',
            ]
            for r in rows
        ],
        [COLOR[r["variant"]] for r in rows],
    )
    plot.save(fig, out, "rounds")


def table(rows, columns):
    headings = "".join(f"<th>{escape(title)}</th>" for _, title, _ in columns)
    body = ""
    for row in rows:
        body += "<tr>"
        for field, _, precision in columns:
            s = row[field]
            if precision is not None and s and s not in ("N/A", "NA"):
                s = f"{float(s):,.{precision}f}"
            body += "<td>" + escape(s or "—") + "</td>"
        body += "</tr>"
    return f'<div class="scroll"><table><thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table></div>'


def dashboard(out, rows, groups, figures, csvs):
    trials = [r for r in rows if r["phase"] != "smoke"]
    valid = [r for r in trials if r["status"].lower() == "ok"]
    content = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Qbook｜固定发布端，比较接收路径</title>
<style>
body{{background:#f1f5f8;font:16px/1.7 system-ui,sans-serif;color:#172f45;margin:0}}
main{{max-width:1240px;margin:auto;padding:2vw}}h1,h2{{line-height:1.35}}
header,section{{margin:16px 0;border-radius:12px;padding:clamp(14px,2vw,32px);background:white}}
header{{background:#162f46;color:#f4fbff}}header b{{color:#76e5ce}}h2{{margin:0 0 10px}}
small{{letter-spacing:.12em;color:#a5cada}}p{{max-width:68em}}
nav a,summary{{font-weight:bold;cursor:pointer;color:#00645d;margin:0 14px 0 0}}
img{{width:100%;display:block;border-radius:8px;margin-top:14px}}.scroll{{overflow:auto}}
details{{margin:14px 0}}table{{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}}
th,td{{text-align:right;padding:7px 12px;white-space:nowrap;font-size:14px}}
th{{background:#193952;color:white}}tr:nth-child(odd){{background:#f1f6fa}}
</style><main><header><small>QBOOK　/　RECEIVER　·　同机 TCP</small>
<h1>发送端保持原样，接收端能快多少？</h1>
<p><b>{len(valid)} / {len(trials)}</b> 轮进入汇总，预检不计入。有效轮次正式计时 <b>{sum(int(r["n"]) for r in valid):,}</b> 条，含建簿、预热和保护期共核验 <b>{sum(int(r["verified"]) for r in valid):,}</b> 条。</p>
</header><nav>"""
    content += "".join(f'<a href="#{name}">{label}</a>' for name, label, _ in figures)
    content += """<a href="#data">逐轮数据</a></nav>
<section><h2>四个版本只改变接收侧</h2>
<p>Baseline 用原版 ZeroMQ 阻塞接收。V1 让 Feed 在空闲时用 PAUSE 自旋。V2 在 V1 上让接收 I/O 线程轮询，保留活跃通道，连续空读时每 128 次检查命令。V3 再加一次主动 TCP 试读，并复用读空后尚未写入的缓冲区。</p>
<p>每次比较先看相同工况的 Baseline，再逐个比较相邻版本。V2 同时改了 I/O 等待和内部交接，两者各自的贡献还需要单独测量。发送端和 Qbook 跑在同一台机器上，发布端逻辑固定，调度和资源竞争仍可能波动。这里的绝对延迟只适用于这次同机实验。</p></section>"""
    for name, label, note in figures:
        content += f'<section id="{name}"><h2>{label}</h2><p>{note}</p>'
        content += (
            f'<a href="{name}.png"><img src="{name}.png" alt="{label}"></a></section>'
        )
    content += """<section id="data"><h2>逐轮数据</h2>
    <p>延迟单位 µs，速率单位条/秒，CPU 以一个逻辑核为 100%。Qbook 进程包含 Feed、接收 I/O、Book、Writer 等线程。双方合计才包含发布进程。这里只汇总状态为 OK 的轮次。其余状态和预检单独列在下方。点击图可查看大图。</p>"""
    common = [("variant", "版本", None), ("rep", "轮次", None)]
    latency = [
        ("mean_us", "到 Feed 均值", 3),
        ("after_mean_us", "Feed 到 Book 均值", 3),
        ("send_book_mean_us", "到 Book 均值", 3),
        ("send_book99_us", "P99", 3),
        ("send_book999_us", "P99.9", 3),
        ("send_book_max_us", "最大值", 3),
        ("over1ms_n", "> 1 ms", 0),
        ("plan_book999_us", "计划到 Book P99.9", 3),
    ]
    resources = [
        ("sent_s", "已发/s", 1),
        ("received_s", "已收/s", 1),
        ("book_s", "更新/s", 1),
        ("added_s", "Add/s", 1),
        ("feed_cpu", "Feed %", 1),
        ("sub_io_cpu", "接收 I/O %", 1),
        ("book_cpu", "Book %", 1),
        ("writer_cpu", "Writer %", 1),
        ("receiver_cpu", "Qbook %", 1),
        ("sender_cpu", "发送侧 %", 1),
        ("total_cpu", "双方 %", 1),
    ]
    for key, data in groups.items():
        batch = [r for runs in data.values() for r in runs]
        content += f"<details><summary>{condition(key)} · 预热 {key[4]} 秒 · 保护 {key[5]} 秒 · {len(batch)} 轮</summary>"
        content += "<p>从实际发出到订单簿更新，最后一列改用计划时刻作起点。</p>"
        content += table(batch, common + latency)
        content += "<p>同一轮的完成速率与 CPU 开销</p>" + table(
            batch, common + resources
        )
        content += "</details>"
    extra = [r for r in rows if r["phase"] == "smoke" or r["status"].lower() != "ok"]
    if extra:
        content += "<details><summary>未纳入汇总的轮次（含预检）</summary>"
        content += (
            table(
                extra,
                common
                + [
                    ("phase", "工况", None),
                    ("trial", "实验", None),
                    ("status", "状态", None),
                ],
            )
            + "</details>"
        )
    content += """<p>若 trials.csv 中的 packed_slow 非空，slow.csv 只列该轮从发送到 Feed 和到 Book 各自最慢的样本。完整慢消息表保存在服务器本地的 evidence 目录中，图表压缩包不含这些大表。超过 1 ms 的总条数请看 trials.csv 的 over1ms_n。</p>"""
    content += "<nav>" + "".join(f'<a href="{escape(f)}">{escape(f)}</a>' for f in csvs)
    (out / "index.html").write_text(
        content + "</nav></section></main></html>", encoding="utf-8"
    )


def render(out, csvs):
    rows = plot.read(out, "trials")
    groups = collect(rows)
    (normal,) = [k for k in groups if k[0] == "normal"]
    data = groups[normal]
    check("Baseline" in data and len(data) > 1, "缺少常规对照")
    panel(
        out,
        data,
        normal,
        "overview",
        "行情抵达订单簿，值得多用多少 CPU？",
        [
            ("send_book_mean_us", "实际发送 → Book   平均值 / µs", 3),
            ("receiver_cpu", "Qbook 进程   CPU / %", 1),
            ("send_book99_us", "实际发送 → Book   P99 / µs", 3),
            ("send_book999_us", "实际发送 → Book   P99.9 / µs", 3),
        ],
    )
    panel(
        out,
        data,
        normal,
        "stages",
        "把时间和 CPU 用量拆开看",
        [
            ("mean_us", "实际发送 → Feed   平均值 / µs", 3),
            ("after_mean_us", "Feed → Book   平均值 / µs", 3),
            ("feed_cpu", "Feed 线程   CPU / %", 1),
            ("sub_io_cpu", "接收 I/O 线程   CPU / %", 1),
        ],
    )
    distribution(out, data, normal)
    workloads(out, groups)
    tail(out, groups)
    figures = [
        (
            "overview",
            "整体延迟与代价",
            "先看实际发送到订单簿更新完成的延迟，再看 Qbook 整个进程消耗的 CPU。右上角不含发送器。",
        ),
        (
            "stages",
            "时间花在哪里",
            "左上图含发送端、TCP 和接收端的交接，右上图从 Feed 收齐消息算到 Book 更新完成。同一轮的两个平均值可以相加，各轮分别取中位数之后就未必相加相等。",
        ),
        (
            "fastest",
            "最快与最慢",
            "先看最小值，再看 P1 和 P5，判断低延迟能覆盖多少行情。第一张表测到 Book，后两张表的终点提前到 Feed 收齐消息。",
        ),
        (
            "workloads",
            "不同负载",
            "低负载每轮只有 4,000 条，P99.9 容易波动。突发时，组内消息共用计划发送时刻。把起点从实际发送往前挪到计划发送，就能看到发送前排队也算进去后的延迟。",
        ),
        (
            "rounds",
            "逐轮波动",
            "中位数容易掩盖偶发停顿。看过最慢一条后，再看看同一轮还有多少条超过 1 ms。要判断它们是否集中在一起，可以查看 slow.csv 的序号和时间戳。",
        ),
    ]
    high = [r for r in rows if r["phase"] == "high"]
    if high:
        high_load(out, high)
        figures.insert(
            -1,
            (
                "high",
                "高负载全轮次",
                "这张表保留超出速率容差的轮次。Book 是订单簿更新，Add 是 Writer 追加。窗口内可能补完先前积压的消息，所以完成速率有时会高于发送速率。即使速率合格，也要看右侧的排队和延迟。",
            ),
        )
    long = [k for k in groups if k[0] == "sustain" and groups[k]]
    if long:
        (key,) = long
        sustained(out, groups, normal, key)
        figures.insert(
            1,
            (
                "sustain",
                "长短测对照",
                "同颜色代表同一个版本。白点之间相距越远，说明各轮之间的波动越大。各轮的 P99.9 数字见逐轮波动。",
            ),
        )
    dashboard(out, rows, groups, figures, csvs)
    return ["index.html", *(name + ".png" for name, _, _ in figures)]


def package(out, names):
    """从唯一绘图输入重绘，在归档前后检查文件内容和本地链接。"""
    csvs = sorted(p.name for p in out.glob("*.csv"))
    assets = names + csvs
    if (out / "experiment.json").is_file():
        assets.append("experiment.json")

    class Links(HTMLParser):
        def handle_starttag(self, tag, attrs):
            for k, value in attrs:
                if k in ("src", "href") and not value.startswith("#"):
                    check(value in assets, "缺少图表或数据 " + value)

    with TemporaryDirectory() as tmp:
        scratch = Path(tmp)
        (scratch / "trials.csv").write_bytes((out / "trials.csv").read_bytes())
        check(render(scratch, csvs) == names, "重绘清单不符")
        for name in names:
            check(
                (scratch / name).read_bytes() == (out / name).read_bytes(),
                name + " 重绘不符",
            )
    Links().feed((out / "index.html").read_text(encoding="utf-8"))
    archive = out / "charts-and-data.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name in assets:
            check(not (out / name).is_symlink(), name)
            z.write(out / name, name)
    with zipfile.ZipFile(archive) as z:
        check(z.namelist() == assets and z.testzip() is None, "归档不完整")
        for name in assets:
            check(z.read(name) == (out / name).read_bytes(), name + " 归档内容不符")
    print(len(names) - 1, "PNG", len(csvs), "CSV，离线网页、重绘和压缩包复核通过")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("out", type=Path)
    p.add_argument("--font", type=Path, default=os.getenv("QGATE_FONT"))
    p.add_argument("--bold", type=Path, default=os.getenv("QGATE_BOLD"))
    p.add_argument("--package", action="store_true")
    args = p.parse_args()
    if args.bold:
        plot.font_manager.fontManager.addfont(args.bold)
    plot.setup(args.font)
    names = render(args.out, sorted(f.name for f in args.out.glob("*.csv")))
    if args.package:
        package(args.out, names)
