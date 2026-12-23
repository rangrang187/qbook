"""关闭及逐行校验后的离线统计。分位数为精确最近秩，曲线使用分桶计数。"""

import ctypes as ct, csv, hashlib, json, os, struct, statistics, sys
from pathlib import Path
import numpy as np

NS = 10**9


def check(ok, why):
    if not ok:
        raise ValueError(why)


def rows(path):
    with path.open() as f:
        return [
            {k: int(v) if k != "file" else v for k, v in row.items()}
            for row in csv.DictReader(f)
        ]


def packet(path):
    return json.loads(path.read_text())


def write(p, x):
    with p.open("x") as f:
        json.dump(x, f, allow_nan=False, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())


def stats(a):
    n = len(a)
    check(n > 0 and a.min() >= 0, "延迟为空或为负")
    rank = [(p * n + 999) // 1000 - 1 for p in [500, 950, 990, 999]]
    v = np.partition(a, rank)
    out = {
        key: float(x) / 1000
        for key, x in zip(
            ("mean", "p50", "p95", "p99", "p999", "max"), (a.mean(), *v[rank], a.max())
        )
    }
    # 稀疏直方图。计时值保留 ns，展示值转换为 µs。
    width = max(1, int(a.max()) // 2048 + 1)
    hist = np.bincount(a // width)
    out.update(n=n, bin_ns=width, counts=hist.tolist())
    check(sum(out["counts"]) == n, "分布计数错误")
    return out


def read_times(path, n):
    z = ct.CDLL("libzstd.so.1")
    dec = z.ZSTD_decompress
    dec.argtypes = [ct.c_void_p, ct.c_size_t, ct.c_void_p, ct.c_size_t]
    dec.restype = ct.c_size_t
    arrays = np.empty((5, n), dtype="<i8")
    tags = np.empty(n, dtype=np.uint8)
    with path.open("rb") as f:
        off = 0
        while off < n:
            size, c = struct.unpack("<qq", f.read(16))
            check(
                0 < size <= 262144 and 0 < c <= 12 * 1024**2 and off + size <= n, "坏块"
            )
            block = np.empty((5, size), dtype="<i8")
            raw = f.read(c)
            check(
                len(raw) == c
                and dec(block.ctypes.data, block.nbytes, raw, c) == block.nbytes,
                "时序解压失败",
            )
            a, b, end, pop, add = block
            a.cumsum(out=a)
            pop.cumsum(out=pop)
            b += a
            end += b
            tags[off : off + size] = add >> 60
            add &= (1 << 60) - 1
            add += pop
            arrays[:, off : off + size] = block
            off += size
        check(not f.read(1), "多余时序")
    a, b, c, p, q = arrays
    check(
        tags.max() < 3
        and np.all(a <= b)
        and np.all(b <= c)
        and np.all(b <= p)
        and np.all(p <= q)
        and np.all(c[:-1] <= a[1:])
        and np.all(q[:-1] <= p[1:]),
        "不可能的时序",
    )
    return (*arrays, tags)


def timings(d, m, run, lo, hi):
    rate, w, s, g = [m[k] for k in ("rate", "warm", "seconds", "guard")]
    n = rate * (w + s + g)
    a, b, c, p, q, tags = read_times(d / "times.zst", n)
    check(q[-1] == run["added"], "Add 计数错误")
    window = slice(rate * w, rate * (w + s))

    def speed(x):
        return np.diff(np.searchsorted(x, np.arange(lo, hi + 1, NS))).tolist()

    m["input_windows"] = speed(c)
    m["output_windows"] = speed(q)
    m.update(accepted=sum(m["input_windows"]) / s, added=sum(m["output_windows"]) / s)
    batches = rows(d / "batches.csv")
    batch = np.empty(n, dtype="<i8")
    trigger = np.zeros(n, dtype=bool)
    for k, file in enumerate(["orders", "trades", "cancels"]):
        group = [v for v in batches if v["file"] == file]
        sizes = [v["rows"] for v in group]
        skip = 100000 if k == 0 else 0
        ix = np.flatnonzero(tags == k)
        check(
            len(ix) + skip == sum(sizes)
            and all(x == 1024 for x in sizes[:-1])
            and 0 < sizes[-1] <= 1024,
            "批次数量错误",
        )
        batch[ix] = np.repeat([v["write"] for v in group], sizes)[skip:]
        trigger[ix[1023 - skip % 1024 :: 1024]] = True
        del ix
    check(
        sum(x["rows"] for x in batches if x["file"] == "books") == run["books"],
        "快照数错误",
    )
    check(np.all(batch >= p) and np.all(batch[trigger] <= q[trigger]), "批次时序错误")
    m["tail_close"] = int(np.count_nonzero(batch[window] >= run["close_start"]))
    stage = np.array(
        [
            [v[k] for k in ["start", "finish", "table", "write", "reserve"]]
            for v in batches
            if lo <= v["start"] < hi
        ]
    )
    check(len(stage) > 0, "无批次")
    stage = np.diff(stage, axis=1)
    m["flush_us"] = {
        k: stats(x)
        for k, x in zip(["finish", "validate_table", "write_table", "reserve"], stage.T)
    }
    m["flush_total_ms"] = float(stage.sum() / 1e6)
    a, b, c, p, q, trigger, batch = [x[window] for x in (a, b, c, p, q, trigger, batch)]
    latency = {}
    late = a - lo - np.arange(len(a), dtype=np.int64) * NS // rate
    latency["schedule"] = stats(late)
    m["late_growth_us"] = float(
        (np.median(late[-rate:]) - np.median(late[:rate])) / 1000
    )
    del late
    latency["push_lo"] = stats(b - a)
    latency["push_hi"] = stats(np.minimum(c, p) - a)
    latency["queue_lo"] = stats(np.maximum(p - c, 0))
    latency["queue_hi"] = stats(p - b)
    latency["writer"] = stats(q - p)
    latency["regular"] = stats((q - p)[~trigger])
    latency["flush"] = stats((q - p)[trigger])
    latency["component"] = stats(q - a)
    latency["batch"] = stats(batch - a)
    m["latency_us"] = latency
    m["component_p99_us"] = [
        float(np.partition(t, rate * 99 // 100 - 1)[rate * 99 // 100 - 1]) / 1000
        for t in (q - a).reshape(s, rate)
    ]
    m["bound_width_us"] = float((np.minimum(p, c) - b).mean() / 1000)
    m["late_backlog"] = int(np.count_nonzero(a >= hi))
    m["trace_bytes"] = (d / "times.zst").stat().st_size


def counters(d, m):
    if not (d / "perf-window.json").exists():
        return
    window = packet(d / "perf-window.json")
    origin = int((d / "origin").read_text()) + m["warm"] * NS
    m["perf_alignment_us"] = [
        [(v - origin - j * m["seconds"] * NS) / 1e3 for v in window[k]]
        for j, k in enumerate(("enable", "disable"))
    ]
    if not (d / "perf.csv").exists():
        return
    values = {}
    for line in (d / "perf.csv").read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        cols = line.split(";")
        check(len(cols) > 4 and float(cols[4]) >= 95, "Perf 运行覆盖不足")
        values[cols[2]] = float(cols[0])
    m["perf"] = values
    count = m["perf_records"]
    check(count > 0, "无完成记录")
    if "cycles" in values:
        m.update(
            cycles_record=values["cycles"] / count,
            instructions_record=values["instructions"] / count,
            IPC=values["instructions"] / values["cycles"],
            branch_miss_pct=values["branch-misses"] * 100 / values["branches"],
            task_ns_record=values["task-clock"] * 1e6 / count,
        )
    else:
        m["miss_per_krecord"] = [
            values["mem_load_retired.l%d_miss:u" % i] * 1000 / count
            for i in range(1, 4)
        ]


def analyze(d):
    m = packet(d / "trial.json")
    check((d / "checked").exists(), "没有成功记录")
    rate, w, s, g = [m[k] for k in ("rate", "warm", "seconds", "guard")]
    mode = m["mode"]
    total = (s + w + g) * rate
    (run,) = rows(d / "run.csv")
    m.update(trial=d.name, status="VALID", **run)
    check(run["books"] == (s + w + g) // 3 * 100, "快照总量错误")
    if mode != "cal":
        verified = int((d / "verified").read_text())
        check(verified == 100000 + total, "未通过读回")
        parts = rows(d / "compression.csv")
        check(
            len(parts) == 5
            and sum(p["rows"] for p in parts) == verified + run["books"],
            "文件行数错误",
        )
        m.update(
            verified=verified,
            ratio=sum(p["uncompressed"] for p in parts)
            / sum(p["compressed"] for p in parts),
            file_bytes=sum(p["bytes"] for p in parts),
        )
    m.update(
        drain_ms=max(0, run["added"] - run["last"]) / 1e6,
        close_ms=(
            (run["close_end"] - run["close_start"]) / 1e6
            if run["close_start"]
            else None
        ),
        shutdown_ms=(run["end"] - run["added"]) / 1e6,
    )
    if mode in ("burst", "file", "memory"):
        m.update(
            added=total * NS / (run["added"] - run["origin"]),
            with_close=total * NS / (run["end"] - run["origin"]),
        )
        return m
    lo = run["origin"] + w * NS
    hi = lo + s * NS
    raw = rows(d / "points.csv")
    pts = raw[10 * w : 10 * (w + s) + 1]
    check(
        len(pts) == 10 * s + 1
        and all(abs(a["t"] - lo - i * 1e8) < 20000000 for i, a in enumerate(pts)),
        "采样延误",
    )
    first, last = pts[0], pts[-1]
    di = lambda k: last[k] - first[k]
    drift = lambda x: float(np.median(x[-5:]) - np.median(x[:5]))
    lag = [x["in"] - x["out"] for x in pts]
    duration = (last["t"] - first["t"]) / NS
    windows = lambda k: [
        (b[k] - a[k]) * NS / (b["t"] - a["t"]) for a, b in zip(pts[::10], pts[10::10])
    ]
    m.update(
        accepted=di("in") / duration,
        added=di("out") / duration,
        perf_records=di("out") + di("books"),
        queue=lag,
        peak=max(lag),
        drift=drift(lag),
        full_retries=di("full"),
        wait_pct=100 * di("wait") / (duration * NS),
        writer_cpu=100 * di("cpu") / (duration * NS),
        cpu_ns=di("cpu") / (di("out") + di("books")),
        input_windows=windows("in"),
        output_windows=windows("out"),
    )
    if (d / "resources.csv").exists():
        rs = [p for p in rows(d / "resources.csv") if lo <= p["time"] < hi]
        check(len(rs) > 1, "资源缺失")
        m["rss_mib"] = max(x["rss"] for x in rs) / 2**20
        for k in ("writes", "device"):
            m[k + "_mib_s"] = (
                (rs[-1][k] - rs[0][k]) * NS / 2**20 / (rs[-1]["time"] - rs[0]["time"])
                if rs[0][k] >= 0
                else None
            )
    counters(d, m)
    if mode == "timed":
        timings(d, m, run, lo, hi)
    # 同时看计划速率、吞吐、生产者迟到、背压和尾延迟趋势，保护窗不能替正式窗补分。
    reasons = []
    if abs(m["added"] / rate - 1) > 0.01:
        reasons.append("completion")
    if abs(m["accepted"] / rate - 1) > 0.01:
        reasons.append("producer")
    if m["drift"] > max(128, rate * 0.005):
        reasons.append("backlog")
    if m["wait_pct"] > 5:
        reasons.append("backpressure")
    if m.get("late_growth_us", 0) > 1000:
        reasons.append("schedule")
    if m.get("tail_close"):
        reasons.append("close")
    if mode == "timed" and s >= 9:
        thirds = [float(np.median(x)) for x in np.array_split(m["component_p99_us"], 3)]
        m["p99_thirds"] = thirds
        if thirds[0] < thirds[1] < thirds[2] and thirds[2] > max(
            2 * thirds[0], thirds[0] + 1000
        ):
            reasons.append("tail")
    m["reasons"] = reasons
    if reasons:
        m["status"] = "OVERLOAD" if m["full_retries"] else "REVIEW"
    return m


def archive(d, clean=False):
    path = d / "stats.json"
    if path.exists():
        m = packet(path)
    else:
        m = analyze(d)
        write(path, m)
        (d / "stats.sha256").write_text(hashlib.sha256(path.read_bytes()).hexdigest())
    check(
        hashlib.sha256(path.read_bytes()).hexdigest()
        == (d / "stats.sha256").read_text()
        and m == packet(path)
        and m["trial"] == d.name,
        "归档校验失败",
    )
    if not clean or m["status"] != "VALID" or (d / "cleanup.json").exists():
        return m
    # 窗口平均吞吐达标仍可能有长停顿，出现单次批写超 100 ms 时保留原始证据。
    if m.get("flush_us", {}).get("write_table", {}).get("max", 0) > 100000:
        return m
    # 只允许本实验新建的、已完成验证且可重绘的目录。
    base = Path(__file__).resolve().parents[1] / "results/benchmarks/writer"
    check(
        d.is_absolute()
        and d.resolve() == d
        and d.parent.parent == base
        and (d / "checked").is_file(),
        "路径不安全",
    )
    if m["mode"] == "cal":
        return m
    check(all(m[k] == v for k, v in packet(d / "trial.json").items()), "轮次不符")
    check(int((d / "verified").read_text()) == m["verified"], "核验计数错误")
    from writer_plot import preview

    svg = preview(packet(path))
    check(svg.startswith("<svg") and "</svg>" in svg and "<polyline" in svg, "重绘失败")
    (d / "preview.svg").write_text(svg)
    (folder,) = (d / "parquet").iterdir()
    paths = [
        folder / (n + ".parquet")
        for n in ["orders", "trades", "cancels", "levels", "books"]
    ]
    check(sum(p.stat().st_size for p in paths) == m["file_bytes"], "文件大小错误")
    if m["mode"] == "timed":
        check((d / "times.zst").stat().st_size == m["trace_bytes"], "时序大小错误")
        paths.append(d / "times.zst")
    check(
        all(p.is_file() and p.resolve() == p and p.stat().st_size > 0 for p in paths),
        "文件身份不符",
    )
    write(
        d / "cleanup-plan.json",
        {str(p.relative_to(d)): p.stat().st_size for p in paths},
    )
    for p in paths:
        p.unlink()
    (d / "cleanup-plan.json").rename(d / "cleanup.json")
    return m
