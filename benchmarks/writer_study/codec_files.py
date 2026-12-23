"""从已验证的批次回调和发送计划分文件分析，不改动任何已测代码。
计划时间来自原始种子与序号，实际时间来自 WriteTable 和回调；两者的差包含所有上游延误。
"""

import csv
import hashlib
import json
import os
import subprocess
from pathlib import Path

import numpy as np
from stage_reduce import rows

STUDY = Path(__file__).resolve().parent
TYPES = {"orders": "O", "cancels": "C", "trades": "T"}
EXPECTED = {"orders": 55, "cancels": 35, "trades": 10}
INITIAL = 100_000


def save(path, data):
    with path.open("w", newline="") as dest:
        writer = csv.DictWriter(dest, fieldnames=data[0].keys())
        writer.writeheader()
        writer.writerows(data)


def generator(n):
    b = Path(os.environ["QW_BUILD"])
    (obj,) = b.glob("benchmarks/latency/CMakeFiles/qbook_latency.dir/**/MarketGenerator.cpp.o")
    exe = Path(os.environ["QW_SCRATCH"]) / "codec_events"
    subprocess.run(
        [
            "c++",
            "-std=c++23",
            "-O3",
            "-DNDEBUG",
            "-Ibenchmarks/e2e",
            "-Ithird_party/qlib/include",
            STUDY / "codec_events.cpp",
            obj,
            "-o",
            exe,
        ],
        check=True,
        cwd=STUDY.parents[1],
    )
    events = np.frombuffer(subprocess.check_output([exe, str(n)]), dtype="S1")
    assert len(events) == n and np.all(events[:INITIAL] == b"O")
    for k, c in TYPES.items():
        assert np.all((events[INITIAL:].reshape(-1, 100) == c.encode()).sum(axis=1) == EXPECTED[k])
    return events


def inputs(root):
    for path in sorted(root.glob("service*.csv")):
        if path.stem != "service" and not path.stem.removeprefix("service_").isdigit():
            continue
        for r in rows(path):
            d = path.with_suffix("") / r["name"]
            t = json.loads((d / "summary.json").read_text())
            assert t["status"] == "CHECKED" and not t["burst"] and int(r["verified"]) == t["verified"]
            yield d, t, r


def percentile(values, q):
    rank = (len(values) * q + 999) // 1000
    return int(np.partition(values, rank - 1)[rank - 1]) / 1000


def pressure(d, left, right, begin, end):
    # 将 Book 无法推入 RecordQueue 的时间段与后台每次写入求交。先裁切，避免把跨窗事件算两遍。
    blocks = rows(d / "record_blocks.csv")
    x = np.maximum(left, np.array([int(q["begin"]) for q in blocks], dtype="i8"))
    y = np.minimum(right, np.array([int(q["end"]) for q in blocks], dtype="i8"))
    live = x < y
    x, y = x[live], y[live]
    assert np.all(x[1:] >= y[:-1])

    def integral(t):
        a = np.r_[0, np.cumsum(y - x)]
        i = np.searchsorted(x, t)
        return a[i] - np.maximum(0, np.r_[0, y][i] - t)

    shared = integral(end) - integral(begin)
    assert np.all(shared >= 0) and shared.sum() <= (y - x).sum()
    drain_begin, drain_end = np.loadtxt(d / "drain.csv", delimiter=",", skiprows=1, dtype="i8").T
    assert np.all(drain_end <= begin)
    # Drain 之后还有 Builder Finish、重置与交接，以及后台真正被调度前的时间。
    gap = begin - drain_end
    selected = (begin >= left) & (begin < right)
    gap_valid = gap[selected]
    stats = {
        "record_block_ns": int((y - x).sum()),
        "block_in_write_ns": int(shared.sum()),
        "block_outside_write_ns": int((y - x).sum() - shared.sum()),
        "pre_write_p50_us": percentile(gap_valid, 500),
        "pre_write_p99_us": percentile(gap_valid, 990),
        "pre_write_max_us": gap_valid.max() / 1000,
        "pre_write_over_1ms": int(np.count_nonzero(gap_valid > 1_000_000)),
    }
    return shared, stats


def files(d, m, r, events):
    b = rows(d / "batches.csv")
    write_begin, write_end = np.loadtxt(d / "write.csv", delimiter=",", skiprows=1, dtype="i8").T
    origin = int((d / "origin").read_text())
    rate, warm, sec = m["rate"], m["warm"], m["seconds"]
    left = origin + warm * 10**9
    right = left + sec * 10**9
    formal = (write_begin >= left) & (write_begin < right)
    span = np.maximum(0, np.minimum(write_end, right) - np.maximum(write_begin, left))
    names = np.array([x["file"].split(".")[0] for x in b])
    counts = np.array([int(x["rows"]) for x in b])
    done = np.array([int(x["time"]) for x in b])
    assert np.all(done >= write_end)
    assert np.isclose(span.sum() * 100 / (right - left), m["write_pct"])
    info = {x["file"].split(".")[0]: x for x in rows(d / "compression.csv")}
    schedules, physical = [], []
    shared, detail = pressure(d, left, right, write_begin, write_end)
    assert detail["record_block_ns"] == m["record_block_ns"]
    detail.update(trial=d.name, rate=rate, pair=m["pair"], arm=m["arm"], rate_ok=m["rate_ok"])
    for k in info:
        mask = names == k
        assert counts[mask].sum() == int(info[k]["rows"])
        timed = mask & formal
        full = (write_end - write_begin)[timed]
        attrs = dict(
            trial=d.name,
            rate=rate,
            pair=m["pair"],
            arm=m["arm"],
            variant=m["variant"],
            codec=m["codec"],
            send_ok=m["send_ok"],
            rate_ok=m["rate_ok"],
            file=k,
        )
        physical.append(
            dict(
                **attrs,
                all_rows=int(info[k]["rows"]),
                file_bytes=int(info[k]["bytes"]),
                block_overlap_ms=shared[mask].sum() / 1e6,
                calls=len(full),
                mean_us=full.mean() / 1000 if len(full) else "",
                p99_us=percentile(full, 990) if len(full) >= 100 else "",
                write_ms=span[mask].sum() / 1e6,
                pct_of_window=100 * span[mask].sum() / (right - left),
                pct_of_write=100 * span[mask].sum() / span.sum(),
                previous_drain_ms=float(r.get("drain_" + k + "_ms", 0)),
            )
        )
        if k not in TYPES:
            continue
        # 第 i 个订单、撤单、成交分别对应各自文件的第 i 行。独立校验器已读回每行序号与字段。
        indices = np.flatnonzero(events[: m["verified"]] == TYPES[k].encode()) - INITIAL
        assert np.all(counts[mask][:-1] == 1024)
        assert len(indices) == int(info[k]["rows"]) and len(indices) == counts[mask].sum()
        a, z = np.searchsorted(indices, [warm * rate, (warm + sec) * rate])
        group = np.arange(a, z) // 1024
        assert z - a == sec * rate * EXPECTED[k] // 100
        assert np.all(counts[mask][group] == 1024)
        # 从原定发送到本批最后一条原定发送的距离。此区间可能与计算、排队重叠。
        due = indices[a:z] * 10**9 // rate
        last = indices[group * 1024 + 1023] * 10**9 // rate
        elapsed = (done[mask] - origin)[group] - due
        span_to_fill = last - due
        after_last = elapsed - span_to_fill
        assert span_to_fill.min() >= 0 and after_last.min() >= 0
        schedules.append(
            dict(
                **attrs,
                rows=len(group),
                planned_span_mean_us=span_to_fill.mean() / 1000,
                planned_span_p99_us=percentile(span_to_fill, 990),
                planned_span_p999_us=percentile(span_to_fill, 999),
                last_due_to_callback_mean_us=after_last.mean() / 1000,
                due_to_callback_mean_us=elapsed.mean() / 1000,
                due_to_callback_p99_us=percentile(elapsed, 990),
                due_to_callback_p999_us=percentile(elapsed, 999),
                over_100ms=np.count_nonzero(elapsed > 100_000_000),
            )
        )
    assert sum(x["rows"] for x in schedules) == sec * rate
    assert sum(x["file_bytes"] for x in physical) == m["parquet_bytes"]
    assert np.isclose(sum(x["previous_drain_ms"] for x in physical), float(r["drain_ms"]))
    return physical, schedules, detail


def main():
    if not __debug__:
        raise RuntimeError("请保留断言")
    root = Path(os.environ["QW_RESULTS"])
    jobs = list(inputs(root))
    events = generator(max(m["verified"] for _, m, _ in jobs))
    (root / "event_types.sha256").write_text(hashlib.sha256(events).hexdigest() + "\n")
    service, plans, pressure_rows = [], [], []
    for job in jobs:
        a, b, detail = files(*job, events)
        pressure_rows.append(detail)
        service.extend(a)
        plans.extend(b)
    save(root / "blocked.csv", pressure_rows)
    save(root / "by_file.csv", service)
    save(root / "batch_plans.csv", plans)
    print(len(service), "个文件", len(plans), "个事件分组", sum(t["rows"] for t in plans), "条正式行情")


if __name__ == "__main__":
    main()
