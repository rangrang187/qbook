"""C/D/E 的离线节奏核查，输入为 reduce.process(..., clean=False) 已验证的数据。

pace_ms 按正式墙钟毫秒统计全部实发、实收和更新（含落在窗内的预热数据）。
事件统计则取正式计划序号，按实际 Feed 接收时刻归窗。越界另计，不丢弃。
tail 精确取最慢 floor(N/1000) 条，边界并列优先取序号小的。
ge100 是接收至更新 >=100 µs，over1ms 是 >1 ms，与原分析器一致。
双倍指这个实际毫秒的条数至少是匀速平均的两倍，含该事件之后的记录。
record_overlap 是 [接收, 更新) 与 Record 满重试相交。prev5ms / next5ms
分别检查接收前 5 ms 和更新后 5 ms，三者可重复命中。均只说明时间关系。
"""

import csv
import gzip
import json
from pathlib import Path

import numpy as np

MS = 1_000_000
NS = 1_000 * MS
CHUNK = 2_000_000


def _spans(path):
    with path.open() as f:
        pairs = [(int(x["begin"]), int(x["end"])) for x in csv.DictReader(f)]
    starts, ends = np.array(pairs, dtype="i8").reshape(-1, 2).T
    if np.any(starts >= ends) or np.any(ends[:-1] > starts[1:]):
        raise ValueError(f"{path} 的重试区间倒置或重叠")
    return starts, ends


def _overlap(spans, begin, end):
    starts, ends = spans
    return (end > begin) & (starts.searchsorted(end) > ends.searchsorted(begin, "right"))


def _busy_ns(spans, ticks):
    starts, ends = spans
    # 前缀积分既包含已结束的区间，也包含跨过每次采样的那段。
    elapsed = np.r_[0, np.cumsum(ends - starts)]
    i = starts.searchsorted(ticks)
    rest = np.maximum(0, np.r_[0, ends][i] - ticks)
    return np.diff(elapsed[i] - rest)


def _planned(rate, burst, seconds):
    # due(i) = floor(i * NS / rate)；突发发送把同一秒内各组向组首对齐。
    edges = (np.arange(1001) * rate + 999) // 1000
    if burst:
        edges = np.minimum(rate, ((edges + burst - 1) // burst) * burst)
    return np.tile(np.diff(edges), seconds)


def _csv(path, columns, stream):
    with stream(path) as f:
        w = csv.writer(f)
        w.writerow(columns)
        w.writerows(zip(*columns.values(), strict=True))


def analyze(d):
    """在清理 send.bin、t2.bin 和 t10.bin 前执行，不修改原始文件。"""
    d = Path(d)
    m = json.loads((d / "summary.json").read_text())
    rate, seconds = m["rate"], m["seconds"]
    n = seconds * rate
    if m["status"] != "CHECKED" or n < 1000:
        raise ValueError("需已核验且足够计算 P99.9 的观测轮次")
    first = m["warm"] * rate
    t0 = int((d / "origin").read_text()) + m["warm"] * NS
    ticks = t0 + np.arange(seconds * 1000 + 1) * MS
    size = ticks.size - 1
    p999 = m["stats"]["market"]["p999"]
    boundary = round(p999 * 1000)
    send = np.memmap(d / "send.bin", dtype="<i8", mode="r").reshape(-1, 2)
    recv = np.memmap(d / "t2.bin", dtype="<i8", mode="r")
    book = np.memmap(d / "t10.bin", dtype="<i8", mode="r")
    record = _spans(d / "record_blocks.csv")
    feed = _spans(d / "feed_blocks.csv")
    out = dict(name=d.name, n=n, market_p999_us=p999)
    bins = dict(ms=np.arange(size), planned=_planned(rate, m["burst"], seconds))
    ni, nb = recv.searchsorted(ticks), book.searchsorted(ticks)
    bins.update(send=np.diff(send[:, 0].searchsorted(ticks)),
                sent=np.diff(send[:, 1].searchsorted(ticks)),
                recv=np.diff(ni), book=np.diff(nb), pre_book=(ni-nb)[1:],
                record_ns=_busy_ns(record, ticks), feed_ns=_busy_ns(feed, ticks))
    density = {}
    for key in ("planned", "send", "sent", "recv", "book"):
        v = bins[key]
        density[key] = v * 1000 >= 2 * rate
        out[key + "_double_ms"] = int(density[key].sum())
        out[key + "_zero_ms"] = int((v == 0).sum())
        out[key + "_max"] = int(v.max())
        out[key + "_p999"] = int(np.partition(v, size-1-seconds)[size-1-seconds])
    if bins["planned"].sum() != n:
        raise ValueError("计划窗口总量错误")
    for key, axis in (("sent","sent"), ("recv","received"), ("book","book")):
        if not np.array_equal(bins[key].reshape(seconds,1000).sum(axis=1),m["windows"][axis]):
            raise ValueError(f"{key} 墙钟计数不符")
    # 先确定延迟正好等于 P99.9 时要补入的条数，避免全量排序和大块拷贝。
    strict = 0
    for i in range(first, first + n, CHUNK):
        sl = slice(i, min(i + CHUNK, first + n))
        strict += int(np.count_nonzero(book[sl] - recv[sl] > boundary))
    ties = n // 1000 - strict
    if ties < 0:
        raise ValueError("P99.9 边界过低")
    out["tail_ties_used"] = ties
    metrics = ("tail", "ge100", "over1ms")
    flags = ("outside", "recv_double", "send_double", "prev_recv_double",
             "record_overlap", "record_prev5ms", "record_next5ms", "feed_overlap")
    for key in metrics:
        bins[key] = np.zeros(size, dtype="i8")
        out[key+"_n"] = 0
        for flag in flags:
            out[f"{key}_{flag}_n"] = 0
    for i in range(first, first + n, CHUNK):
        sl = slice(i, min(i + CHUNK, first + n))
        latency = book[sl] - recv[sl]
        top = latency > boundary
        if ties:
            selected = np.flatnonzero(latency == boundary)[:ties]
            top[selected] = True
            ties -= selected.size
        # 只有命中至少一个判据的行情才执行精确的区间二分查找。
        loc = np.flatnonzero(top | (latency >= 100_000))
        if not loc.size:
            continue
        rx, done = recv[sl][loc], book[sl][loc]
        ms = (rx - t0) // MS
        sm = (send[sl, 0][loc] - t0) // MS
        inside = (ms >= 0) & (ms < size)
        delivered = (sm >= 0) & (sm < size)
        tests = dict(
            outside=~inside,
            recv_double=inside & density["recv"][ms.clip(0, size-1)],
            send_double=delivered & density["send"][sm.clip(0, size-1)],
            prev_recv_double=inside & (ms>0) & density["recv"][(ms-1).clip(0, size-1)],
            record_overlap=_overlap(record, rx, done),
            record_prev5ms=_overlap(record, rx - 5*MS, rx),
            record_next5ms=_overlap(record, done, done + 5*MS),
            feed_overlap=_overlap(feed, rx, done),
        )
        for key, select in zip(metrics, (top[loc], latency[loc]>=100_000, latency[loc]>MS)):
            out[key + "_n"] += int(select.sum())
            bins[key] += np.bincount(ms[inside & select], minlength=size)
            for flag, test in tests.items():
                out[f"{key}_{flag}_n"] += int(np.count_nonzero(select & test))
    if ties or out["tail_n"] != n // 1000 or out["over1ms_n"] != m["over_1ms"]:
        raise ValueError("尾部样本数与原始测量不符")
    for key in metrics:
        if bins[key].sum() + out[key+"_outside_n"] != out[key+"_n"] or np.any(bins[key]>bins["recv"]):
            raise ValueError(f"{key} 毫秒归窗错误")
    _csv(d/"pace_ms.csv.gz", bins, lambda p:gzip.open(p,"wt",newline="",compresslevel=1))
    _csv(d/"pace.csv", {k:[v] for k,v in out.items()}, lambda p:p.open("w",newline=""))
    return out
