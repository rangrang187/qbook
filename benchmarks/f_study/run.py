"""F 对照实验，仓库根目录执行。按原始行情序号选入，先验证读回，再压缩观测证据。"""

import os, sys, time, csv, importlib.util, shutil, json, gzip, subprocess, platform, random
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

root = Path.cwd()
b = root / "build/f-research"
out = root / "results/benchmarks/f-study"
out.mkdir(exist_ok=True, parents=True)
sys.path[:0] = [
    str(root / "scripts"),
    str(root / "build/e2e-python"),
    str(b / "pylibs"),
]
import sched_f, latency_analysis as lat
import numpy as np

spec = importlib.util.spec_from_file_location(
    "runner", root / "scripts/run-e2e-benchmarks.py"
)
run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run)
N = 10**9


def write(file, rows):
    with file.open("w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=list(rows[0]))
        wr.writeheader()
        wr.writerows(rows)


class Observer:
    def __init__(self, pool, perf):
        self.pool, self.perf = pool, perf
        self.tasks = []
        self.samples = []

    def sample(self, d, pub, w):
        if not self.tasks:
            self.tasks.append(self.pool.submit(sched_f.monitor, w.pid, d))
            if self.perf:
                import diagnose

                self.tasks.append(self.pool.submit(diagnose.diagnostic, d, self.perf))
        try:
            p = Path("/proc") / str(w.pid)
            cpu, _, _, rss = run.proc(p)
            io = dict(x.split(":") for x in (p / "io").read_text().splitlines())
            self.samples.append(
                dict(
                    time=time.monotonic_ns(),
                    ticks=cpu,
                    rss_kib=rss,
                    write_bytes=int(io["write_bytes"]),
                    writes=int(io["syscw"]),
                )
            )
        except (ProcessLookupError, FileNotFoundError, KeyError):
            pass

    def save(self, d):
        for t in self.tasks:
            t.result()
        write(d / "process.csv", self.samples)


def summarize(d, row):
    rate, w, s, g, burst = [
        row[k] for k in ("rate", "warm", "seconds", "guard", "burst")
    ]
    origin = int((d / "origin").read_text())
    lo = origin + w * N
    hi = lo + s * N
    n = rate * (w + s + g)
    window = slice(w * rate, (w + s) * rate)
    meta = json.loads((d / "trial.json").read_text())
    assert (
        meta["status"] == "CHECKED" and int((d / "verified").read_text()) == n + 100000
    )
    service = lat.old.rows(d / "service.csv")[0]
    log = (d / "service.log").read_text()
    assert all(
        x in log
        for x in [
            "writer_column_encoding=true",
            "writer_async=true",
            "writer_spin=true",
            "writer_max_inflight_batches=4",
            "order_flush_ms=10 cancel_flush_ms=10 trade_flush_ms=10",
        ]
    )
    row.update(
        verified=n + 100000,
        bytes_row=meta["parquet_bytes"] / (n + 100000),
        close_ms=(service["close_end"] - service["close_start"]) / 1e6,
    )
    if (d / "prealloc.csv").exists():
        row["prealloc_us"] = (
            sum(int(x[2]) for x in csv.reader((d / "prealloc.csv").open())) / 1000
        )
    row["status"] = "OK"

    def arr(name):
        return np.memmap(d / (name + ".bin"), dtype="i8", mode="r")

    tx = arr("send").reshape(-1, 2)
    recv = arr("t2")
    book = arr("t10")
    a = arr("add").view("u8")
    add = (a & ((1 << 62) - 1)).view("i8")
    groups = lat.old.rows(d / "batches.csv")
    done = lat.old.completion_times(a >> 62, groups, service=service)
    assert (
        (recv >= tx[:, 0]).all()
        and (tx[:, 1] >= tx[:, 0]).all()
        and (book >= recv).all()
        and (add >= book).all()
        and (done >= book).all()
    )
    grid = lo + np.arange(10 * s + 1) * (N // 10)
    ts = {}
    for key, x in [("sent", tx[:, 1]), ("recv", recv), ("book", book), ("add", add)]:
        assert len(x) == n and (x[1:] >= x[:-1]).all()
        ts[key] = np.searchsorted(x, grid)
        per = np.diff(ts[key][::10])
        row[key + "_s"] = float(per.mean())
        if abs(per.mean() - rate) > rate * 0.01 or (
            key == "sent" and abs(per - rate).max() > rate * 0.01
        ):
            row["status"] = "OFF_TARGET"
        if key == "sent":
            row["worst_sec_pct"] = 100 * float(abs(per - rate).max()) / rate
    ri = np.array([r["rows"] if r["file"] != "books.parquet" else 0 for r in groups])
    gt = np.array([r["time"] for r in groups])
    assert np.all(np.diff(gt) >= 0)
    row["written_s"] = int(ri[(gt >= lo) & (gt < hi)].sum()) / s
    if abs(row["written_s"] - rate) > rate * 0.01:
        row["status"] = "OFF_TARGET"

    def latency(key, v):
        assert v.min() >= 0
        idx = [(k * len(v) + 9999) // 10000 - 1 for k in [5000, 9900, 9990, 9999]]
        row[key + "_min"] = float(v.min()) / 1000
        row[key + "_mean"] = float(v.mean()) / 1000
        row[key + "_max"] = float(v.max()) / 1000
        row[key + "_gt100us"] = int(np.count_nonzero(v > 100000))
        row[key + "_gt1ms"] = int(np.count_nonzero(v > 1000000))
        v.partition(idx)
        for name, i, minn in zip(
            ["p50", "p99", "p999", "p9999"], idx, [2, 100, 1000, 10000]
        ):
            row[key + "_" + name] = float(v[i]) / 1000 if len(v) >= minn else None

    delays = (
        tx[window, 0]
        - origin
        - lat.due(np.arange(window.start, window.stop), rate, burst)
    )
    if np.median(delays[-rate:]) - np.median(delays[:rate]) > 1e6:
        row["status"] = "LATE"
    latency("late", delays)
    del delays
    # 100ms 内的延迟归属以计划序号为准，积压按同一墙钟时刻的各阶段完成数之差。
    series = []
    for j, t in enumerate(grid[:-1]):
        k = slice(
            window.start + j * (rate // 10), window.start + (j + 1) * (rate // 10)
        )
        z = book[k] - recv[k]
        record = dict(
            ms=j * 100,
            feed=int(ts["recv"][j] - ts["book"][j]),
            record=int(ts["book"][j] - ts["add"][j]),
            slow=int(np.sum(z > 10**6)),
            book_max_ns=int(z.max()),
        )
        for key, x in [
            ("market", z),
            ("writer", add[k] - book[k]),
            ("total", done[k] - tx[k, 0]),
        ]:
            i = (len(x) * 999 + 999) // 1000 - 1
            x.partition(i)
            record[key + "_p999"] = float(x[i]) / 1000
        series.append(record)
    write(d / "windows.csv", series)
    for key in ["feed", "record"]:
        row[key + "_peak"] = max(x[key] for x in series)
    for key, x, y in [
        ("market", book, recv),
        ("writer", add, book),
        ("batch", done, book),
        ("overall", done, tx[:, 0]),
        ("internal", done, recv),
        ("sendbook", book, tx[:, 0]),
    ]:
        latency(key, x[window] - y[window])
    # 发送起点到完成，按实际记录类型分开。最早一笔到完成还包含批次未形成的时间。
    from tail import behind

    behind(d, window.start, window.stop, recv, book, add)
    tags = a[window] >> 62
    kind_rows = []
    for kind, file in enumerate(["orders", "trades", "cancels"]):
        select = tags == kind
        delivery = (done[window] - tx[window, 0])[select]
        front = (add[window] - book[window])[select]
        filt = [
            x for x in groups if x["file"] == file + ".parquet" and lo <= x["time"] < hi
        ]
        kind_rows.append(
            dict(
                file=file,
                count=len(delivery),
                groups=len(filt),
                rows_mean=float(np.mean([x["rows"] for x in filt])),
                partial=sum(x["rows"] < 1024 for x in filt),
                overall_p999=float(
                    np.partition(delivery, (999 * len(delivery) + 999) // 1000 - 1)[
                        (999 * len(delivery) + 999) // 1000 - 1
                    ]
                )
                / 1000,
                overall_mean=float(delivery.mean()) / 1000,
                writer_mean=float(front.mean()) / 1000,
                over8ms=int((delivery > 8000000).sum()),
            )
        )
    write(d / "kinds.csv", kind_rows)
    del tags, select, delivery, front
    cost = lat.old.rows(d / "batch_cost.csv")
    assert len(cost) == len(groups) and all(
        x["rows"] == y["rows"] and x["file"] == y["file"] and x["end"] <= y["time"]
        for x, y in zip(cost, groups)
    )
    during = [r for r in cost if lo <= r["start"] < hi]
    row["batches"] = len(during)
    row["write_cpu_us"] = float(np.mean([r["cpu_ns"] for r in during])) / 1000
    latency("write", np.array([r["end"] - r["start"] for r in during]))
    frames = [r for r in lat.old.rows(d / "process.csv") if lo <= r["time"] < hi]
    h, z = frames[0], frames[-1]
    dt = (z["time"] - h["time"]) / N
    row.update(
        cpu=(z["ticks"] - h["ticks"]) * 100 / os.sysconf("SC_CLK_TCK") / dt,
        rss_mib=max(x["rss_kib"] for x in frames) / 1024,
        write_mib_s=(z["write_bytes"] - h["write_bytes"]) / 2**20 / dt,
        writes_s=(z["writes"] - h["writes"]) / dt,
    )
    sched = list(csv.DictReader((d / "sched.csv").open()))
    for role in ("book", "writer", "bg", "feed"):
        sub = [r for r in sched if r["role"] == role and lo <= int(r["time"]) < hi]
        a, c = sub[0], sub[-1]
        diff = lambda key: int(c[key]) - int(a[key])
        row[role + "_cpu"] = diff("cpu_ns") * 100 / diff("time")
        row[role + "_runq_ms_s"] = diff("runq_ns") * 1000 / diff("time")
        row[role + "_mask"] = a["allowed"]
        row[role + "_inv"] = diff("involuntary")
        assert all(x["allowed"] == a["allowed"] for x in sub)
    return row


def trial(phase, arm, rate, idx, seconds=10, burst=0, mode="standard", perf=""):
    w, g = (5, 2) if seconds == 60 else (2, 2)
    name = f"{phase}-{rate}-{idx}-{arm}"
    d = out / name
    if (d / "row.json").exists():
        old = json.loads((d / "row.json").read_text())
        assert (old["mode"], old["seconds"], old["burst"]) == (mode, seconds, burst)
        return
    print(time.strftime("%H:%M:%S"), name, "start", flush=True)
    assert shutil.disk_usage(out).free > 2.1e9
    arms = arm.split("+")
    cpu = next((x for x in arms if x in ["pin3", "avoid3", "pair3", "pair2"]), "free")
    binary = "+".join(x for x in arms if x != cpu) or "F"
    run.BIN = b / "variants" / binary / "service"
    assert run.BIN.exists(), run.BIN
    params = dict(warm=w, seconds=seconds, guard=g)
    row = dict(
        name=name,
        phase=phase,
        arm=arm,
        idx=idx,
        rate=rate,
        mode=mode,
        burst=burst,
        **params,
    )
    with ExitStack() as stack, ThreadPoolExecutor(3) as pool:

        def env(role):
            if role == "publish":
                p = d / "production.yaml"
                p.write_text(
                    p.read_text().replace(
                        "receive_mode: standard", "receive_mode: " + mode
                    )
                )
                for f in ("t2", "t10", "add", "send"):
                    fd = os.memfd_create(f)
                    stack.callback(os.close, fd)
                    (d / (f + ".bin")).symlink_to(f"/proc/{os.getpid()}/fd/{fd}")
            return dict(
                os.environ,
                QL_STRIDE="256" if phase == "retry" else "0",
                QL_BURST=str(burst),
                F_CPU=cpu,
            )

        run.run(d, params, rate, "C", child_env=env, observer=Observer(pool, perf))
        if perf:
            import diagnose

            diagnose.deliver(d)
        summarize(d, row)
        (d / "row.json").write_text(json.dumps(row, indent=2, allow_nan=False))
        for f in ("t2", "t10", "add", "send"):
            (d / (f + ".bin")).unlink()
    for f in ("batches.csv", "batch_cost.csv", "sched.csv", "final.txt"):
        p = d / f
        with gzip.open(str(p) + ".gz", "xb", compresslevel=1) as z:
            z.write(p.read_bytes())
        assert gzip.open(str(p) + ".gz", "rb").read() == p.read_bytes()
        p.unlink()
    if phase == "retry":
        for p in [d / "index.bin", *d.glob("t*.bin")]:
            if p.exists():
                p.unlink()
    shutil.rmtree(d / "parquet")
    print(
        time.strftime("%H:%M:%S"),
        name,
        row["status"],
        *[
            round(row[k], 3)
            for k in ("market_p999", "writer_p999", "overall_p999", "cpu")
        ],
        flush=True,
    )


if __name__ == "__main__":
    for task in sys.argv[1:]:
        if task == "screen":
            for i in [1, 2]:
                for rate in ([100000, 1250000] if i == 1 else [1250000, 100000]):
                    for group, arms in [
                        ("io", "F prealloc combine both memfd"),
                        ("cpu", "F pin3 avoid3 pair3 pair2"),
                        ("book", "F dispatch lookup combined"),
                    ]:
                        for arm in arms.split()[:: 1 if i == 1 else -1]:
                            trial(group, arm, rate, i)
        elif task == "smoke":
            for a in ["F", "both", "memfd", "pair3", "combined"]:
                trial("smoke", a, 100000, 1, 1)
        else:
            raise ValueError(task)
