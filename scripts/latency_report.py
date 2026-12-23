"""按独立轮次重建本地 HTML。只读取小型统计文件，以相对路径引用图像。"""

import argparse
from html import escape
import json
from pathlib import Path
from urllib.parse import quote

STYLE = """
*{box-sizing:border-box}body{background:#f4f7fa;color:#182f46;font:16px/1.8 system-ui;margin:0}
main{max-width:1220px;margin:auto;padding:3vw}h1{font-size:clamp(26px,4vw,42px);line-height:1.3;margin:15px 0}
h2{margin:2.2em 0 .5em;font-size:24px}p{max-width:60em}
header{border-left:6px solid #008379;padding:4px 24px}small,a{color:#006860}
img{width:100%;display:block;border-radius:10px}figure{margin:20px 0}
b,.best{color:#ac3c13;font-weight:bold}.p1{color:#006860;font-weight:bold}
section{overflow:auto;border-radius:8px;background:white}table{width:100%;border-collapse:collapse;
font-size:14px;white-space:nowrap;font-variant-numeric:tabular-nums}
td,th{padding:9px;text-align:right;border-bottom:1px solid #e5ebf0}
th{background:#162f48;color:white}td:first-child,th:first-child{text-align:left}
tr:hover{background:#effafb}a{text-underline-offset:4px}details{margin:14px 0}summary{cursor:pointer}
"""


def num(x, digits=3):
    return "N/A" if x is None else f"{x:,.{digits}f}"


def table(columns, lines):
    return (
        "<section><table><thead><tr>"
        + "".join(f"<th>{k}</th>" for k in columns)
        + "</tr></thead><tbody>"
        + "".join("<tr>" + "".join(f"<td>{v}</td>" for v in r) + "</tr>" for r in lines)
        + "</tbody></table></section>"
    )


def report(root):
    root = Path(root)
    rows = []
    for f in root.glob("*/summary.json"):
        r = json.loads(f.read_text())
        r["source"] = quote(f.relative_to(root).as_posix())
        rows.append(r)
    rows.sort(
        key=lambda r: (
            r["kind"] != "uniform",
            r["kind"],
            r["rate"],
            r["burst"],
            r["trial"],
        )
    )
    observed = [r for r in rows if r.get("stats", {}).get("market")]
    ok = [r for r in observed if r["kind"] == "uniform" and r["status"] == "OK"]
    text = [f"""<!doctype html><html lang="zh"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Qbook 行情延迟实测</title><style>{STYLE}</style>
<main><header><small>QBOOK　/　PHASE 3.3　 ·　{escape(root.name)}</small>
<h1>一条行情多久能更新订单簿？</h1>
<p>主指标从 Feed 成功接收到 Book 完成 Apply。单位为微秒（µs），1 微秒等于 1000 纳秒。
发送器、ZeroMQ 上游等待和更新后的 Writer 另看下方对照。共有 {len(rows)} 轮摘要。</p>"""]
    if ok:
        best = min(ok, key=lambda r: r["stats"]["market"]["min"])
        s = best["stats"]["market"]
        text.append(f"""<p>有效均匀流中最快一次出现在每秒 {best['rate']:,} 条的
{escape(best['trial'])}。这一轮的 <b>Minimum 为 {num(s['min'])} µs</b>，
<span class="p1">P1 为 {num(s.get('p1'))} µs</span>，P50 为 {num(s.get('p50'))} µs。
最快一条和最快 1% 的上界相差多少，可以帮助判断这样的速度是否常见。
最快样本不代表理论极限，平均值与它的比值也不能当作可实现的优化倍数。</p>""")
    text.append("</header>")
    if (root / "pilot-environment.json").exists():
        text.append(
            "<p>试跑采用 1 秒预热、2 秒测量和 1 秒保护。诊断与其他阶段的测量时长见逐轮表。</p>"
        )
    text.append(
        "<p>本次试跑中 base-100000 与绘图有重叠，比较时用 base-100000-repeat。OK 表示吞吐和积压筛查通过，延迟预算单列。低速档可含关闭时写出的尾批，详情见 close_batch。短窗只能用于发现线索，不能证明持续容量。点击图片可查看大图，点击轮次可查看保存的数据。</p>"
    )

    def chart(file, title, description):
        if (root / file).is_file():
            text.append(
                f'<h2>{title}</h2><p>{description}</p><figure><a href="{file}">'
                f'<img src="{file}" loading="lazy" alt="{title}"></a></figure>'
            )

    chart(
        "overview.png",
        "先看负载和延迟怎样一起变化",
        "横轴是计划输入速率，档位等距，纵轴按对数显示微秒。先在 A 选一个速率，沿同一列向下读橙色的 Minimum、绿色的 P1 和蓝色的 P5，单位都是微秒。再看 B 的 P50、平均值和尾部是否同步上升。C 每格记录了同时满足 P99 和 P99.9 预算并通过有效性检查的轮数。",
    )
    chart(
        "distribution.png",
        "最快的一条离普通行情有多远？",
        "A 是累积分布。沿纵轴 50% 找到曲线，再向下读出 P50。B 放大最快的 5%，箭头指向最低值。C 展示落入各延迟区间的样本比例，横轴为对数刻度。",
    )

    chart(
        "diagnostics.png",
        "延迟从哪里开始增长？",
        "A 从计划发送、实际发送与接收三个起点看 P99，橙线延伸到 Writer Add。B 是约每 100 毫秒采样的在途量峰值，C 是线程 CPU，D 按计划序号分成 100 毫秒窗口，看慢请求是否集中爆发。",
    )

    def link(r):
        return f'<a href="{r["source"]}">{escape(r["trial"])}</a>'

    text.append(
        "<h2>逐轮核对 Market Data Processing Latency</h2><p>每行独立统计，延迟单位 µs。N/A 表示无可用值或样本不足。即使平均值很好，也要检查尾部和实际完成量。表格可横向滚动。</p>"
    )
    data = []
    for r in observed:
        s = r["stats"]["market"]
        data.append(
            [
                link(r),
                escape(r["status"]),
                num(r["rate"], 0),
                num(s["n"], 0),
                f'<b>{num(s["min"])}</b>',
                f'<span class="p1">{num(s.get("p1"))}</span>',
                *[
                    num(s.get(k))
                    for k in (
                        "p5",
                        "mean",
                        "p50",
                        "p90",
                        "p95",
                        "p99",
                        "p999",
                        "p9999",
                        "max",
                    )
                ],
            ]
        )
    text.append(
        table(
            [
                "轮次",
                "状态",
                "条/秒",
                "样本",
                "Minimum",
                "P1",
                "P5",
                "Mean",
                "P50",
                "P90",
                "P95",
                "P99",
                "P99.9",
                "P99.99",
                "Max",
            ],
            data,
        )
    )
    text.append(
        "<h2>换一个计时起点，结论会改变吗？</h2><p>以下为 P99，单位 µs。计划发送开始算会覆盖发送迟到，实际发送开始算会覆盖本机 ZeroMQ 传输。Add 包含追加，批写统计到 WriteTable 返回。不同列的 P99 可能属于不同消息，不能相减来估算某个阶段的 P99。</p>"
    )
    text.append(
        table(
            ["轮次", "计划→Book", "发送→Book", "接收→Book", "发送→Add", "发送→批写"],
            (
                [
                    link(r),
                    *[
                        num(r["stats"].get(k, {}).get("p99"))
                        for k in (
                            "scheduled_book",
                            "send_book",
                            "market",
                            "add",
                            "batch",
                        )
                    ],
                ]
                for r in observed
            ),
        )
    )
    chart(
        "stages.png",
        "突发时，时间花在哪里？",
        "对比同一平均速率下均匀发送与集中发送。B、C 分别按同一批完整轨迹和尾部轨迹计算各段平均值。详细计时本身增加开销，需与主实验分开读。",
    )
    burst = [r for r in observed if "book_catchup" in r["stats"]]
    if burst:
        text.append(
            "<h2>同一组突发行情何时处理完？</h2><p>每组从计划发出时间起算，直到最后一笔完成 Book 或 Writer Add。排空从最后一次发送返回算起，提前完成记零。单位 µs。单组追平不保证整个系统已恢复到平常的尾延迟水平。</p>"
        )
        text.append(
            table(
                [
                    "轮次",
                    "每组条数",
                    "组数",
                    "Book P50",
                    "Book P99",
                    "Book 最慢",
                    "Book 排空 P50",
                    "Writer P50",
                    "Writer 最慢",
                ],
                (
                    [
                        link(r),
                        r["burst"],
                        r["stats"]["book_catchup"]["n"],
                        *[
                            num(r["stats"].get(k, {}).get(p))
                            for k, p in (
                                ("book_catchup", "p50"),
                                ("book_catchup", "p99"),
                                ("book_catchup", "max"),
                                ("book_drain", "p50"),
                                ("writer_catchup", "p50"),
                                ("writer_catchup", "max"),
                            )
                        ],
                    ]
                    for r in burst
                ),
            )
        )
    detail = [r for r in observed if "idle_overlap" in r]
    if detail:
        text.append(
            "<h2>队列等待与 Book 休眠的关联</h2><p>观察成功入队调用返回时 Book 是否处于已记录的休眠区间，比较两组接收至更新的中位数。休眠包含唤醒和调度等待。该分组只能说明时间重叠，受负载和采样误差影响，无法单独证明因果关系。表中延迟单位 µs。</p>"
        )
        text.append(
            table(
                [
                    "轮次",
                    "重叠比例",
                    "实际休眠 P50",
                    "重叠组 P50",
                    "其他组 P50",
                    "排队均值下界",
                    "排队均值上界",
                ],
                (
                    [
                        link(r),
                        f"{r['idle_overlap']:.1%}",
                        *[
                            num(r["stats"].get(k, {}).get(p))
                            for k, p in (
                                ("book_idle", "p50"),
                                ("during_idle", "p50"),
                                ("outside_idle", "p50"),
                                ("feed_queue_lo", "mean"),
                                ("feed_queue_hi", "mean"),
                            )
                        ],
                    ]
                    for r in detail
                ),
            )
        )
    text.append(
        "<h2>发送器是否跟上，探针是否改变了结果？</h2><p>将计划速率与各阶段实测速率对照，单位为条/秒。cal 是发送校准，base 为无逐笔计时对照，sampled 抽样保留路径，detail 完整记录，profile 独立采集 Perf。CPU 列是服务进程每事件的 CPU 时间，包含预热和保护窗口，单位 ns。base 只验证业务结果，未记录逐条完成速率。</p>"
    )
    text.append(
        table(
            ["轮次", "状态", "测量秒", "计划", "发送", "Book", "Add", "CPU ns"],
            (
                [
                    link(r),
                    escape(r["status"]),
                    r["seconds"],
                    *[
                        num(r.get(k), 1)
                        for k in (
                            "rate",
                            "sent_s",
                            "book_s",
                            "added_s",
                            "cpu_ns_per_event",
                        )
                    ],
                ]
                for r in rows
            ),
        )
    )
    chart(
        "timing.png",
        "读钟本身花多少纳秒？",
        "空区间包含连续读钟成本。比较 Read 和 Timed 两列，观察给短操作加探针后测量成本的变化。",
    )
    chart(
        "component.png",
        "把计算与等待分开",
        "组件图单位为 ns。Apply 包含品种查找和分发。Batch 表示单独执行批量循环的平均值。Handoff 使用一条在途和主动轮询，未覆盖完整服务的线程调度、网络和持久化路径。",
    )
    for f in sorted(root.glob("*/flame.svg")):
        url = quote(f.relative_to(root).as_posix())
        text.append(
            f'<h2><a href="{url}">打开交互式 CPU 火焰图</a></h2><p>从下向上读调用路径，宽度表示用户态 CPU 样本占比。点击放大，双击恢复。线程休眠和阻塞时间需要另查等待记录。</p>'
        )
        info = f.parent / "hotspots.json"
        if info.is_file():
            h = json.loads(info.read_text())
            text.append(
                f'<p>共 {h["samples"]:,} 个样本，报告丢失数 {num(h.get("lost"),0)}。按采样当时所在的叶函数计数，列出前八项。只凭少量样本无法确定某个函数是尾延迟主因。</p>'
            )
            text.append(
                table(
                    ["叶函数", "样本", "占比"],
                    (
                        [escape(name), n, f"{n/h['samples']:.1%}"]
                        for name, n in sorted(
                            h["leaf_symbols"].items(), key=lambda kv: -kv[1]
                        )[:8]
                    ),
                )
            )
    for f in sorted(root.glob("*/perf.csv")):
        url = quote(f.relative_to(root).as_posix())
        text.append(
            f'<p><a href="{url}">{escape(f.parent.name)} 的 perf 计数原表</a>。统计范围由目标线程和启停窗口限定，虚拟机返回的零值需要结合事件支持情况判断。</p>'
        )
    text.append("</main></html>")
    (root / "report.html").write_text("\n".join(text), encoding="utf-8")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    report(p.parse_args().root)
