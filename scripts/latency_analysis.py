"""独立重建计划、发送、接收、更新、写入时间。所有延迟以微秒归档。"""

import argparse, csv, importlib.util, json, os, hashlib, statistics, sys
from pathlib import Path
import numpy as np

spec = importlib.util.spec_from_file_location(
    "e2e", Path(__file__).with_name("analyse-e2e-benchmarks.py")
)
old = importlib.util.module_from_spec(spec)
spec.loader.exec_module(old)
check = old.check
NS = 10**9


def stats(v):
    check(len(v) > 0 and v.min() >= 0, "空样本或时间倒退")
    q = [100, 500, 5000, 9000, 9500, 9900, 9990, 9999]
    n = len(v)
    idx = [(n * k + 9999) // 10000 - 1 for k in q]
    ordered = np.partition(v, idx)
    result = dict(
        n=n,
        min=float(v.min()) / 1000,
        max=float(v.max()) / 1000,
        mean=float(v.mean()) / 1000,
    )
    for name, i, k in zip(
        ("p1", "p5", "p50", "p90", "p95", "p99", "p999", "p9999"), idx, q
    ):
        result[name] = float(ordered[i]) / 1000 if n * (10000 - k) >= 10000 else None
    return result


def due(index, rate, burst):
    if burst:
        index = index - (index % rate) % burst
    return index * NS // rate


def distribution(v):
    edges = np.geomspace(0.001, max(0.002, float(v.max()) / 1000 + 0.001), 201)
    edges = np.r_[0, edges]
    hist = np.histogram(v / 1000, bins=edges)[0]
    y = np.linspace(0, 100, 501)
    # 最近秩；保留极值及常用分位数的精确原始坐标。
    y = np.unique(np.r_[y, 0.01, 0.1, 99.9, 99.99])
    return dict(edges=edges.tolist(), counts=hist.tolist()), dict(
        x=(np.quantile(v, y / 100, method="inverted_cdf") / 1000).tolist(), y=y.tolist()
    )


def analyze(d):
    meta = json.loads((d / "trial.json").read_text())
    check(meta["status"] == "CHECKED", str(d) + " 未完成验证")
    kind = d.name.split("-")[0]
    b = int(d.name.split("-")[1]) if kind == "burst" else 0
    r, w, s, g = [meta[x] for x in ["rate", "warm", "seconds", "guard"]]
    n = (w + s + g) * r
    window = slice(w * r, (w + s) * r)
    origin = int((d / "origin").read_text())
    lo = origin + w * NS
    hi = lo + s * NS

    def arr(name):
        return np.memmap(d / (name + ".bin"), dtype="<i8", mode="r")

    result = dict(
        meta,
        kind=kind,
        burst=b,
        trial=d.name,
        status="OK",
        stats={},
        segments={},
        cpu_ns_per_event=None,
    )
    st = result["stats"]
    if kind != "cal":
        check(int((d / "verified").read_text()) == n + 100000, "读回数量")
        service = old.rows(d / "service.csv")[0]
        result.update(
            cpu_ns_per_event=service["cpu_ns"] / n,
            close_ms=(service["close_end"] - service["close_start"]) / 1e6,
        )
    if kind == "base":
        return result
    send = arr("send").reshape(-1, 2)
    check(
        len(send) == n
        and (send[:, 1] >= send[:, 0]).all()
        and (send[1:, 0] >= send[:-1, 1]).all(),
        "发送时间",
    )
    sent = send[window, 0]
    schedule = origin + due(np.arange(window.start, window.stop), r, b)
    st["late"] = stats(sent - schedule)
    st["send_call"] = stats(send[window, 1] - sent)

    def rates(v, key):
        check(len(v) == n and (v[1:] >= v[:-1]).all(), "时序缺失或乱序 " + key)
        per = np.diff(np.searchsorted(v, lo + np.arange(s + 1) * NS))
        result[key + "_windows"] = per.tolist()
        result[key + "_s"] = float(per.mean())
        if (
            abs(per.mean() - r) > max(1, 0.01 * r)
            or key == "sent"
            and (abs(per - r) > max(1, 0.01 * r)).any()
        ):
            result["status"] = "OFF_TARGET"

    rates(send[:, 1], "sent")
    if np.median(sent[-r:] - schedule[-r:]) - np.median(sent[:r] - schedule[:r]) > 1e6:
        result["status"] = "LATE"
    if kind == "cal":
        return result
    recv, book = arr("t2"), arr("t10")
    encoded = arr("add").view("<u8")
    added = (encoded & ((1 << 62) - 1)).astype(np.int64)
    for v, key in [(recv, "received"), (book, "book"), (added, "added")]:
        rates(v, key)
    check(
        (recv >= send[:, 0]).all() and (book >= recv).all() and (added >= book).all(),
        "跨线程时序异常",
    )
    batch = old.completion_times(encoded >> 62, old.rows(d / "batches.csv"), 100000, service=service)
    check((batch >= book).all(), "批次早于更新")
    market = book[window] - recv[window]
    st["market"] = stats(market)
    st["transport"] = stats(recv[window] - sent)
    st["send_book"] = stats(book[window] - sent)
    st["scheduled_book"] = stats(book[window] - schedule)
    st["add"] = stats(added[window] - sent)
    st["batch"] = stats(batch[window] - sent)
    result["close_batch"] = int((batch[window] >= service["close_start"]).sum())
    result["hist"], result["cdf"] = distribution(market)
    result["jitter_us"] = (
        st["market"]["p99"] - st["market"]["p50"]
        if st["market"]["p99"] != None
        else None
    )
    result["series"] = [stats(x) for x in np.array_split(market, 10 * s)]
    result["resources"] = old.resources(d, lo, hi, os.sysconf("SC_CLK_TCK"))
    metrics = [x for x in old.rows(d / "metrics.csv") if lo <= x["time"] < hi]
    result["queue"] = [
        [x["decoded"] - x["book"], x["book"] - x["added"]] for x in metrics
    ]
    if len(metrics) >= 10:
        q = np.array(result["queue"])
        if (
            np.median(q[-5:], axis=0) - np.median(q[:5], axis=0) > max(128, 0.005 * r)
        ).any():
            result["status"] = "BACKLOG"
    if b:
        # 每组最后一笔响应减去该组发完的时刻。与从计划时刻起算的追平耗时分列。
        starts = np.flatnonzero(np.r_[True, schedule[1:] != schedule[:-1]])
        ends = np.r_[starts[1:] - 1, len(schedule) - 1]
        for name, t in [("book", book), ("writer", added)]:
            st[name + "_catchup"] = stats(t[window][ends] - schedule[starts])
            st[name + "_drain"] = stats(
                np.maximum(0, t[window][ends] - send[window, 1][ends])
            )
    if (d / "index.bin").exists():
        idx = arr("index")
        check(
            idx.min() >= 0 and idx.max() < n and np.all(np.diff(idx) > 0),
            "抽样索引错误",
        )
        mask = (idx >= window.start) & (idx < window.stop)
        i = idx[mask]
        t = {k: arr("t" + str(k))[mask] for k in [3, 4, 5, 6, 7, 8, 9, 11, 12, 15, 16]}
        t.update({2: recv[i], 10: book[i], 13: added[i]})
        for x, y in [
            (2, 3),
            (3, 4),
            (4, 15),
            (15, 5),
            (15, 6),
            (6, 7),
            (7, 8),
            (8, 9),
            (9, 10),
            (10, 16),
            (16, 11),
            (16, 12),
            (12, 13),
        ]:
            check((t[y] >= t[x]).all(), f"时间戳异常 {x}->{y}")
        for k, x, y in [
            ("decode", 3, 4),
            ("apply", 7, 10),
            ("update", 8, 9),
            ("writer", 12, 13),
        ]:
            st[k] = stats(t[y] - t[x])
        for name, prev, a, z, pop in [
            ("feed", 4, 15, 5, 6),
            ("record", 10, 16, 11, 12),
        ]:
            upper = np.minimum(t[z], t[pop])
            st[name + "_queue_lo"] = stats(t[pop] - upper)
            st[name + "_queue_hi"] = stats(t[pop] - t[a])
            st[name + "_forward_lo"] = stats(t[a] - t[prev])
            st[name + "_forward_hi"] = stats(upper - t[prev])
        m = t[10] - t[2]
        parts = dict(
            decode=t[4] - t[3],
            feed_queue=t[6] - np.minimum(t[5], t[6]),
            apply=t[10] - t[7],
        )
        parts["other"] = m - sum(parts.values())
        for key, sel in [
            ("all", slice(None)),
            ("tail", m >= np.quantile(m, 0.99, method="inverted_cdf")),
        ]:
            result["segments"][key] = {
                k: float(v[sel].mean()) / 1000 for k, v in parts.items()
            }
        waits = {}
        with (d / "waits.csv").open() as f:
            for x in csv.DictReader(f):
                a, z = int(x["begin"]), int(x["end"])
                if lo <= a < hi:
                    waits.setdefault(x["kind"], []).append((a, z))
        for key, x in waits.items():
            a, z = np.array(x).T
            st[key] = stats(z - a)
            if key == "book_idle":
                last = np.searchsorted(a, t[5], side="right") - 1
                hit = (last >= 0) & (t[5] < z[last]) & (t[6] >= t[5])
                result["idle_overlap"] = float(hit.mean())
                for label, sel in [("during_idle", hit), ("outside_idle", ~hit)]:
                    if sel.any():
                        st[label] = stats(m[sel])
    return result


def archive(d):
    f = d / "summary.json"
    if not f.exists():
        m = analyze(d)
        f.write_text(json.dumps(m, allow_nan=False))
        (d / "summary.sha256").write_text(hashlib.sha256(f.read_bytes()).hexdigest())
    check(
        (d / "summary.sha256").read_text()
        == hashlib.sha256(f.read_bytes()).hexdigest(),
        "归档校验失败",
    )
    return json.loads(f.read_text())


if __name__ == "__main__":
    for d in sorted(Path(sys.argv[1]).glob("*/trial.json")):
        if json.loads(d.read_text())["status"] == "CHECKED":
            m = archive(d.parent)
            print(m["trial"], m["status"], m["stats"].get("market"), flush=True)
