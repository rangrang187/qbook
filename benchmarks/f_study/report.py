"""只从完成读回的归档数据重绘，不再运行 Qbook。"""

import csv, json, sys, os, math, html, zipfile, statistics, gzip
from pathlib import Path
from inspect_rows import load, grouped, med

root = Path.cwd()
out = root / "results/benchmarks/f-study"
sys.path[:0] = [str(root / "build/e2e-python"), str(root / "build/f-research/pylibs")]
os.environ["MPLCONFIGDIR"] = str(root / "build/f-research/mpl")
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter
import openpyxl as xl
from openpyxl.styles import Alignment, PatternFill, Font
from openpyxl.utils import get_column_letter as letter
from openpyxl.drawing.image import Image

rows = load(out)
groups = grouped(rows)
M = ["market_p999", "writer_p999", "overall_p999"]
LABELS = ["Feed to Book", "Book to Writer Add", "Send to batch"]
ARMS = {
    "io": ["F", "prealloc", "combine", "both", "memfd"],
    "cpu": ["F", "pin3", "avoid3", "pair3", "pair2"],
    "book": ["F", "dispatch", "lookup", "combined"],
}
NAMES = {
    "F": "F 基准",
    "prealloc": "预留文件空间",
    "combine": "批内合并写入",
    "both": "预留并合并",
    "memfd": "内存文件对照",
    "pin3": "Book 固定 3",
    "avoid3": "固定 3，Writer 避开 3",
    "pair3": "固定 3，Writer 避开 3 和 7",
    "pair2": "固定 2，Writer 避开 2 和 6",
    "dispatch": "复用品种查询",
    "lookup": "复用价位与订单查询",
    "combined": "两类查询都复用",
}


def zh(a):
    return " + ".join(NAMES.get(s, s) for s in a.split("+"))


phases = {
    "retry": "队列诊断",
    "io": "文件",
    "cpu": "调度",
    "book": "订单簿",
    "matrix": "负载复核",
    "long": "持续验证",
    "smoke": "试跑",
    "burst": "突发",
    "fast": "低延迟接收",
    "switch": "Perf 调度",
    "stat": "Perf 计数",
}


def save(file, data):
    with (out / file).open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(
            f, fieldnames=list(dict.fromkeys(k for r in data for k in r))
        )
        w.writeheader()
        w.writerows(data)


def read(p):
    with p.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def good(g):
    return [x for x in g if x["status"] == "OK"]


save("trials.csv", rows)
fields = "market_mean market_p50 market_p99 market_p999 market_p9999 market_gt1ms writer_p99 writer_p999 batch_p999 overall_p99 overall_p999 internal_p999 sendbook_p999 write_mean write_max cpu book_cpu bg_cpu book_runq_ms_s record_peak".split()
summary = []
for (ph, rate, arm), group in sorted(groups.items()):
    ok = good(group)
    if ph == "long":
        ok = [r for r in ok if sum(
            x["phase"] == ph and x["idx"] == r["idx"] and x["rate"] == rate
            and x["status"] == "OK" for x in rows) == 2]
    d = dict(
        phase=ph, rate=rate, arm=arm, label=zh(arm), passed=len(ok), total=len(group)
    )
    d.update({k: med(ok, k) if ok else None for k in fields})
    summary.append(d)
save("summary.csv", summary)
navy = "#152e49"
blue = "#1a68af"
green = "#008365"
red = "#c14821"
gray = "#607283"
plt.rcParams.update(
    {
        "font.size": 10,
        "axes.labelcolor": navy,
        "text.color": navy,
        "xtick.color": gray,
        "ytick.color": navy,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.spines.left": False,
        "axes.spines.bottom": False,
    }
)


def top(fig, title, desc):
    fig.text(0.024, 0.948, title, size=20, weight="bold", va="top")
    fig.text(0.024, 0.889, desc, size=11, color=gray, va="top")


def export(fig, name):
    fig.savefig(out / (name + ".png"), dpi=156)
    plt.close(fig)


def screen(rate):
    keys = [(ph, arm) for ph, arms in ARMS.items() for arm in arms]
    seq = [groups.get((p, rate, a), []) for p, a in keys]
    if not all(seq):
        return
    fig, axes = plt.subplots(1, 3, figsize=(15.5, 9))
    top(
        fig,
        "Qbook   /   Three independent tests   /   " + f"{rate:,} events per second",
        "P99.9 in microseconds  ·  Log scale, lower is better  ·  Each dot is a 10-second run  ·  Numbers show the median of qualifying runs",
    )
    fig.subplots_adjust(left=0.15, right=0.97, top=0.785, bottom=0.105, wspace=0.27)
    labs = [
        "I/O    F",
        "Reserve",
        "Coalesce",
        "Both",
        "Memory file",
        "CPU    F",
        "Book on 3",
        "Writers off 3",
        "Off 3 + 7",
        "Off 2 + 6",
        "BOOK    F",
        "Dispatch",
        "Lookup",
        "Combined",
    ]
    for idx, (a, key, title) in enumerate(zip(axes, M, LABELS)):
        a.set_title(title, loc="left", fontsize=14, pad=16, weight="bold")
        a.set_xscale("log")
        allv = [x[key] for g in seq for x in g]
        x = min(allv) * 0.85
        y = max(allv) * 1.16
        z = (y / x) ** 0.45
        a.set_xlim(x, y * z)
        a.set_ylim(len(seq) - 0.5, -0.5)
        for j, g in enumerate(seq):
            c = blue if keys[j][1] == "F" else green
            if c == blue:
                a.axhspan(j - 0.45, j + 0.45, color="#eaf3fb")
            v = [o[key] for o in g]
            a.plot([min(v), max(v)], [j, j], c="#a7b6c3", lw=2, zorder=1)
            for o in g:
                ok = o["status"] == "OK"
                a.scatter(
                    o[key],
                    j,
                    s=36,
                    color=c if ok else red,
                    marker="o" if ok else "x",
                    zorder=3,
                )
            val = med(good(g), key) if good(g) else None
            a.text(
                y,
                j,
                f"{val:,.2f}" if val is not None else "N/A",
                color=c,
                va="center",
                weight="bold" if c == blue else "normal",
            )
        a.set_yticks(range(len(seq)), labs if idx == 0 else [""] * len(seq))
        ticks = [x * (y / x) ** (j / 3) for j in range(4)]
        a.set_xticks(ticks, [f"{v:,.1f}" for v in ticks])
        a.minorticks_off()
        a.tick_params(length=0, pad=6)
        a.grid(axis="x", color="#dbe3eb")
        a.set_axisbelow(True)
    fig.text(
        0.025,
        0.028,
        "Blue rows are fresh F baselines for each group.   Red crosses failed pacing checks.   A memory file is diagnostic only.   All paths end before fsync.",
        color=gray,
    )
    export(fig, "screen_" + str(rate))


for rate in (100000, 1250000):
    screen(rate)
pairs = []
for rate in sorted({k[1] for k in groups if k[0] == "long"}):
    ref = {x["idx"]: x for x in groups.get(("long", rate, "F"), [])}
    for x in rows:
        if (
            x["phase"] != "long"
            or x["rate"] != rate
            or x["arm"] == "F"
            or x["idx"] not in ref
        ):
            continue
        r = ref[x["idx"]]
        pair = dict(
            rate=rate,
            idx=x["idx"],
            arm=x["arm"],
            eligible=r["status"] == x["status"] == "OK",
        )
        for k in fields:
            pair[k + "_F"] = r[k]
            pair[k + "_new"] = x[k]
            pair[k + "_delta_pct"] = (x[k] / r[k] - 1) * 100 if r[k] else None
        pairs.append(pair)
if pairs:
    save("pairs.csv", pairs)
    fig, axes = plt.subplots(2, 2, figsize=(17, 8.6))
    top(
        fig,
        "Qbook   /   Paired 60-second runs",
        f"F vs. {pairs[0]['arm']}   ·   {pairs[0]['rate']:,} events/s   ·   Paired runs   ·   Each line joins one pair   ·   Lower is better",
    )
    fig.subplots_adjust(
        top=0.78, left=0.075, right=0.985, bottom=0.09, wspace=0.23, hspace=0.57
    )
    for a, k, title in zip(
        axes.flat,
        ["market_p99", *M],
        ["Feed to Book   /   P99"] + [x + "   /   P99.9" for x in LABELS],
    ):
        a.set_title(title + " (µs)", loc="left", weight="bold", pad=12)
        a.grid(axis="y", color="#dbe3eb")
        vals = [x[k + p] for x in pairs for p in ["_F", "_new"]]
        log = max(vals) > min(vals) * 6
        if log:
            a.set_yscale("log")
        for j, p in enumerate(pairs, 1):
            if not p["eligible"]:
                a.axvspan(j - 0.4, j + 0.4, color="#ffeddf")
            v1, v2 = p[k + "_F"], p[k + "_new"]
            a.plot([j - 0.17, j + 0.17], [v1, v2], color="#96aabb", lw=2)
            for v, u, c in ((v1, j - 0.17, blue), (v2, j + 0.17, green)):
                a.scatter(u, v, c=c, s=42, zorder=3)
                a.annotate(
                    f"{v:,.1f}",
                    (u, v),
                    xytext=(0, 9 if v == max(v1, v2) else -14),
                    textcoords="offset points",
                    ha="center",
                    color=c,
                    fontsize=9,
                )
        a.set_xticks(range(1, len(pairs) + 1), ["Pair " + str(p["idx"]) for p in pairs])
        a.margins(x=0.08, y=0.22)
        a.tick_params(length=0, pad=7)
        if log:
            a.set_ylabel("Log scale")
    fig.text(0.04, 0.018, "Blue, left = F", weight="bold", color=blue)
    fig.text(0.23, 0.018, "Green, right = candidate", weight="bold", color=green)
    fig.text(
        0.53,
        0.018,
        "Peach background = excluded from paired inference due to pacing",
        color=gray,
    )
    export(fig, "pairs")
# 按实际产物导出工作簿。保留未达标轮次，筛查时不可将不同方向的 F 混作独立重复。
wb = xl.Workbook()
wb.remove(wb.active)


def sheet(name, data):
    ws = wb.create_sheet(name)
    for r in data:
        ws.append(list(r))
    ws.freeze_panes = "C2" if name != "读图" else "B2"
    ws.sheet_view.showGridLines = False
    ws.auto_filter.ref = ws.dimensions
    for row in ws:
        for cell in row:
            head = cell.row == 1
            cell.font = Font(
                name="Microsoft YaHei",
                size=10,
                bold=head,
                color="FFFFFF" if head else "173353",
            )
            cell.fill = PatternFill(
                "solid",
                fgColor=(
                    "173353" if head else ("EAF3F8" if cell.row % 2 == 0 else "F7FAFB")
                ),
            )
            cell.alignment = Alignment(
                vertical="center", wrap_text=(name == "读图" or head)
            )
            if isinstance(cell.value, float):
                cell.number_format = "#,##0.000"
            if cell.value in ["OFF_TARGET", "LATE"]:
                cell.fill = PatternFill("solid", fgColor="FFDABE")
        ws.row_dimensions[row[0].row].height = (
            38 if row[0].row == 1 or name == "读图" else 21
        )
    for j, col in enumerate(ws.columns, 1):
        ws.column_dimensions[letter(j)].width = min(
            46,
            max(
                15,
                max(
                    len(str(cell.value))
                    for cell in col
                    if not isinstance(cell.value, float)
                )
                + 3,
            ),
        )
    if name == "读图":
        ws.column_dimensions["B"].width = 105
    return ws


sheet(
    "读图",
    [
        ["Qbook · F", "实验说明"],
        [
            "配对怎么看",
            "请优先查看配对中位数与胜次。达标配对同时要求两边速率合格，全部配对包含原始异常。lower 是候选值更小的组数。",
        ],
        [
            "长测",
            "相同输入、两次独立运行组成一对。各版取每对相同口径后分别求中位数。长测仅统计双方均合格的配对。另见全部配对与逐轮原值。",
        ],
        [
            "追查停顿",
            "长批写与停顿对齐中 elapsed_ms 为单次批写，gap_ms 为有行情可处理时订单簿两次更新间隔。unadded 包含在途记录。",
        ],
        [
            "档案完整性",
            "第三组 F 初次结束后校验中断，记录已独立读回。缺逐笔时间，已排除并重跑。io_uring_setup 权限不足，未测试。",
        ],
        [
            "最关心的指标",
            "market 是 Feed 收到完整行情到 Book 更新结束。sendbook 还包括从发送端到 Feed 的时间。",
        ],
        [
            "Writer 的两段时间",
            "writer 指 Book 更新到 Writer Add 返回。batch 指 Book 更新到这条记录所属批次完成，含等批、排队、编码压缩和写入。",
        ],
        [
            "整体延迟",
            "overall 指发送器实际发送到批写完成。internal 从 Feed 收到开始计时。写入以交给系统为界，未测断电安全。各列分位数不能相加。",
        ],
        [
            "读数",
            "延迟单位为微秒，p999 是 P99.9。write 为后台单次批写耗时。组件表的单位为纳秒。每组汇总取合格轮次的中位数。",
        ],
        [
            "工作负载",
            "Release，同机 TCP，MBO 种子 42，100 个品种，每轮初始 10 万张订单。常规预热 2 秒、计时 10 秒，长测 5 和 60 秒，均有 2 秒保护。",
        ],
        [
            "筛查条件",
            "实际逐秒发送与全窗各阶段平均完成速率在目标 ±1% 内，末秒发送迟到中位数较首秒增加不超过 1 ms。未达标单列。",
        ],
        [
            "CPU 和积压",
            "100% 表示一个逻辑 CPU。两个 peak 是每 100 ms 在途数差的采样峰值。runq_ms_s 表示每秒可运行但未拿到 CPU 的毫秒数。",
        ],
        [
            "文件",
            "prealloc 对订单、撤单、成交分别预留 256、128、64 MiB。combine 每批结束前刷出 64 KiB 缓冲。memfd 收尾另行导出，不能用其关闭耗时比较。",
        ],
        [
            "计数",
            "writes_s 是整个服务的写调用速率，含其他线程。write_mib_s 是进程 I/O 记账。它们不能直接代表 Parquet 写调用次数或盘片速度。",
        ],
        [
            "核对",
            "verified 含初始化、预热和保护窗。试跑、Perf 与主比较分开。图表留空或 N/A 代表不具备可比数据。",
        ],
        *[[k, v] for k, v in NAMES.items()],
    ],
)
hdr = [
    "阶段",
    "速率（条/s）",
    "设置",
    "入选 / 总轮次",
    "接收→更新 均值",
    "接收→更新 P99",
    "接收→更新 P99.9",
    "更新→Add P99.9",
    "更新→批完成 P99.9",
    "发送→批完成 P99.9",
    "接收→批完成 P99.9",
    "批写平均",
    "CPU %",
    "Book 等 CPU ms/s",
]
sheet(
    "延迟对照（微秒）",
    [hdr]
    + [
        [
            phases.get(r["phase"], r["phase"]),
            r["rate"],
            r["label"],
            f"{r['passed']} / {r['total']}",
            *[
                r[k]
                for k in "market_mean market_p99 market_p999 writer_p999 batch_p999 overall_p999 internal_p999 write_mean cpu book_runq_ms_s".split()
            ],
        ]
        for r in summary
    ],
)
if pairs:
    sheet(
        "长测配对（微秒）",
        [["组", "方案", "达标", "统计口径", "F", "候选", "变化 % 负值为下降"]]
        + [
            [
                p["idx"],
                zh(p["arm"]),
                p["eligible"],
                k,
                p[k + "_F"],
                p[k + "_new"],
                p[k + "_delta_pct"],
            ]
            for p in pairs
            for k in fields
        ],
    )


def importcsv(path, title):
    with path.open(encoding="utf-8-sig") as f:
        data = list(csv.reader(f))

    def val(x):
        try:
            return float(x) if "." in x else int(x)
        except ValueError:
            return x

    sheet(title, [[val(x) for x in line] for line in data])


importcsv(out / "trials.csv", "逐轮原值")
if (out / "files.csv").exists():
    importcsv(out / "files.csv", "分文件核对")
if (out / "stalls.csv").exists():
    importcsv(out / "stalls.csv", "长批写与停顿对齐")
if (out / "comparison.csv").exists():
    importcsv(out / "comparison.csv", "配对中位数与胜次")
importcsv(out / "book/component_medians_ns.csv", "组件汇总（纳秒）")
importcsv(out / "book/component.csv", "组件原值（纳秒）")
tail = []
for r in rows:
    p = out / r["name"] / "tail.csv"
    if p.exists():
        for x in read(p):
            tail.append(dict(name=r["name"], **x))
if tail:
    save("tail.csv", tail)
    importcsv(out / "tail.csv", "慢行情前序积压")
for name in ["retry", "gaps_live"]:
    combined = []
    for p in sorted(out.glob("*/" + name + ".csv")):
        for entry in read(p):
            combined.append(dict(trial=p.parent.name, **entry))
    if combined:
        save(name + ".csv", combined)
        importcsv(out / (name + ".csv"), "队列重试" if name == "retry" else "Book 停顿")
for key in ("slow", "stat"):
    records = []
    for p in out.glob("*/perf/" + key + ".csv"):
        for x in read(p):
            records.append({"trial": p.parents[1].name, **x})
    if records:
        save("perf_" + key + ".csv", records)
        importcsv(out / ("perf_" + key + ".csv"), "Perf " + key)
imgs = [
    p
    for p in [
        out / "pairs.png",
        out / "screen_100000.png",
        out / "screen_1250000.png",
        out / "book/component.png",
    ]
    if p.exists()
]
from extra import plots, anomaly

imgs.extend(anomaly(out, top, export))
imgs.extend(plots(out, groups, top, export))
for p in imgs:
    ws = wb.create_sheet(p.stem)
    pic = Image(p)
    pic.height = int(pic.height * 1120 / pic.width)
    pic.width = 1120
    ws.add_image(pic, "B2")
wb.save(out / "Qbook-F.xlsx")
test = xl.load_workbook(out / "Qbook-F.xlsx", read_only=True)
assert test["逐轮原值"].max_row == len(rows) + 1
test.close()
with zipfile.ZipFile(out / "F-data.zip", "w", compression=zipfile.ZIP_DEFLATED) as z:
    for p in [
        *out.glob("*/waits.csv"),
        *out.glob("*/production.yaml"),
        *out.glob("*/perf/meta.json"),
        *out.glob("interrupted/note.txt"),
        *imgs,
        *out.glob("*.csv"),
        *out.glob("*.xlsx"),
        out / "environment.txt",
        *out.glob("book/*.csv"),
        *out.glob("book/*.txt"),
        *out.glob("*/windows.csv"),
        *out.glob("*/perf/*.csv"),
        *out.glob("*/row.json"),
    ]:
        z.write(p, p.relative_to(out))
with zipfile.ZipFile(out / "F-data.zip") as z:
    assert z.testzip() is None
print(
    len(rows),
    sum(r["verified"] for r in rows),
    "verified",
    len(good(rows)),
    "on target",
)
