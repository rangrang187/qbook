"""从小型时序表和统计值重建 Writer 实验总览图及离线中文数据页。"""

from pathlib import Path
from collections import defaultdict
from statistics import median
import base64, csv, html, json, os
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

INK = "#14314a"
BLUE = "#2b5ab6"
GREEN = "#057767"
ORANGE = "#c45226"
GRAY = "#607788"
palette = dict(
    base=BLUE,
    buffer="#6e86a5",
    handoff="#986d9f",
    defer="#b77045",
    async_=GREEN,
    spin=ORANGE,
)
palette["async"] = GREEN
label = {
    "base": "Sync",
    "spin": "Spin",
    "buffer": "Buffer",
    "handoff": "Handoff",
    "async": "Overlap",
    "defer": "Deferred",
}
cn = {
    "base": "原版同步",
    "spin": "持续自旋",
    "buffer": "同步换缓冲",
    "handoff": "交给后台后等待",
    "async": "前后台并行",
    "defer": "同容量延后写",
}
phases = {
    "detail": "逐笔诊断",
    "idle": "等待策略",
    "split": "写入对照",
    "final": "延长复测",
    "standard": "标准模式",
    "search": "负载筛查",
    "causal": "人工暂停",
}


def table(file, rows):
    cols = list(dict.fromkeys(k for row in rows for k in row))
    with file.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def flatten(m):
    x = {k: v for k, v in m.items() if k not in ("stats", "args", "windows", "exits")}
    for k, stats in m["stats"].items():
        for field, value in stats.items():
            x[k + "_" + field + ("_us" if field != "n" else "")] = value
    return x


def load(root):
    data = [
        flatten(json.loads(p.read_text())) for p in sorted(root.glob("*/summary.json"))
    ]
    table(root / "trials.csv", data)
    groups = defaultdict(list)
    keys = ["phase", "rate", "pause", "burst", "kind", "receive", "stride", "seconds"]
    for row in data:
        groups[tuple(row[k] for k in keys)].append(row)
    stats = []
    for k, rows in groups.items():
        output = dict(zip(keys, k))
        output["runs"] = len(rows)
        output["rates_passed"] = sum(x.get("rate_ok", False) for x in rows)
        output["blocked_runs"] = sum(bool(x.get("record_blocks")) for x in rows)
        for field in rows[0]:
            if field in keys:
                continue
            v = [x.get(field) for x in rows]
            if all(type(y) in (int, float) for y in v):
                output[field] = median(v)
        stats.append(output)
    table(root / "medians.csv", stats)
    return data, stats


def header(title, subtitle):
    fig, axes = plt.subplots(2, 2, figsize=(14.8, 9))
    fig.subplots_adjust(
        top=0.80, bottom=0.115, left=0.105, right=0.915, wspace=0.46, hspace=0.45
    )
    fig.text(
        0.043,
        0.941,
        "QBOOK    /    WRITER     •     RELEASE 0.6.0     /     MBO",
        color=GREEN,
        size=10,
        weight="bold",
    )
    fig.text(0.043, 0.888, title, color=INK, size=21, weight="bold")
    fig.text(0.043, 0.844, subtitle, color=GRAY, size=11)
    for ax in axes.flat:
        ax.set_axisbelow(True)
        ax.spines[:].set_visible(False)
        ax.tick_params(length=0, pad=5, colors=INK)
    return fig, axes.flat


def points(ax, data, kinds, key, title, log=False, factor=1, fmt=",.2f"):
    ax.set_title(title, loc="left", color=INK, size=12, pad=13, weight="bold")
    values = [[m[key] * factor for m in data if m["kind"] == k] for k in kinds]
    for j, k in enumerate(kinds):
        v = values[j]
        y = -j
        c = palette[k]
        ax.scatter(v, np.linspace(y - 0.18, y + 0.18, len(v)), c=c, s=29, alpha=0.52)
        md = median(v)
        ax.scatter(md, y, c=c, edgecolors="white", linewidths=0.8, s=85, marker="D")
        ax.text(
            1.015,
            y,
            format(md, fmt),
            ha="left",
            va="center",
            transform=ax.get_yaxis_transform(),
            size=10,
            color=c,
            weight="bold",
        )
    ax.set_yticks(-np.arange(len(kinds)), [label[k] for k in kinds])
    ax.grid(axis="x", color="#dfe7ed")
    ax.set_ylim(-len(kinds) + 0.45, 0.55)
    if log:
        ax.set_xscale("log")
        low, high = ax.get_xlim()
        if high / low > 100:
            ticks = [x for x in (1, 10, 100, 1000, 10000, 100000) if low <= x <= high]
        elif high / low > 3:
            ticks = [x for x in (10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000) if low <= x <= high]
        else:
            ticks = [x for x in matplotlib.ticker.MaxNLocator(5).tick_values(low,high) if low <= x <= high]
        if len(ticks)<2:
            ticks=np.geomspace(low,high,4)
        ax.set_xticks(ticks, [f"{x:,.3g}" if x<1000 else f"{x:,.0f}" for x in ticks])
        ax.xaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
    else:
        ax.set_xlim(left=0, right=1.07*max(max(v) for v in values))
    ax.tick_params(axis="x", which="both", length=0, labelsize=9)


def split(root, data):
    kinds = ["base", "buffer", "handoff", "defer", "async"]
    for rate in (100000, 1250000):
        rows = [x for x in data if x["phase"] == "split" and x["rate"] == rate]
        if not all(any(x["kind"] == k for x in rows) for k in kinds):
            continue
        fig, axs = header(
            f"Writer strategies at {rate:,} events per second",
            "Dots show independent 4 s runs. Diamonds and right-hand values show medians. CPU is relative to one logical CPU.",
        )
        points(
            axs[0],
            rows,
            kinds,
            "market_p99_us",
            "A    Receive to book update  /  P99 (µs, log)",
            True,
            fmt=",.3f",
        )
        points(
            axs[1],
            rows,
            kinds,
            "writer_p99_us",
            "B    Book update to Add  /  P99 (µs, log)",
            True,
            fmt=",.1f",
        )
        points(
            axs[2],
            rows,
            kinds,
            "batch_p99_us",
            "C    Book update to batch written  /  P99 (ms)",
            factor=0.001,
            fmt=",.3f",
        )
        points(
            axs[3],
            rows,
            kinds,
            "writer_total_cpu",
            "D    Writer + background worker CPU (%)",
            fmt=".1f",
        )
        fig.text(
            0.043,
            0.035,
            "Add can return before the batch is written. Panel C follows each event to its own WriteTable return. No fsync guarantee.",
            color=GRAY,
        )
        fig.savefig(root / f"split-{rate}.png", dpi=146)
        plt.close(fig)


def sustained(root, data, phase):
    rows = [
        x
        for x in data
        if x["phase"] == phase
        and x["rate"] == 1250000
        and x["kind"] in ("base", "async")
    ]
    if not rows:
        return
    fig, axs = header(
        "How long did the book fall behind?",
        "1.25 million events/s   •   "
        + phase
        + "   •   One line per run.   Blue = Sync, green = Overlap.   Each point covers 100 ms.",
    )
    t = [
        "A    Receive to book update  /  P99 (µs, log)",
        "B    Book update to Add  /  P99 (µs, log)",
        "C    Updated, awaiting Add  /  event count",
        "D    Updated, awaiting batch write  /  event count",
    ]
    for i, ax in enumerate(axs):
        for m in rows:
            a = np.loadtxt(root / m["name"] / "windows.csv", delimiter=",", skiprows=1)
            ax.plot(
                (a[:, 0] + (50 if i < 2 else 100)) / 1000,
                a[:, i + 1],
                color=palette[m["kind"]],
                lw=1.25,
                alpha=0.72,
            )
        ax.set_title(t[i], loc="left", color=INK, size=12, weight="bold", pad=12)
        ax.grid(color="#dfe7ed")
        if i < 2:
            ax.set_yscale("log")
        else:
            ax.set_ylim(bottom=0)
        ax.set_xlabel("Elapsed time (s)", color=GRAY)
    fig.text(
        0.043,
        0.028,
        "Latency uses planned event windows, including later completions. Counts are sampled at window end and include in-flight work, excluding snapshots.",
        color=GRAY,
    )
    fig.savefig(root / (phase + "-time.png"), dpi=145)
    plt.close(fig)


def waiting(root, data, quiet):
    groups = [(1000, 0), (100000, 0), (100000, 100), (500000, 0)]
    names = ["1k", "100k", "100k burst", "500k"]
    fig, axs = header(
        "What does continuous polling buy us?",
        "Writer waits 100 µs on empty (blue) vs PAUSE polling (orange). Horizontal axis is the input rate in events/s. Bursts send 100 together every 1 ms.",
    )
    for ax, key, title in zip(
        axs,
        ["writer_p50_us", "writer_p99_us", "market_p99_us", "writer_cpu"],
        [
            "A    Book update to Add  /  P50 (µs, log)",
            "B    Book update to Add  /  P99 (µs, log)",
            "C    Receive to book update  /  P99 (µs, log)",
            "D    Writer CPU (% of one logical CPU)",
        ],
    ):
        g = groups.copy()
        labels = names.copy()
        if key == "writer_cpu":
            g.insert(0, (0, 0))
            labels.insert(0, "Silent")
        for j, k in enumerate(["base", "spin"]):
            for i, (r, b) in enumerate(g):
                v = (
                    [
                        x[key]
                        for x in data
                        if x["phase"] == "idle"
                        and x["rate"] == r
                        and x["burst"] == b
                        and x["kind"] == k
                    ]
                    if r
                    else [x[key] for x in quiet if x["kind"] == k]
                )
                if not v:
                    continue
                c = palette[k]
                x = i + (j - 0.5) * 0.37
                ax.scatter(
                    np.linspace(x - 0.05, x + 0.05, len(v)),
                    v,
                    s=19,
                    color=c,
                    alpha=0.42,
                )
                ax.scatter(x, median(v), color=c, s=50, marker="D")
                ax.annotate(
                    f"{median(v):.2f}",
                    (x, max(v)),
                    (0, 7),
                    textcoords="offset points",
                    ha="center",
                    color=c,
                    fontsize=9,
                    weight="bold",
                )
        ax.set_title(title, loc="left", color=INK, weight="bold", size=12, pad=12)
        ax.set_xticks(range(len(g)), labels)
        ax.grid(axis="y", color="#dfe7ed")
        if key != "writer_cpu":
            ax.set_yscale("log")
        ax.margins(x=0.11, y=0.22)
    fig.text(
        0.043,
        0.037,
        "Diamonds and numbers are medians of independent runs. Faint points show individual trials. Book updates precede record forwarding.",
        color=GRAY,
    )
    fig.savefig(root / "waiting.png", dpi=145)
    plt.close(fig)


def second_plot(root):
    rows = []
    for file in sorted(root.glob("final-*/summary.json")):
        m = json.loads(file.read_text())
        for i in range(m["seconds"]):
            row = {"name": m["name"], "kind": m["kind"], "second": i + 1}
            for k in ("sent", "received", "book", "added"):
                row[k] = m["windows"][k][i]
            row["cumulative_gap"] = sum(m["windows"]["sent"][: i + 1]) - sum(
                m["windows"]["book"][: i + 1]
            )
            rows.append(row)
    if not rows:
        return
    table(root / "seconds.csv", rows)
    fig, axs = header(
        "A steady sender can still leave the order book behind",
        "1.25 million events/s   •   Each line is one run.   Top: completed book updates per second.   Bottom: net events added to the backlog since the start.",
    )
    for j, k in enumerate(["base", "async"]):
        c = palette[k]
        for i in (0, 1):
            ax = axs[2 * i + j]
            ax.set_title(
                label[k]
                + (
                    "   /   Updates per second (millions)"
                    if not i
                    else "   /   Net change in outstanding events (thousands)"
                ),
                loc="left",
                color=INK,
                size=12,
                weight="bold",
                pad=10,
            )
            ax.grid(color="#dfe7ed")
            ax.set_xlabel("Second of measurement", color=GRAY)
            ax.axhline(0 if i else 1.25, color=ORANGE, ls="--", lw=1.5)
            for group in sorted({r["name"] for r in rows if r["kind"] == k}):
                a = [r for r in rows if r["name"] == group]
                ax.plot(
                    [v["second"] for v in a],
                    [(v["cumulative_gap"] / 1000 if i else v["book"] / 1e6) for v in a],
                    color=c,
                    lw=1.9,
                    alpha=0.73,
                    marker="o",
                    markersize=3,
                )
    for j in [0, 2]:
        low, up = zip(*(axs[z].get_ylim() for z in (j, j + 1)))
        for z in (j, j + 1):
            axs[z].set_ylim(min(low), max(up))
    fig.text(
        0.043,
        0.025,
        "Net change = cumulative sends completed minus cumulative Apply completions. Negative values indicate work carried over from warm-up was processed.",
        color=GRAY,
    )
    fig.savefig(root / "seconds.png", dpi=146)
    plt.close(fig)


def final_panel(data):
    rows = sorted(
        (x for x in data if x["phase"] == "final"),
        key=lambda x: x["name"].rsplit("-", 1)[1]
        + ("0" if x["kind"] == "base" else "1"),
    )
    if not rows:
        return ""
    out = [
        '<section><h2>延长复测的六轮原始结果</h2><p>每轮正式测量 1,875 万条。两种版本轮换先后顺序。超过 1 毫秒的占比按接收至更新计算。最后一列只统计在 WriteTable 调用期间前台又完成了多少次 Add，能检验两件事是否真的同时进行。</p><div class="scroll"><table><thead><tr>'
    ]
    out.extend(
        "<th>" + x + "</th>"
        for x in [
            "轮次",
            "版本",
            "接收→更新 P99 ms",
            "P99.9 ms",
            "超过 1 ms",
            "发送→更新 P99 ms",
            "Book 受阻 ms",
            "写入 CPU %",
            "批写 条/秒",
            "重叠 Add 条/秒",
        ]
    )
    out.append("</tr></thead><tbody>")
    for x in rows:
        row = [
            str(int(x["name"][-1]) + 1),
            cn[x["kind"]],
            f"{x['market_p99_us']/1000:.4f}",
            f"{x['market_p999_us']/1000:.4f}",
            f"{x['over_1ms']/x['n']:.3%}",
            f"{x['send_book_p99_us']/1000:.4f}",
            f"{x['record_block_ns']/1e6:,.1f}",
            f"{x['writer_total_cpu']:.1f}",
            f"{x['written_s']:,.0f}",
            f"{x['overlap_s']:,.0f}",
        ]
        out.append("<tr>" + "".join("<td>" + k + "</td>" for k in row) + "</tr>")
    out.append("</tbody></table></div></section>")
    return "".join(out)


def render(root, data, stats, quiet):
    overview = sorted(
        (
            m
            for m in stats
            if m["phase"] in ("final", "split", "idle", "standard", "detail")
        ),
        key=lambda x: (
            ["final", "split", "standard", "idle", "detail"].index(x["phase"]),
            -x["rate"],
            x["burst"],
            list(cn).index(x["kind"]),
        ),
    )

    def num(v):
        if v is None:
            return "—"
        if isinstance(v, int):
            return f"{v:,}"
        return f"{v:,.3f}"

    def row(m):
        fields = [
            phases[m["phase"]],
            f'{m["rate"]:,}' + (" 突发" if m["burst"] else ""),
            cn[m["kind"]],
            str(m["runs"]),
            num(m["market_p99_us"]),
            num(m["market_p999_us"]),
            num(m["send_book_p99_us"]),
            num(m["writer_p99_us"]),
            num(m["batch_p99_us"] / 1000),
            f'{m["writer_total_cpu"]:.1f}',
            f'{m["service_cpu"]:.1f}',
            num(m["record_block_ns"] / 1e6),
            f'{m["written_s"]:,.0f}',
            f'{m["blocked_runs"]}/{m["runs"]}',
        ]
        return "<tr>" + "".join("<td>" + x + "</td>" for x in fields) + "</tr>"

    def image(name):
        return (
            '<img alt="'
            + name
            + '" src="data:image/png;base64,'
            + base64.b64encode((root / (name + ".png")).read_bytes()).decode()
            + '">'
        )

    def card(m):
        return f"""<div class="card"><small>{cn[m['kind']]} · 每秒 125 万条</small>
         <strong>{m['market_p99_us']/1000:,.3f} ms</strong>接收至更新 P99<br>
         写入侧 CPU {m['writer_total_cpu']:.1f}%　·　完成批写 {m['written_s']/10000:.2f} 万条/秒</div>"""

    out = [
        """<!DOCTYPE html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Qbook · Writer 实验数据</title>
<style>
body{background:#f0f5f6;color:#173551;font:16px/1.7 system-ui,sans-serif;margin:0}
main{max-width:1270px;margin:auto;padding:30px 3vw 65px}header{background:#102c47;color:white;padding:28px;border-radius:14px}
h1,h2{line-height:1.3}h1{font-size:clamp(26px,4vw,40px);margin:.4em 0}h2{font-size:23px;margin-top:34px}
section{background:white;border-radius:12px;padding:12px 20px 20px;margin:18px 0}p{max-width:85ch}
a{color:#075e60;margin:0 14px 0 0}nav{margin:18px 0}img{width:100%;display:block;margin:15px auto}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(270px,1fr));gap:18px}
.card{background:#164360;border-radius:10px;padding:18px;font-size:14px}.card:last-child{background:#06685e}
strong{display:block;font-size:34px}small{font-size:14px;letter-spacing:.05em}
.scroll{overflow:auto;max-height:580px}table{font-size:14px;border-collapse:separate;border-spacing:0;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:9px 11px;text-align:right;white-space:nowrap;border-bottom:1px solid #dbe5e9}th{position:sticky;top:0;color:white;background:#11334c}
td:nth-child(3){position:sticky;left:0;background:#e9f3f4;color:#00655f;font-weight:600}th:nth-child(3){left:0;z-index:2}
tr:hover{background:#f6f6e1}details{margin:18px 0}summary{cursor:pointer;color:#00655f;font-weight:600}
</style><main><header><small>QBOOK　/　0.6.0　/　WRITER　·　2026-12-23</small>
<h1>写文件时，下一笔行情要等多久？</h1>
<p>同机 ZeroMQ TCP，Release，low_latency。下面比较每轮预热 5 秒、测量 15 秒、保护 2 秒的独立复测，展示逐轮指标的中位数。</p><div class="grid">"""
    ]
    out.extend(card(x) for x in overview if x["phase"] == "final")
    out.append(
        """</div></header><nav><a href="#s">对照表</a><a href="#b">背压</a><a href="#w">等待</a><a href="#p">并行写入</a><a href="#r">逐轮数据</a></nav>
<section id="s"><h2>先看行情有没有及时更新，再看文件写完没有</h2>
<p>接收至更新从 Feed 收到消息算到订单簿完成更新，发送至更新还包括通信。Add 表示 Writer 已追加这笔记录，异步版这时可能还在写上一批。批写完成追踪这笔记录所属的文件和批次，直到 WriteTable 返回，不保证断电安全。表中后两段都从订单簿更新完成开始算。</p>
<p>横向滑动可查看所有列。每格独立取三轮中位数。表里保留了过载轮，读回成功与目标速率达标分开判断。CPU 的 100% 代表一个逻辑 CPU，写入侧合计前台和后台。受阻轮数指 Book 往 Record Queue 投递时至少失败过一次。吞吐量只统计正式窗口内完成的记录，停机排空不补算吞吐。</p>
<div class="scroll"><table><thead><tr>"""
    )
    out.extend(
        "<th>" + x + "</th>"
        for x in [
            "阶段",
            "条/秒",
            "版本",
            "轮数",
            "接收→更新 P99 µs",
            "同段 P99.9 µs",
            "发送→更新 P99 µs",
            "更新→Add P99 µs",
            "更新→批写 P99 ms",
            "写入 CPU %",
            "服务 CPU %",
            "Book 受阻 ms",
            "批写 条/秒",
            "受阻轮数",
        ]
    )
    out.append(
        "</tr></thead><tbody>"
        + "".join(map(row, overview))
        + "</tbody></table></div></section>"
    )
    out.append(final_panel(data))
    finalists = [x for x in data if x["phase"] == "final"]
    out.append("<section><h2>有多少笔行情慢过 1 毫秒？</h2>")
    for k in ("base", "async"):
        runs = [x for x in finalists if x["kind"] == k]
        if runs:
            total = sum(x["n"] for x in runs)
            slow = sum(x["over_1ms"] for x in runs)
            out.append(f"<p>{cn[k]}共 {total:,} 条，其中 {slow:,} 条超过 1 毫秒，占 {slow/total:.2%}。速率检查通过 {sum(x['rate_ok'] for x in runs)}/{len(runs)} 轮。</p>")
    out.append("<p>这里把每轮笔数相加再算占比。上表的 P99 则先逐轮计算，再取三轮中位数。速率通过不能保证短时间内不排队。每个版本只有三轮，个别轮次差异很大。</p></section>")
    with (root / "per_file.csv").open() as stream:
        byfile = list(csv.DictReader(stream))
    out.append(
        '<section><h2>凑满 1,024 行要多久？</h2><p>每秒 10 万条行情分开写入三个逐笔文件。下表取 15 轮各自中位数的中位数。成交占 10%，所以凑批大约需要 102 毫秒，真正执行 WriteTable 通常不到 1 毫秒。批次间隔可以解释等待的量级，不能当作每笔行情的延迟。</p><div class="scroll"><table><thead><tr><th>文件</th><th>占比</th><th>理论凑满 ms</th><th>实测批次间隔 ms</th><th>WriteTable ms</th></tr></thead><tbody>'
    )
    for f in ("orders.parquet", "cancels.parquet", "trades.parquet"):
        rows = [r for r in byfile if r["file"] == f]
        out.append(
            "<tr><td>"
            + f
            + "</td><td>"
            + rows[0]["share_pct"]
            + "%</td>"
            + "".join(
                "<td>" + num(median(float(r[k]) for r in rows)) + "</td>"
                for k in ("theoretical_ms", "gap_median_ms", "write_median_ms")
            )
            + "</tr>"
        )
    out.append("</tbody></table></div></section>")
    for anchor, title, desc, figs in [
        (
            "b",
            "队列还能吸收多少停顿？",
            "米色区域是人为暂停。沿右上图的绿线看，已更新但还没 Add 的记录越积越多，虚线是第一次放不进队列。此后橙线表示已接收却未更新的行情。下图的 P99 按 20 毫秒分窗，表内比较的是触发后 500 毫秒。",
            ["causal"],
        ),
        (
            "w",
            "空闲时一直轮询，能解决最慢的那批记录吗？",
            "第一张图只改 Writer 的空闲动作。第二张是额外计时的诊断，左侧是入队返回到出队观测的等待下界，中间统计所有记录，右侧只看最慢约 1%。橙色说明等待期间碰到了批次写入。相交不代表整段等待都花在写入上。",
            ["waiting", "idle"],
        ),
        (
            "p",
            "一边写上一批，一边接下一笔",
            "Sync 同步处理。Buffer 换缓冲后仍同步。Handoff 移交后等后台完成。Deferred 允许单线程延后写一批。Overlap 同一时间也只允许一批在后台写，前台可以继续取消息。先看更新到 Add，再对照更新到批写，两个终点能给出很不同的答案。",
            ["split-100000", "split-1250000"],
        ),
        (
            "t",
            "把同一负载的三次复测放在一起看",
            "蓝线是同步，绿线是并行。每条线对应一次独立运行，横轴是正式窗口开始后经过的秒数。上方按原计划发送时间分组，即使一笔消息很晚才处理完，也会回到原来的窗口。下方每隔 100 毫秒统计未完成数量，包含正在处理的记录。",
            ["final-time"],
        ),
        (
            "u",
            "为什么每秒总数对得上，行情还是晚了？",
            "上方是每一秒实际更新的数量，虚线是计划速率。下方是从正式测量开始，累计发送完成数减累计更新数。曲线上升代表欠下更多工作，下降代表在追赶。起点是零，所以负值也可能表示追上了预热时留下的积压。",
            ["seconds"],
        ),
    ]:
        out.append(
            f'<section id="{anchor}"><h2>{title}</h2><p>{desc}</p>'
            + "".join(image(f) for f in figs if (root / (f + ".png")).exists())
            + "</section>"
        )
    out.append(
        """<section id="r"><h2>逐轮复核</h2><p>延迟单位均为微秒。1,000 条/秒的短测有部分未凑满的批次在关闭时才写完，批次延迟受关停影响。正式窗只有 4,000 笔，P99.9 仅供参考。速率检查要求各阶段平均速率偏差不超过 1%，另核查逐秒发送和发送迟到。它允许短暂积压，不能代替尾延迟判断。</p><div class="scroll"><table><thead><tr>"""
    )
    cols = [
        "name",
        "sent_s",
        "book_s",
        "written_s",
        "market_min_us",
        "market_mean_us",
        "market_p50_us",
        "market_p99_us",
        "market_p999_us",
        "market_max_us",
        "send_book_p99_us",
        "over_1ms",
        "record_blocks",
        "overlap_s",
        "writer_total_cpu",
        "close_ms",
    ]
    out.extend(
        "<th>" + k + "</th>"
        for k in [
            "轮次",
            "实际发送/s",
            "更新/s",
            "批写/s",
            "更新 Min",
            "Mean",
            "P50",
            "P99",
            "P99.9",
            "Max",
            "发送→更新 P99",
            "更新超过1ms笔数",
            "阻塞段数",
            "写入期间 Add/s",
            "写入 CPU %",
            "关闭 ms",
        ]
    )
    out.append("</tr></thead><tbody>")
    for m in data:
        if "market_p99_us" in m:
            out.append(
                "<tr>"
                + "".join(
                    "<td>" + (html.escape(m[k]) if k == "name" else num(m[k])) + "</td>"
                    for k in cols
                )
                + "</tr>"
            )
    out.append(
        """</tbody></table></div></section>
<section><h2>测量条件和数据范围</h2><p>100 个品种，MBO，随机种子 42。每轮先初始化 10 万笔。每条队列 16,384 个槽，ZSTD 压缩，快照周期 3 秒，指标周期 100 毫秒。常规短测为 1 秒预热、4 秒计时、1 秒保护，首次负载筛查计时 3 秒。不同版本不同时运行。除标准模式复核组外，服务都用 low_latency。两次故障注入与独立发送校准另计。</p>
<p>每轮启动新进程，读取五类文件并核对序号、字段、快照和最终订单簿。总耗时分布按原计划发送的样本归组。CPU 从正式区间内的相邻采样点估计，短窗口存在精度限制。计时和存储探针会占用 CPU 和内存。同机短测不能直接外推跨机表现，也不能据此宣称可长期稳定处理每秒 125 万条。</p></section></main></html>"""
    )
    (root / "index.html").write_text("".join(out), encoding="utf-8")


if __name__ == "__main__":
    root = Path(os.environ["QW_RESULTS"])
    data, stats = load(root)
    quiet = [json.loads(p.read_text()) for p in sorted(root.glob("quiet-*/quiet.json"))]
    table(root / "silent.csv", quiet)
    split(root, data)
    sustained(root, data, "split")
    sustained(root, data, "final")
    waiting(root, data, quiet)
    second_plot(root)
    render(root, data, stats, quiet)
