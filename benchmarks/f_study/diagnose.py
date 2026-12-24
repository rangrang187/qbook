"""F 的单独 Perf 诊断轮。diagnostic 与 service 同时启动，join 后在释放数据前 deliver。

switch 对齐正式窗口内的完整调度记录和每条行情，只回答重叠，不能推断抢占者。
stat 复用已有 FIFO 启停与逐事件覆盖率。两者都不应用来替代无 Perf 的正式成绩。
"""

import csv
import gzip
import json
from pathlib import Path
import sys
from threading import Event
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.extend(
    map(
        str,
        (ROOT / "benchmarks/writer_study", ROOT / "scripts", ROOT / "build/e2e-python"),
    )
)
import cde_cpu
import numpy as np


def diagnostic(d, mode="switch", warm=2, seconds=10, guard=2):
    d = Path(d)
    p = d / "perf"
    p.mkdir()
    meta = dict(status="error", profile=mode, warm=warm, seconds=seconds, guard=guard)
    # 旧研究使用 bg-tid，新线程登记接口统一为 tid-角色。
    alias = d / "bg-tid"
    try:
        alias.symlink_to("tid-bg")
        origin, tids = cde_cpu.start_info(d, 30)
        if mode == "stat":
            cde_cpu._watch(d, p, "free", mode, warm, seconds, Event())
            doc = json.loads((p / "meta.json").read_text())
            doc["guard"] = guard
            meta = doc
            return
        if mode != "switch":
            raise ValueError(mode)
        # Feed 的阻塞 recv 有大量正常切换，排查 Book 停顿时只跟踪 Book 与 Writer。
        tids.pop("feed")
        pid, _, masks = cde_cpu._attach(tids, "free")
        start = origin + warm * 10**9
        end = start + seconds * 10**9
        meta.update(
            origin=origin, start=start, end=end, tids=tids, tgid=pid, affinity=masks
        )
        capture = cde_cpu._switch_open(p, meta)
        try:
            meta["ready"] = time.monotonic_ns()
            if meta["ready"] >= start:
                raise RuntimeError("诊断启动晚于正式窗口")
            meta["switch"] = cde_cpu._switch_finish(p, meta, capture)
            meta.update(status="ok", perf_status="ok")
        finally:
            capture[0].close()
            if capture[1].poll() is None:
                capture[1].terminate()
                capture[1].wait(timeout=5)
    except Exception as exc:
        meta["error"] = repr(exc)
        raise
    finally:
        if alias.is_symlink() and alias.readlink() == Path("tid-bg"):
            alias.unlink()
        (p / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False))


def _intersections(spans, a, b):
    """对每个 [a,b) 查询不重叠区间累计长度，单位 ns。"""
    if not spans:
        return np.zeros(len(a), dtype=np.int64)
    left, right = np.array(spans, dtype=np.int64).T
    if (right < left).any() or (left[1:] < right[:-1]).any():
        raise ValueError("调度记录逆序或重叠")
    elapsed = (right - left).cumsum()

    def integral(x):
        i = left.searchsorted(x, side="right") - 1
        return np.where(i < 0, 0, elapsed[i] - np.maximum(0, right[i] - x))

    return integral(b) - integral(a)


def deliver(d):
    d = Path(d)
    p = d / "perf"
    meta = json.loads((p / "meta.json").read_text())
    if meta.get("perf_status") != "ok" or meta["status"] != "ok":
        raise RuntimeError(f"Perf 诊断无效，请检查 {p}/meta.json")
    if meta["profile"] == "stat":
        return list(csv.DictReader((p / "stat.csv").read_text().splitlines()))
    spans = {r: [] for r in ("book", "bg", "writer", "preempt")}
    with gzip.open(p / "switch.csv.gz", "rt") as f:
        for row in csv.DictReader(f):
            pair = int(row["begin_ns"]), int(row["end_ns"])
            spans[row["role"]].append(pair)
            if row["role"] == "book" and int(row["preempt"]):
                spans["preempt"].append(pair)
    start, end = meta["start"], meta["end"]
    recv, book = (
        np.memmap(d / fn, dtype="<i8", mode="r") for fn in ("t2.bin", "t10.bin")
    )
    duration = meta["warm"] + meta["seconds"] + meta["guard"]
    rate, extra = divmod(len(recv), duration)
    if extra or len(book) != len(recv) or not rate:
        raise ValueError("时序长度不符")
    lo = rate * meta["warm"]
    hi = lo + rate * meta["seconds"]
    if lo < 1:
        raise ValueError("需预热以核对前一条行情")
    # 每笔按发送计划归属正式窗口，与主测样本相同。跨界部分不推断调度状态。
    lat = book[lo:hi] - recv[lo:hi]
    slow = np.flatnonzero(lat >= 100_000)
    ids = slow + lo
    a, b = recv[ids], book[ids]
    covered = (a >= start) & (b <= end)
    off = _intersections(spans["book"], a, b)
    steal = _intersections(spans["preempt"], a, b)
    rows = []
    for threshold in (100, 1000):
        mask = lat[slow] >= threshold * 1000
        ok = mask & covered
        rows.append(
            dict(
                rate=rate,
                total=hi - lo,
                threshold_us=threshold,
                count=int(mask.sum()),
                inside=int(ok.sum()),
                book_off=int((ok & (off > 0)).sum()),
                preempt=int((ok & (steal > 0)).sum()),
                preempt_half=int((ok & (2 * steal >= b - a)).sum()),
                over_half_off=int((ok & (2 * off >= b - a)).sum()),
            )
        )
    cde_cpu._csv(p / "slow.csv", " ".join(rows[0]), rows)

    # 多笔行情可能受同一次停顿影响，单独保留相邻两次订单簿完成之间的停顿。
    gaps = np.flatnonzero(np.diff(book[lo - 1 : hi]) >= 100_000) + lo
    left, right = book[gaps - 1], book[gaps]
    # 到达前的无行情空档不能解释这一笔超时。
    ready = np.maximum(recv[gaps], left)
    off = _intersections(spans["book"], ready, right)
    steal = _intersections(spans["preempt"], ready, right)
    writer = _intersections(spans["writer"], ready, right)
    with (d / "batch_cost.csv").open() as f:
        batches = [row for row in csv.DictReader(f) if start <= int(row["start"]) < end]
    writes = [(int(row["start"]), int(row["end"])) for row in batches]
    write = _intersections(writes, ready, right)
    cde_cpu._csv(
        p / "gaps.csv",
        "seq begin_ns end_ns inside gap_us active_us market_us book_off_us preempt_us writer_off_us write_overlap_us",
        [
            dict(
                seq=int(i + 100001),
                begin_ns=ready[j],
                end_ns=right[j],
                inside=int(ready[j] >= start and right[j] <= end),
                gap_us=(right[j] - left[j]) / 1e3,
                active_us=(right[j] - ready[j]) / 1e3,
                market_us=lat[i - lo] / 1e3,
                book_off_us=off[j] / 1e3,
                preempt_us=steal[j] / 1e3,
                writer_off_us=writer[j] / 1e3,
                write_overlap_us=write[j] / 1e3,
            )
            for j, i in enumerate(gaps)
        ],
    )
    bg = _intersections(
        spans["bg"], np.array([a for a, b in writes]), np.array([b for a, b in writes])
    )
    cde_cpu._csv(
        p / "writes.csv",
        "file rows start end inside elapsed_us cpu_us bg_off_us",
        [
            dict(
                file=row["file"],
                rows=row["rows"],
                start=x,
                end=y,
                inside=int(y <= end),
                elapsed_us=(y - x) / 1e3,
                cpu_us=int(row["cpu_ns"]) / 1e3,
                bg_off_us=bg[j] / 1e3,
            )
            for j, (row, (x, y)) in enumerate(zip(batches, writes))
            if y - x >= 1_000_000
        ],
    )
    return rows
