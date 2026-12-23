"""从已有汇总重绘便于阅读的图。未达标组保留原值，不用于计算同负载改善率。"""

import sys
from pathlib import Path
from statistics import median

from codec_charts import BLUE, GREEN, INK, LINE, MUTED, ORANGE, PALE, Chart, configure
from codec_files import save
from codec_report import replay, service, compare, paired_medians
from stage_reduce import rows


def value(group, key):
    return median(float(r[key]) for r in group)


def side(rows, rate, arm):
    return [r for r in rows if int(r["rate"]) == rate and r["arm"] == arm]


def overview(root, samples, data):
    v3, v9 = [
        next(
            r
            for r in samples
            if r["input"] == "captured" and r["sink"] == "file" and r["variant"] == v and r["codec"] == c
        )
        for v, c in [("V3", "default"), ("V9", "fast")]
    ]
    chart = Chart(
        710,
        "实验总览",
        "Release    /    MBO    /    100 个品种    /    种子 42",
        "改变 5 列的编码，再调低 ZSTD 等级，省下了多少时间？",
        "蓝色是 V3，所有列都建字典。绿色是 V9 快速版，序列号与两个时间戳记差值，订单编号直接存，价格按字节位置拆分。",
    )
    chart.text(30, 125, "01    同一份订单，独立写文件", 14, bold=True)
    chart.text(
        1049,
        125,
        f"每批 1,024 行    /    每轮预热 128 批、测量 2,048 批    /    V3 和 V9 分别取 {v3['reps']}、{v9['reps']} 轮的中位数",
        10.5,
        MUTED,
        "right",
    )
    for j, (k, title, unit) in enumerate(
        [
            ("mean_us", "平均耗时", "µs / 批"),
            ("p99_us", "P99 耗时", "µs / 批"),
            ("mib", "关闭后文件大小", "MiB"),
        ]
    ):
        x = 30 + 344 * j
        chart.rect(x, 145, 332, 121, PALE)
        a, b = v3[k], v9[k]
        chart.text(x + 14, 167, title + "   ·   " + unit, 11, bold=True)
        chart.text(x + 317, 166, f"{b / a - 1:+.1%}", 16, GREEN, "right", True)
        for h, (amount, key, color) in enumerate([(a, "V3", BLUE), (b, "V9", GREEN)]):
            y = 203 + 32 * h
            chart.text(x + 14, y, key, 11, color, bold=True)
            chart.rect(x + 46, y - 6, 176 * amount / max(a, b), 12, color)
            chart.text(x + 317, y, f"{amount:,.2f}", 15, color, "right", True)
    chart.text(30, 297, "02    放回完整服务，按目标速率看每组表现", 14, bold=True)
    chart.text(
        1049,
        297,
        "延迟单位为微秒    /    Book 等待单位为毫秒    /    CPU 按单个逻辑核计",
        10.5,
        MUTED,
        "right",
    )
    chart.header(
        [
            (40, "目标 / 秒", "left"),
            (129, "方案", "left"),
            (250, "达标轮数"),
            (352, "实际发送 / 秒"),
            (467, "订单批写均值"),
            (588, "Book 等待"),
            (700, "接收到更新 P99"),
            (820, "更新到 Add P99"),
            (925, "后台 CPU"),
            (1038, "Writer CPU"),
        ],
        315,
    )
    for i, rate in enumerate([100_000, 1_000_000, 1_250_000]):
        y = 369 + 80 * i
        chart.text(40, y + 15, f"{rate // 10000} 万", 12, INK, bold=True)
        cohort = side(data, rate, "A")
        chart.text(40, y + 31, f"每轮 {int(cohort[0]['seconds'])} 秒", 9.5, MUTED)
        for j, (arm, ver, color) in enumerate([("A", "V3", BLUE), ("B", "V9", GREEN)]):
            r = side(data, rate, arm)
            success = sum(t["rate_ok"] for t in r)
            line = y + 31 * j
            chart.text(129, line, ver, 12, color, bold=True)
            chart.text(
                250,
                line,
                f"{success} / {len(r)}",
                12,
                ORANGE if success < len(r) else color,
                "right",
                True,
            )
            for x, k, fmt in [
                (352, "sent_s", ",.0f"),
                (467, "orders_write_mean_us", ",.1f"),
                (588, "record_block_ms", ",.2f"),
                (700, "market_p99_us", ",.2f"),
                (820, "writer_p99_us", ",.2f"),
                (925, "bg_cpu", ".1f"),
                (1038, "writer_total_cpu", ".1f"),
            ]:
                text = format(value(r, k), fmt) + ("%" if k.endswith("cpu") else "")
                chart.text(x, line, text, 12, color, "right", True)
        chart.rect(30, y + 55, 1020, 0.6, LINE)
    n = sum(r["verified"] for r in data)
    chart.text(
        31,
        608,
        f"共 {len(data)} 轮完整服务，读回核验 {n:,} 条行情，含初始化、预热和保护窗口。各组取逐轮统计量的中位数，橙色说明有未达标轮次。",
        11,
        bold=True,
    )
    labels = []
    for arm, title in [("A", "V3"), ("B", "V9")]:
        numbers = " 和 ".join(f"{r['market_p99_us']:,.2f}" for r in side(data, 1000000, arm))
        labels.append(f"{title} 为 {numbers} µs")
    chart.text(
        31,
        626,
        "100 万条 / 秒时，接收到更新的两轮 P99 分别为    "
        + "，".join(labels)
        + "。原版波动很大，建议同时查看逐轮图。",
        10.7,
        MUTED,
    )
    chart.save(
        root,
        "overview",
        "达标要求发送节奏与接收、更新、Add 的平均速率通过检查，不能据此断定尾延迟达标。表内含全部轮次，未达标组仅用于诊断，不能计算同速提速比例。",
        "Book 等待是正式窗内因 Record Queue 满而重试的累计时间。Writer CPU 合并前、后台。上方文件含预热行组，时间只计 WriteTable，不含关闭。",
        "两组都用相同的前台自旋与后台并行写入。上面是独立回放，下面是完整服务的实时行情，两处写一批订单的时间不需要相同。",
    )


def fill(root):
    data = rows(root / "batch_plans.csv")
    chart = Chart(
        490,
        "低负载的批次等待",
        "完整服务    /    10 万条每秒    /    每组 1 轮    /    毫秒",
        "为什么写一批快了，仍有行情要等约 100 毫秒？",
        "三种记录分别攒够 1,024 条再写。蓝条是到本批最后一条的计划时间差 P99.9，绿点是从计划发送到批写返回的 P99.9，不能相减当成分段耗时。",
    )
    chart.header(
        [
            (40, "文件", "left"),
            (125, "版本", "left"),
            (190, "计划间隔与批写返回   /   ms", "left"),
            (670, "计划间隔"),
            (778, "批写返回"),
            (902, "超过 100 ms"),
            (1039, "总条数"),
        ]
    )
    for i, (k, name) in enumerate([("orders", "订单"), ("cancels", "撤单"), ("trades", "成交")]):
        yy = 165 + i * 82
        chart.text(40, yy + 15, name, 13, INK, bold=True)
        pair = [r for r in data if r["rate"] == "100000" and r["file"] == k]
        for j, arm in enumerate("AB"):
            (r,) = [t for t in pair if t["arm"] == arm]
            x = float(r["planned_span_p999_us"]) / 1000
            z = float(r["due_to_callback_p999_us"]) / 1000
            y = yy + 32 * j
            chart.text(125, y, r["variant"], 12, INK, bold=True)
            chart.rect(190, y - 5, 3.6 * x, 10, BLUE)
            chart.text(190 + 3.6 * z, y, "●", 14, GREEN, "center")
            chart.text(670, y, f"{x:.2f}", 12, BLUE, "right", True)
            chart.text(778, y, f"{z:.2f}", 12, GREEN, "right", True)
            chart.text(
                902,
                y,
                f"{int(r['over_100ms']):,}",
                12,
                ORANGE if int(r["over_100ms"]) else MUTED,
                "right",
                True,
            )
            chart.text(1039, y, f"{int(r['rows']):,}", 12, INK, "right")
        chart.rect(30, yy + 57, 1020, 0.6, LINE)
    chart.save(
        root,
        "fill",
        "按种子 42 重建每条记录的类别与原定发送时间，再与真实批次回调配对。两组都是每轮 4 秒、40 万条，未计算初始化、预热和保护窗口。",
        "计划间隔可与排队或其他工作重叠。批写返回包含上游的延迟与凑批时间。成交占 10%，平均每秒 1 万条，约 102.4 毫秒才能凑满一批。",
    )


def files(root):
    data = rows(root / "by_file.csv")
    chart = Chart(
        564,
        "高负载的后台线程",
        "完整服务    /    目标 125 万条每秒    /    正式窗 15 秒",
        "订单批写变快后，后台还在哪些文件上花时间？",
        "条形表示每类文件的 WriteTable 占正式时间的比例。“重叠”表示 Book 因队列满而受阻时，后台正在写该类文件的累计时间。",
    )
    chart.header(
        [
            (40, "文件", "left"),
            (116, "版本", "left"),
            (191, "占 15 秒的比例", "left"),
            (539, "占窗"),
            (652, "平均每批 / µs"),
            (777, "文件 / MiB"),
            (902, "重叠 / ms"),
            (1039, "上批等待 / ms"),
        ]
    )
    for i, (k, name) in enumerate(
        [("orders", "订单"), ("cancels", "撤单"), ("trades", "成交"), ("books", "快照")]
    ):
        y = 164 + i * 79
        chart.text(40, y + 17, name, 12.5, bold=True)
        for j, (arm, color) in enumerate([("A", BLUE), ("B", GREEN)]):
            group = [r for r in side(data, 1_250_000, arm) if r["file"] == k]
            assert len(group) == 4
            line = y + 31 * j
            chart.text(116, line, group[0]["variant"], 12, color, bold=True)
            occ = value(group, "pct_of_window")
            chart.rect(191, line - 5, 4.65 * occ, 10, color)
            chart.text(539, line, f"{occ:.2f}%", 12, color, "right", True)
            times = [float(r["mean_us"]) for r in group if r["mean_us"]]
            chart.text(
                652,
                line,
                f"{median(times):,.2f}" if len(times) == len(group) else "—",
                12,
                color,
                "right",
            )
            chart.text(777, line, f"{value(group, 'file_bytes') / 2**20:,.2f}", 12, color, "right")
            for x, col in [(902, "block_overlap_ms"), (1039, "previous_drain_ms")]:
                chart.text(x, line, f"{value(group, col):,.2f}", 12, color, "right", True)
        chart.rect(30, y + 54, 1020, 0.6, LINE)
    chart.save(
        root,
        "by_file",
        "“重叠”是两个时间段的交集，不能单凭它证明因果。“上批等待”记录前台等待上一个批次交接完成的时间，按上一个文件归类。",
        "文件大小包括初始化、预热、保护窗口与文件尾。快照可能到关闭时才写，横线表示窗内没有完整观测。MBO 没有 L2 行情，空文件大小见表格。",
        "两组分别取四轮中位数，包含速率未过的对照轮，仅用于分析时间分布。各项中位数不一定能相加。",
    )


def main(root):
    configure()
    samples, _, _ = replay(root)
    data, _ = service(root)
    save(root / "replay_summary.csv", samples)
    save(root / "service_trials.csv", [{k: v for k, v in r.items() if k != "per_second"} for r in data])
    save(
        root / "service_seconds.csv",
        [
            dict(trial=r["name"], rate=r["rate"], arm=r["arm"], **t)
            for r in data
            for t in r["per_second"]
        ],
    )
    save(root / "matched_pairs.csv", list(paired_medians(compare(data))))
    overview(root, samples, data)
    files(root)
    fill(root)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
