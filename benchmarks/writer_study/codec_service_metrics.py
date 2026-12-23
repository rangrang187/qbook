"""服务实验按计划序号保存延迟，按单调时钟裁切 Drain、后台写和队列阻塞。"""

import csv
import io
import math
from collections import Counter

from combo_audit import NS, need, rows

STEP = NS // 10
MS = NS // 1000
ORDERS = "orders.parquet"
PERCENTILES = {"p50": 500, "p99": 990, "p999": 999}


def table(records):
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=list(records[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(records)
    return out.getvalue()


def distribution(name, sample):
    sample.sort()
    n = len(sample)
    result = {name + "_n": n, name + "_mean_us": sum(sample) / (1000 * n) if n else None}
    for key, p in PERCENTILES.items():
        # 与 latency_analysis 使用相同的最近秩和最小样本要求。
        index = (p * n + 999) // 1000 - 1
        result[f"{name}_{key}_us"] = sample[index] / 1000 if n * (1000 - p) >= 1000 else None
    return result


def intervals(d, m, start):
    stop = start + m["seconds"] * NS
    fields = (
        "drain",
        "drain_orders",
        "overlap",
        "overlap_orders",
        "orders_write",
        "write",
        "record_block",
        "feed_block",
    )
    windows = [dict.fromkeys(fields, 0) for _ in range(m["seconds"] * 10)]

    def mark(key, a, b):
        # 所有占窗时间都取 [a,b) 与 [start,stop) 的交集，包括跨越起点的调用。
        a, b = max(start, a), min(stop, b)
        amount = max(0, b - a)
        while a < b:
            i = (a - start) // STEP
            edge = min(b, start + (i + 1) * STEP)
            windows[i][key] += edge - a
            a = edge
        return amount

    for queue in ("record", "feed"):
        for event in rows(d / f"{queue}_blocks.csv"):
            mark(queue + "_block", int(event["begin"]), int(event["end"]))

    # 一个共享交接槽。因此 Drain[i] 等的是批次 i-1，必须和前一笔 WriteTable 求交。
    clips, overlaps = Counter(), Counter()
    handoff, drains, after_orders, writes = [], [], [], []
    prev, prev_begin, prev_end, prev_done, prev_drain = "", 0, 0, 0, 0
    for drain, write, batch in zip(
        *(rows(d / f"{key}.csv") for key in ("drain", "write", "batches")), strict=True
    ):
        u, v = int(drain["start"]), int(drain["end"])
        x, y = int(write["start"]), int(write["end"])
        file, done = batch["file"], int(batch["time"])
        need(prev_drain <= u <= v <= x <= y <= done and prev_done <= v, "批次交接时序")
        left, right = max(u, prev_begin), min(v, prev_end)
        clipped = mark("drain", u, v)
        overlap = mark("overlap", left, right)
        need(overlap <= clipped and (prev or not clipped), "首批之前无后台写入")
        if clipped or start <= u < stop:
            clips[prev] += clipped
            overlaps[prev] += overlap
            handoff.append(
                {
                    "start_us": (u - start) / 1000,
                    "previous": prev,
                    "next": file,
                    "drain_us": (v - u) / 1000,
                    "in_previous_write_us": max(0, right - left) / 1000,
                    "clipped_drain_us": clipped / 1000,
                    "clipped_previous_write_us": overlap / 1000,
                }
            )
        # 分位数按调用起点分组，保留其完整时长，即使完成时刻晚于正式窗。
        if start <= u < stop:
            drains.append(v - u)
            if prev == ORDERS:
                after_orders.append(v - u)
        if prev == ORDERS:
            mark("drain_orders", u, v)
            mark("overlap_orders", left, right)
        mark("write", x, y)
        if file == ORDERS:
            mark("orders_write", x, y)
            if start <= x < stop:
                writes.append(y - x)
        prev, prev_begin, prev_end, prev_done, prev_drain = file, x, y, done, v

    totals = {k: sum(w[k] for w in windows) for k in fields}
    need(
        totals["drain"] == sum(clips.values()) and totals["overlap"] == sum(overlaps.values()),
        "Drain 总时长与按上批文件汇总不符",
    )
    need(math.isclose(totals["write"] * 100 / (stop - start), m["write_pct"]), "后台写占窗")
    for queue in ("record", "feed"):
        need(totals[queue + "_block"] == m[queue + "_block_ns"], "队列阻塞时长")
    result = {key + "_ms": value / MS for key, value in totals.items()}
    for key in ("drain", "orders_write", "drain_orders", "overlap_orders"):
        result[key + "_pct"] = totals[key] * 100 / (stop - start)
    for file in ("orders", "trades", "cancels", "books", "levels"):
        result[f"drain_{file}_ms"] = clips[file + ".parquet"] / MS
        result[f"overlap_{file}_ms"] = overlaps[file + ".parquet"] / MS
    for key, sample in [("drain", drains), ("drain_orders", after_orders), ("orders_write", writes)]:
        result.update(distribution(key, sample))
    need(drains and writes, "正式窗内没有交接或订单写入")
    return result, handoff, [{k + "_ms": v / MS for k, v in w.items()} for w in windows]


def latency(d, m, start):
    """逐笔文件清理前检查整窗排序秩，并保留各 100 ms 的局部分位与秩计数。"""
    import numpy as np

    recv, book = (np.memmap(d / f"t{index}.bin", "<i8", "r") for index in (2, 10))
    added = (np.memmap(d / "add.bin", "<u8", "r") & ((1 << 62) - 1)).view("<i8")
    r = m["rate"]
    edges = start + np.arange(m["seconds"] * 10 + 1) * STEP
    offsets = [np.searchsorted(seq, edges) for seq in (recv, book, added)]
    result = []
    for i in range(len(edges) - 1):
        first = m["warm"] * r + i * r // 10
        cut = slice(first, first + r // 10)
        row = {}
        for key, values in (("market", book[cut] - recv[cut]), ("writer", added[cut] - book[cut])):
            # 原始逐笔时间不进入轻量归档，保留两侧计数以便事后复核整窗分位。
            ordered = np.sort(values)
            for tag, p in PERCENTILES.items():
                threshold = round(m["stats"][key][tag] * 1000)
                row[f"{key}_{tag}_us"] = int(ordered[(len(ordered) * p + 999) // 1000 - 1]) / 1000
                row[f"{key}_{tag}_below"] = int(np.searchsorted(ordered, threshold))
                row[f"{key}_{tag}_at_most"] = int(np.searchsorted(ordered, threshold, "right"))
        # 在途数只在上游完成时增加。按时间戳求峰值，避免 100 ms 端点漏掉短尖峰。
        for k, (label, before, after) in enumerate(
            (("feed_pending", recv, book), ("unadded", book, added))
        ):
            a, b = map(int, offsets[k][i : i + 2])
            x, y = map(int, offsets[k + 1][i : i + 2])
            counts = np.arange(a + 1, b + 1) - x - np.searchsorted(after[x:y], before[a:b], "right")
            row["end_" + label] = b - y
            row["peak_" + label] = max(a - x, int(counts.max(initial=0)))
        result.append(row)
    return result


def metrics(d, m, start, create):
    result, handoff, windows = intervals(d, m, start)
    if create:
        points = latency(d, m, start)
        series = []
        for row, w, base in zip(points, windows, rows(d / "windows.csv"), strict=True):
            series.append(
                dict(
                    start_ms=int(base["start_ms"]), **row, end_unwritten=int(base["end_unwritten"]), **w
                )
            )
        (d / "series.csv").write_text(table(series))
        (d / "handoff.csv").write_text(table(handoff))
    need((d / "handoff.csv").read_text() == table(handoff), "Drain 与上一批写入配对不符")
    series = rows(d / "series.csv")
    for row, w, base in zip(series, windows, rows(d / "windows.csv"), strict=True):
        need(all(float(row[k]) == float(v) for k, v in {**w, **base}.items()), "100 ms 复核")
        for label in ("feed_pending", "unadded"):
            need(0 <= int(row["end_" + label]) <= int(row["peak_" + label]), "在途量峰值")
    for key in ("market", "writer"):
        for tag, p in PERCENTILES.items():
            name = f"{key}_{tag}"
            rank = (m["n"] * p + 999) // 1000
            lower, upper = (
                sum(int(x[f"{name}_{suffix}"]) for x in series) for suffix in ("below", "at_most")
            )
            need(lower < rank <= upper, name + " 排序秩")
    for label in ("feed_pending", "unadded"):
        result["peak_" + label + "_exact"] = max(int(row["peak_" + label]) for row in series)
    return result
