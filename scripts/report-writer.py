"""从逐轮统计重绘，保留所有过载点。调用 python3 scripts/report-writer.py 结果根目录 输出目录。"""

import argparse, base64, csv, html, json, statistics
from pathlib import Path
from collections import defaultdict
from writer_analysis import archive, check, packet, write
from writer_profile import collapse
from writer_plot import flame, preview
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


def load(root):
    env = packet(root / "environment.json")
    trials = []
    for f in sorted(root.glob("*/checked")):
        m = archive(f.parent)
        if (f.parent / "cleanup.json").exists():
            check((f.parent / "preview.svg").read_text() == preview(m), "预览不一致")
        if m["status"] != "VALID" and m["mode"] != "cal":
            check(
                len(list(f.parent.rglob("*.parquet"))) == 5
                and (m["mode"] != "timed" or (f.parent / "times.zst").is_file()),
                "异常证据缺失",
            )
        m["phase"] = m["trial"].split("-")[0]
        trials.append(m)
    return env, sorted(trials, key=lambda m: (m["rate"], m["trial"]))


def table(path, trials):
    rows = []
    for m in trials:
        row = {k: v for k, v in m.items() if isinstance(v, (str, int, float))}
        for name in ("latency_us", "flush_us"):
            for k, v in m.get(name, {}).items():
                for metric in ("mean", "p50", "p95", "p99", "p999", "max", "n"):
                    row[f"{name}_{k}_{metric}"] = v[metric]
        row.update(m.get("perf", {}))
        row["failure_flags"] = ",".join(m.get("reasons", []))
        rows.append(row)
    cols = list(dict.fromkeys(k for x in rows for k in x))
    with path.open("x") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def group(trials, phase):
    out = defaultdict(list)
    for m in trials:
        if m["phase"] in phase:
            out[m["rate"]].append(m)
    return dict(sorted(out.items()))


def med(ms, key):
    return statistics.median(key(x) if callable(key) else x[key] for x in ms)


def lat(key, p):
    return lambda m: m["latency_us"][key][p]


def charts(out, groups, base, e2e):
    plt.rcParams.update(
        {
            "font.family": "DejaVu Sans",
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.edgecolor": "#bfccd2",
            "axes.titleweight": "bold",
            "axes.titlecolor": "#143452",
            "axes.labelcolor": "#314c68",
            "xtick.color": "#324960",
            "ytick.color": "#324960",
        }
    )
    colors = ["#00766e", "#dd5940", "#4956ad", "#b57a0c", "#9e4979"]

    def start(title, subtitle):
        fig, ax = plt.subplots(2, 2, figsize=(13, 8.4))
        fig.suptitle(
            title, x=0.063, y=0.975, ha="left", weight="bold", size=19, color="#112f48"
        )
        fig.text(0.063, 0.916, subtitle, fontsize=10, color="#536d78")
        return fig, ax.flat

    def series(ax, g, key, label, i, scale=1, ls="-"):
        ax.plot(
            np.array(list(g)) / 1e6,
            [med(ms, key) * scale for ms in g.values()],
            marker="o",
            markersize=5,
            color=colors[i],
            label=label,
            linewidth=2,
            linestyle=ls,
        )

    def finish(fig, axs, name, titles):
        for ax, (title, unit) in zip(axs, titles):
            ax.set_title(title, loc="left", pad=10)
            ax.set_xlabel("Offered rate (million events/s)")
            ax.set_ylabel(unit)
            ax.grid(axis="y", color="#d8e0e8", alpha=0.7)
            ax.legend(loc="best", fontsize=8, frameon=False)
            ax.set_axisbelow(True)
        fig.tight_layout(rect=(0.01, 0.01, 0.99, 0.91), pad=2.0)
        fig.savefig(out / name, dpi=135)
        plt.close(fig)

    fig, axs = start(
        "Writer    /    Load and response",
        "Release   ·   medians across all runs, including overload   ·   timed = per-event probes   ·   base = production library",
    )
    series(axs[0], groups, "rate", "Target", 2, 1e-6, "--")
    series(axs[0], groups, "added", "Add (timed)", 0, 1e-6)
    series(axs[0], groups, "accepted", "Admitted (timed)", 1, 1e-6, ":")
    if base:
        series(axs[0], base, "added", "Add (base)", 3, 1e-6)
    for i, k in enumerate(["mean", "p99", "p999"]):
        series(
            axs[1], groups, lat("component", k), ["Mean", "P99", "P99.9"][i], i, 0.001
        )
    series(axs[2], groups, "writer_cpu", "Writer (timed)", 0)
    if base:
        series(axs[2], base, "writer_cpu", "Writer (base)", 3)
    if e2e:
        series(
            axs[2],
            e2e,
            lambda m: statistics.mean(s["writer_cpu"] for s in m["resources"]),
            "E2E Writer",
            2,
            1,
            "--",
        )
    series(axs[3], groups, "peak", "Sample peak (timed)", 0)
    if base:
        series(axs[3], base, "peak", "Sample peak (base)", 3)
    axs[3].axhline(16384, label="Queue slots", color="#bc5444", linestyle="--")
    finish(
        fig,
        axs,
        "overview.png",
        [
            ("A    Throughput", "million events/s"),
            ("B    First push attempt to Add", "ms"),
            ("C    Writer CPU", "% of one CPU"),
            ("D    In-flight estimate", "events"),
        ],
    )
    fig, axs = start(
        "Writer    /    Resource pressure and latency",
        "Process RSS includes the producer and timing buffers. Write accounting and physical device activity cover different boundaries.",
    )
    for i, k in enumerate(["queue_hi", "component", "batch"]):
        series(
            axs[0], groups, lat(k, "p99"), ["Queue upper", "Add", "Batch"][i], i, 0.001
        )
    axs[0].set_yscale("log")
    series(axs[1], groups, "wait_pct", "Full-queue wait", 1)
    series(axs[2], groups, "rss_mib", "Process (timed)", 0)
    if base:
        series(axs[2], base, "rss_mib", "Process (base)", 3)
    series(axs[3], groups, "writes_mib_s", "Process", 0)
    if all(m.get("device_mib_s") is not None for ms in groups.values() for m in ms):
        series(axs[3], groups, "device_mib_s", "Device (shared)", 2)
    finish(
        fig,
        axs,
        "resources.png",
        [
            ("A    P99 latency", "ms, log scale"),
            ("B    Producer backpressure", "% of window"),
            ("C    Sampled peak RSS", "MiB"),
            ("D    Write activity", "MiB/s"),
        ],
    )


def fmt_table(headers, rows):
    def cells(tag, row):
        return (
            "<tr>"
            + "".join(f"<{tag}>{html.escape(str(x))}</{tag}>" for x in row)
            + "</tr>"
        )

    return (
        '<div class="scroll"><table>'
        + cells("th", headers)
        + "".join(cells("td", row) for row in rows)
        + "</table></div>"
    )


def label(x):
    return f"{x/10000:g} 万"


def image(path):
    return (
        '<img alt="'
        + path.name
        + '" src="data:image/png;base64,'
        + base64.b64encode(path.read_bytes()).decode()
        + '">'
    )


def timeline(root, out, m):
    """对齐真实时间、计划延迟、批写和设备 I/O，避免把计划序号当成实际时间。"""
    d = root / m["trial"]
    start = m["origin"] + m["warm"] * 10**9

    def read(path):
        with (d / path).open() as f:
            return list(csv.DictReader(f))

    q = read("points.csv")
    rs = read("resources.csv")

    def time(v, key="time"):
        return (int(v[key]) - start) / 1e9

    def diff(v, k):
        return np.diff([int(i[k]) for i in v])

    fig, axs = plt.subplots(4, 1, figsize=(13, 10), sharex=True)
    fig.suptitle(
        f'Writer   /   {m["rate"]:,} per second   ·   {m["seconds"]} s',
        x=0.075,
        ha="left",
        weight="bold",
        color="#143452",
    )
    t = np.array([time(x, "t") for x in q])
    axs[0].plot(
        t,
        [int(x["in"]) - int(x["out"]) for x in q],
        c="#00766e",
        label="Accepted minus completed",
    )
    axs[0].axhline(16384, c="#cf522d", linestyle="--", label="Queue slots")
    axs[1].plot(
        t[1:], diff(q, "cpu") / diff(q, "t") * 100, label="Writer CPU", c="#4b5fac"
    )
    axs[1].plot(
        t[1:],
        diff(q, "wait") / diff(q, "t") * 100,
        label="Producer retry wait",
        c="#e87936",
    )
    axs[2].plot(
        [time(x) for x in rs][1:],
        diff(rs, "writes") * 1e9 / diff(rs, "time") / 2**20,
        label="Process write accounting",
        color="#00766e",
    )
    if int(rs[0]["device"]) >= 0:
        axs[2].plot(
            [time(x) for x in rs][1:],
            diff(rs, "device") * 1e9 / diff(rs, "time") / 2**20,
            label="Device (shared)",
            color="#d66c42",
        )
    x = []
    y = []
    with (d / "batches.csv").open() as file:
        for b in csv.DictReader(file):
            if 0 <= time(b, "table") <= m["seconds"]:
                x.append(time(b, "table"))
                y.append((int(b["write"]) - int(b["table"])) / 1e6)
    axs[3].scatter(x, y, s=2, color="#443f83", label="WriteTable")
    axs[3].set_yscale("log")
    for ax, k in zip(axs, ["Records", "% over 100 ms", "MiB/s", "ms (log scale)"]):
        ax.legend(loc="upper left", fontsize=9, ncol=2, framealpha=0.85)
        ax.grid(axis="y", alpha=0.25)
        ax.set_ylabel(k)
        ax.set_xlim(0, m["seconds"])
    axs[3].set_xlabel("Elapsed seconds from measurement start")
    fig.tight_layout(rect=(0.01, 0.01, 0.99, 0.956))
    name = m["trial"] + ".png"
    fig.savefig(out / name, dpi=130)
    plt.close(fig)
    return name


def render(root, out):
    env, trials = load(root)
    plan = env["config"]
    main = group(trials, ["main"])
    groups = group(trials, ["main", "refine"])
    base = group(trials, ["baseline"])
    for r in plan["rates"]:
        check(len(main.get(r, [])) == plan["repeats"], "主矩阵不完整")
    e2e = group(
        [
            dict(m, phase="e2e")
            for m in packet(Path(__file__).resolve().parents[1] / plan["e2e"])[
                "trials"
            ].values()
            if m["status"] == "VALID"
        ],
        ["e2e"],
    )
    out.mkdir()
    table(out / "trials.csv", trials)
    charts(out, groups, base, e2e)
    page = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
 <title>qbook · Writer 性能实验</title><style>body{margin:0;background:#f1f6f8;color:#163551;font:16px/1.75 system-ui,sans-serif}main{max-width:1150px;margin:auto;padding:42px 4vw 85px}h1,h2{line-height:1.3}h2{padding-top:20px;border-top:1px solid #c4d5e0;margin-top:32px}small,summary{color:#00756c;font-weight:650}table{background:white;width:100%;border-collapse:collapse;font-size:14px;font-variant-numeric:tabular-nums;text-align:right}th,td{padding:9px;white-space:nowrap;border-bottom:1px solid #d6e3ec}th{color:white;background:#133753}td:first-child,th:first-child{text-align:left}.scroll{overflow:auto}img,iframe{width:100%;margin-top:14px;border:none}summary{cursor:pointer}details{margin-top:12px;padding:14px;background:white}a{color:#006e63;margin-right:16px}iframe{height:750px}</style><main>"""
    page += f"<small>QBOOK &nbsp; / &nbsp; WRITER &nbsp; / &nbsp; RELEASE &nbsp; / &nbsp; {root.name}</small><h1>从入队到 Parquet 批次写入</h1>"
    page += f'<p>同机 MBO，种子 42，100 个品种，队列 16,384，批量 1,024，ZSTD。六档主实验共核验 {sum(m["verified"] for ms in main.values() for m in ms):,} 条原始记录，含初始、预热和保护窗。每轮预热 5 秒、测量 15 秒、同速保护 2 秒。快照单独核验。逐轮先算最近秩，再取各轮中位数。图表保留过载轮，单档全通过才可判为稳定。</p>'
    page += '<nav><a href="#bounds">容量复核</a><a href="#cost">批写成本</a><a href="#perf">Perf 和火焰图</a><a href="#raw">逐轮情况</a></nav>'
    if (root / "findings.txt").is_file():
        for paragraph in (root / "findings.txt").read_text().splitlines():
            tag = "h2" if paragraph.startswith("# ") else "p"
            page += f"<{tag}>{html.escape(paragraph.removeprefix('# '))}</{tag}>"
    page += image(out / "overview.png")
    page += "<h2>带探针的测量结果</h2><p>延迟单位为毫秒，始于首次尝试入队。达到同类记录的批量阈值会在 Add 内同步写批。批写截止到 WriteTable 返回，不代表断电安全。</p>"
    page += fmt_table(
        [
            "输入 / 秒",
            "通过",
            "入队 / 秒",
            "Add / 秒",
            "均值",
            "P99",
            "P99.9",
            "批写 P99",
            "满队列等待 %",
        ],
        [
            [
                label(r),
                f'{sum(x["status"]=="VALID" for x in ms)}/{len(ms)}',
                *[f"{med(ms,k):,.0f}" for k in ["accepted", "added"]],
                *[
                    f"{med(ms,lat(k,p))/1000:.3f}"
                    for k, p in [
                        ("component", "mean"),
                        ("component", "p99"),
                        ("component", "p999"),
                        ("batch", "p99"),
                    ]
                ],
                f'{med(ms,"wait_pct"):.2f}',
            ]
            for r, ms in groups.items()
        ],
    )
    page += "<h3>从计划到完成，哪里开始排队</h3><p>单位为微秒。超过承载能力后，生产者会堵在队列前面。此时计算首个入队尝试到 Add 的延迟，会漏掉尚未开始的工作。因此要同时看计划迟到、成功入队的时间范围与积压。16,385 的估计值可以包含 Writer 已取出但仍在处理的一条记录。</p>"
    page += fmt_table(
        [
            "目标 / 秒",
            "计划迟到 P99",
            "入队 P99 下界",
            "上界",
            "排队 P99 下界",
            "上界",
            "出队到 Add 均值",
            "排空 ms",
            "关闭 ms",
        ],
        [
            [
                label(r),
                *[
                    f"{med(ms,lat(k,p)):,.3f}"
                    for k, p in [
                        ("schedule", "p99"),
                        ("push_lo", "p99"),
                        ("push_hi", "p99"),
                        ("queue_lo", "p99"),
                        ("queue_hi", "p99"),
                        ("writer", "mean"),
                    ]
                ],
                f'{med(ms,"drain_ms"):.2f}',
                f'{med(ms,"close_ms"):,.1f}',
            ]
            for r, ms in groups.items()
        ],
    )
    page += "<h3>与上次 E2E 对照</h3><p>两个实验都按 Warm 5 秒、测量 15 秒、保护 2 秒重复三次。E2E 从实际发送开始，独立组件从首次尝试入队开始。上游竞争、到达节奏与接收时间字段不同，不能直接用两个 P99 相减分摊耗时。</p>"
    page += fmt_table(
        [
            "输入 / 秒",
            "E2E Writer CPU %",
            "独立 CPU %",
            "E2E Add P99 ms",
            "独立 Add P99 ms",
            "E2E 积压峰值",
            "独立积压峰值",
        ],
        [
            [
                label(r),
                f'{med(e2e[r],lambda x:statistics.mean(y["writer_cpu"] for y in x["resources"])):.1f}',
                f'{med(ms,"writer_cpu"):.1f}',
                f'{med(e2e[r],lambda x:x["processing_us"]["p99"])/1000:.3f}',
                f'{med(ms,lat("component","p99"))/1000:.3f}',
                max(m["peak_lag"][1] for m in e2e[r]),
                max(m["peak"] for m in ms),
            ]
            for r, ms in main.items()
            if r in e2e
        ],
    )
    page += image(out / "resources.png")

    page += '<h2 id="bounds">生产库容量与测量成本</h2><p>base 使用原生产库，timed 逐条计时，stat 和 record 分别在原库上计数和采样。短窗开销对照每档正反序各一次。各组使用相同的模拟接收时间。计划速率、入队速率和 Add 完成速率分别记录，排空结束不覆盖窗口失速。</p>'
    checks = group(trials, ["check"])
    page += fmt_table(
        [
            "输入 / 秒",
            "模式",
            "通过",
            "完成 / 秒",
            "Writer CPU %",
            "CPU ns / 记录",
            "队列满等待 %",
        ],
        [
            [
                label(rate),
                mode,
                f'{sum(m["status"]=="VALID" for m in ms)}/{len(ms)}',
                f'{med(ms,"added"):,.0f}',
                *[f"{med(ms,k):.2f}" for k in ["writer_cpu", "cpu_ns", "wait_pct"]],
            ]
            for rate, x in checks.items()
            for mode in ["base", "timed", "stat", "record"]
            if (ms := [m for m in x if m["mode"] == mode])
        ],
    )
    page += "<h3>原生产库复核和 60 秒长窗</h3>"
    page += fmt_table(
        [
            "轮次",
            "测量秒数",
            "判定",
            "Add / 秒",
            "Writer CPU %",
            "峰值积压估计",
            "队列满等待 %",
            "入队重试",
        ],
        [
            [
                m["trial"],
                m["seconds"],
                m["status"],
                f'{m["added"]:,.0f}',
                f'{m["writer_cpu"]:.2f}',
                m["peak"],
                f'{m["wait_pct"]:.2f}',
                m["full_retries"],
            ]
            for m in trials
            if m["phase"] in ("baseline", "confirm")
        ],
    )
    for m in trials:
        if m["phase"] == "confirm" and m["mode"] == "timed":
            page += image(out / timeline(root, out, m))
    page += '<h2 id="cost">每次 Add 的开销差异</h2><p>这里单位为微秒。普通与满批的时间从成功取出后计到 Add 并更新计数后。最后四列细分在测量窗内启动的 Flush，包含探针开销。WriteTable 内部还会编码、压缩和输出，不能把这一列直接当作磁盘等待。</p>'
    page += fmt_table(
        [
            "输入 / 秒",
            "普通均值",
            "触发批写均值",
            "Finish",
            "校验和建表",
            "WriteTable",
            "Reserve",
        ],
        [
            [
                label(r),
                *[f'{med(ms,lat(k,"mean")):.3f}' for k in ("regular", "flush")],
                *[
                    f'{med(ms,lambda m:m["flush_us"][k]["mean"]):.3f}'
                    for k in ("finish", "validate_table", "write_table", "reserve")
                ],
            ]
            for r, ms in groups.items()
        ],
    )
    page += "<h3>相同 400 万条输入，预生成后全速处理</h3><p>先追加 10 万初态。A 含单生产者、真实队列和 Writer，B、C 直接调用 ParquetWriter。C 在计时结束后导出内存结果做同样的文件校验。三组间的差额包含线程、缓存、内存流扩容等影响。</p>"
    comp = [m for m in trials if m["phase"] == "compare"]
    page += fmt_table(
        ["路径", "轮次", "Add / 秒", "含收尾 / 秒", "文件 MiB", "列块压缩比"],
        [
            [
                name,
                len(ms),
                f'{med(ms,"added"):,.0f}',
                f'{med(ms,"with_close"):,.0f}',
                f'{med(ms,"file_bytes")/2**20:.1f}',
                f'{med(ms,"ratio"):.2f}',
            ]
            for key, name in [
                ("burst", "A · Queue"),
                ("file", "B · File"),
                ("memory", "C · Memory"),
            ]
            if (ms := [m for m in comp if m["mode"] == key])
        ],
    )
    page += '<h2 id="perf">Writer 线程硬件计数和用户态 CPU 火焰图</h2><p>按同一计数窗口的完成记录数归一，含快照。IPC 为指令数除以周期数。两组计数分轮采集。通用 cache-misses 不支持。后三列仅代表每千条记录的用户态退休加载未命中，虚拟机零读数不代表物理主机没有未命中。</p>'
    profiles = group(trials, ["profile"])
    details = []
    for rate, ms in profiles.items():
        a = next(m for m in ms if m["mode"] == "stat")
        b = next(m for m in ms if m["mode"] == "cache")
        details.append(
            [
                label(rate),
                *[
                    f"{a[k]:.2f}"
                    for k in (
                        "cycles_record",
                        "instructions_record",
                        "IPC",
                        "branch_miss_pct",
                        "task_ns_record",
                    )
                ],
                int(a["perf"]["context-switches"]),
                *[f"{x:.3f}" for x in b["miss_per_krecord"]],
            ]
        )
    page += fmt_table(
        [
            "输入 / 秒",
            "周期 / 条",
            "指令 / 条",
            "IPC",
            "分支误判 %",
            "CPU ns / 条",
            "上下文切换",
            "L1 / 千条",
            "L2 / 千条",
            "L3 / 千条",
        ],
        details,
    )
    for rate, ms in profiles.items():
        m = next(x for x in ms if x["mode"] == "record")
        d = root / m["trial"]
        # 仅重新生成派生文件。原始 perf.data、script、report 均保留。
        h = collapse(d)
        flame(d)
        page += f'<h3>{label(rate)} 条/秒 · {h["samples"]:,} 个 CPU 样本，{h["ip_only"]} 个仅有指令地址，丢失 {h["lost"]}</h3>'
        page += "<p>叶节点归属表示采样时 CPU 正在哪个模块执行。调用栈占比含该函数的子调用，各行可能重叠。火焰图展示用户态采样，不含睡眠等待，未解析帧只归到可识别的库。</p>"
        page += fmt_table(
            ["范围", "样本", "占比"],
            [
                [k, v, f'{100*v/h["samples"]:.2f}%']
                for k, v in [
                    *h["leaf_modules"].most_common(8),
                    *h["inclusive_and_leaf"].items(),
                ]
            ],
        )
        page += fmt_table(
            ["可辨认的叶函数", "样本", "占比"],
            [
                [k, v, f'{100*v/h["samples"]:.2f}%']
                for k, v in h["leaf_symbols"].most_common()
                if "[unknown]" not in k
            ][:10],
        )
        page += f'<iframe title="Flame Graph" sandbox="allow-scripts" srcdoc="{html.escape((d/"flame.svg").read_text())}"></iframe>'
    page += '<h2 id="raw">逐轮查看曲线与完整性</h2><p>资源中 RSS 为采样的进程峰值，包含生产者、时间戳和 Writer，设备写入包含其他进程。入队至取出的等待以区间保存。缺少探针的轮次不填逐笔延迟。逐轮数值见 trials.csv。</p>'
    for m in trials:
        if m["phase"] in ["main", "refine", "baseline", "confirm", "profile"]:
            page += (
                f'<details><summary>{m["trial"]} · {m["status"]} · 已核验 {m["verified"]:,} 条</summary>'
                + preview(m)
                + "</details>"
            )
    page += "</main></html>"
    (out / "report.html").write_text(page)
    write(
        out / "summary.json",
        [
            {k: v for k, v in m.items() if k not in ("latency_us", "flush_us", "queue")}
            for m in trials
        ],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    render(args.root.resolve(), args.output)
