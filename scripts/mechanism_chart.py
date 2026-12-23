"""从逐轮 CSV 生成可直接在编辑器打开的中文对照图，不需要服务器安装中文字体。"""

from html import escape
from statistics import median
from pathlib import Path
import csv


def render(root):
    with (root / "trials.csv").open() as f:
        rows = list(csv.DictReader(f))
    long = [r for r in rows if r["phase"] in ("confirm", "sustain")]
    if not long:
        return
    colors = {"stock": "#536883", "V3+V6": "#395dcb", "V2+V5+V6": "#00796c"}

    def order(r):
        return list(colors).index(r) if r in colors else 3

    long.sort(key=lambda r: (r["phase"], int(r["rep"]), order(r["variant"])))
    bursts = {}
    for row in rows:
        if row["phase"] == "burst" and row["status"] == "OK":
            bursts.setdefault(row["variant"], []).append(row)
    height = 502 + len(long) * 48 + 48 * len(bursts)
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="1360" height="{height}" viewBox="0 0 1360 {height}">',
        "<title>Qbook 同机 TCP · 发布到订单簿更新</title>",
        '<style>text{font-family:"Microsoft YaHei","PingFang SC","Noto Sans CJK SC",sans-serif;font-variant-numeric:tabular-nums}</style>',
        '<rect width="100%" height="100%" fill="white"/>',
    ]
    ink = "#16324b"
    muted = "#49657b"

    def text(x, y, value, size=18, color=ink, bold=False, end=False):
        svg.append(
            f'<text x="{x}" y="{y}" fill="{color}" font-size="{size}" font-weight="{700 if bold else 400}" text-anchor="{"end" if end else "start"}">{escape(str(value))}</text>'
        )

    def rect(x, y, w, h, color):
        svg.append(
            f'<rect x="{x}" y="{y}" width="{w:.3f}" height="{h}" rx="3" fill="{color}"/>'
        )

    def header(y, columns):
        rect(34, y - 27, 1292, 40, "#e8eff4")
        for x, label in columns:
            text(x, y, label, 16, muted, True, x > 80)

    text(
        46,
        40,
        "QBOOK    /    ZEROMQ TCP    /    同机双进程    ·    MBO    ·    每秒 10 万条",
        17,
        muted,
        True,
    )
    text(45, 92, "一条行情从实际发送到订单簿更新，需要多久？", 33, ink, True)
    text(
        46,
        131,
        "每行是一次独立采样。延迟单位为微秒，横条从零开始，越短越快。CPU 包括发送、生成和服务，1 核指一个逻辑 CPU 的时间。",
        17,
        muted,
    )
    text(
        46,
        168,
        "两种组合都让两端 I/O 线程轮询、延后登记可写事件。V3+V6 让 Feed 持续轮询，V2+V5+V6 在队列内部短暂等待。",
        17,
        muted,
    )
    header(
        220,
        [
            (48, "方案"),
            (310, "时长与轮次"),
            (439, "最低"),
            (558, "平均"),
            (856, "P99"),
            (996, "P99.9"),
            (1180, "超过 1 ms 的条数"),
            (1300, "CPU 核数"),
        ],
    )
    max99 = max(
        [float(r["send_book99_us"]) for r in long if r["status"] == "OK"] + [0.001]
    )
    y = 266
    for r in long:
        v = r["variant"]
        color = colors.get(v, ink)
        if int(r["rep"]) % 2 == 0 or r["phase"] == "sustain":
            rect(
                34,
                y - 30,
                1292,
                47,
                "#f4f7fa" if r["phase"] == "confirm" else "#e6f5f1",
            )
        text(48, y, "原版" if v == "stock" else v, 18, color, True)
        text(310, y, r["seconds"] + " 秒   #" + r["rep"], 18, muted, end=True)
        if r["status"] == "OK":
            rect(591, y - 14, 168 * float(r["send_book99_us"]) / max99, 13, color)
            for x, key in [
                (439, "send_book_min_us"),
                (558, "send_book_mean_us"),
                (856, "send_book99_us"),
                (996, "send_book999_us"),
            ]:
                text(
                    x,
                    y,
                    f"{float(r[key]):,.3f}",
                    19,
                    color if x == 856 else ink,
                    x in (439, 856),
                    True,
                )
            text(1180, y, f'{int(r["over1ms_n"]):,}', 19, end=True)
            text(1300, y, f'{float(r["total_cpu"])/100:.2f}', 19, end=True)
        else:
            text(442, y, r["status"], 18, "#a23c21", True)
        y += 48
    text(45, y + 18, "换成每毫秒集中发 100 条，结果会怎样？", 25, ink, True)
    text(
        46,
        y + 55,
        "下表取各有效轮的中位数。实际发送从每条消息调用发送函数前开始，计划发送从整批共同的到达时刻开始，包含发送器迟发。",
        17,
        muted,
    )
    y += 107
    header(
        y,
        [
            (48, "方案"),
            (280, "有效轮数"),
            (483, "实际发送 P99"),
            (687, "实际发送 P99.9"),
            (925, "计划发送 P99"),
            (1153, "计划发送 P99.9"),
            (1300, "CPU 核数"),
        ],
    )
    for variant in sorted(bursts, key=order):
        y += 48
        group = bursts[variant]
        text(
            48,
            y,
            "原版" if variant == "stock" else variant,
            18,
            colors.get(variant, ink),
            True,
        )
        text(280, y, len(group), 18, muted, end=True)
        for x, key in [
            (483, "send_book99_us"),
            (687, "send_book999_us"),
            (925, "plan_book99_us"),
            (1153, "plan_book999_us"),
            (1300, "total_cpu"),
        ]:
            value = median(float(r[key]) for r in group)
            text(
                x,
                y,
                f"{value/100:.2f}" if key == "total_cpu" else f"{value:,.3f}",
                19,
                end=True,
            )
    text(
        46,
        y + 77,
        "每轮 30 秒计时 300 万条，60 秒计时 600 万条。单次持续测量用于观察稳定性，不能直接和 30 秒的超时总数比较。",
        16,
        muted,
    )
    svg.append("</svg>")
    (root / "compare.svg").write_text("\n".join(svg), encoding="utf-8")
