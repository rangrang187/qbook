"""独立核验组合实验归档。--partial 可检查进行中的实验，--confirm-rates 指定长测矩阵。"""

import argparse
import csv
import fcntl
import hashlib
import json
import math
import os
import re
from bisect import bisect_left
from collections import Counter
from pathlib import Path
from statistics import mean, median

NS = 10**9
INITIAL = 100_000
KINDS = ("base", "spin", "async", "combo")
RATES = (100000, 500000, 1000000, 1200000, 1250000)
TIMING = {"diagnosis": (1, 2, 1), "matrix": (1, 4, 1), "confirm": (5, 15, 2)}


def need(ok, reason):
    if not ok:
        raise ValueError(reason)


def read(path):
    return json.loads(path.read_text())


def rows(path):
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_build(root):
    # 环境中记录原二进制。临时目录已清理时仅核验仍在的源码清单。
    log = (root / "environment.txt").read_text()
    recorded = re.findall(r"^([a-f0-9]{64})  .*/study/study$", log, flags=re.MULTILINE)
    need(bool(recorded), "缺少实验二进制 SHA-256")
    checked = dict(study=recorded[0], binary_verified=False)
    if os.environ.get("QW_BUILD"):
        binary = Path(os.environ["QW_BUILD"]) / "study/study"
        if binary.exists():
            need(sha(binary) == recorded[0], "实验二进制 SHA-256 不一致")
            checked["binary_verified"] = True
    manifest = root / "sources.sha256"
    if manifest.exists():
        repo = Path(__file__).resolve().parents[2]
        for line in manifest.read_text().splitlines():
            digest, name = line.split(maxsplit=1)
            path = (repo / name).resolve()
            need(path.is_relative_to(repo) and sha(path) == digest, f"源码 SHA-256 不符 {path}")
        checked["sources"] = sha(manifest)
    return checked


def check_cpu(d, m, a, b):
    bg = m["kind"] in ("async", "combo")
    need((d / "bg-tid").exists() == bg, "后台线程标识")
    tids = [int(p.read_text()) for p in d.glob("tid-*")]
    if bg:
        tids.append(int((d / "bg-tid").read_text()))
    need(min(tids) > 0 and len(tids) == len(set(tids)) == 4 + bg, "线程 ID")
    samples = [x for x in rows(d / "resources.csv") if a <= int(x["time"]) <= b]
    need(len(samples) >= 2, "缺少窗内 CPU 采样")
    hz = os.sysconf("SC_CLK_TCK")
    for key in ("writer", "bg", "service", "feed", "book"):
        cpu = []
        for x, y in zip(samples, samples[1:]):
            ticks = int(y[key + "_ticks"]) - int(x[key + "_ticks"])
            dt = int(y["time"]) - int(x["time"])
            need(ticks >= 0 and dt > 0, key + " 资源时间倒退")
            cpu.append(ticks * NS * 100 / hz / dt)
        need(math.isclose(mean(cpu), m[key + "_cpu"]), key + " CPU")
    need(math.isclose(m["writer_total_cpu"], m["writer_cpu"] + m["bg_cpu"]), "合计 CPU")
    need((m["bg_cpu"] > 0) == bg == (m["overlap_s"] > 0), "后台写入与 Add 重叠")
    if m["stride"]:
        diag = read(d / "idle.json")
        need((diag["sleep"]["n"] == 0) == (m["kind"] in ("spin", "combo")), "空队列休眠")
        need(diag["queue_lo"] == m["stats"]["queue"], "排队时间下界")
        for k in ("n", "tail_n"):
            total = m["n"] if k == "n" else diag[k]
            need(sum(x[k] for x in diag["groups"].values()) == total, "相交区间分组")


def check_blocks(d, m, a, b):
    for key in ("record", "feed"):
        prev = count = wait = failures = 0
        for x in rows(d / (key + "_blocks.csv")):
            start, end = int(x["begin"]), int(x["end"])
            need(prev <= start < end and int(x["failures"]) > 0, key + " 阻塞时序")
            prev = end
            dt = min(b, end) - max(a, start)
            if dt > 0:
                count += 1
                wait += dt
                failures += int(x["failures"])
        need((count, wait, failures) == (m[key + "_blocks"], m[key + "_block_ns"],
                                         m[key + "_failures"]), key + " 阻塞统计")


def event_rows(n):
    # 每完整 100 条含 55 条订单、10 条成交、35 条撤单。
    need(n % 100 == 0, "事件分布要求完整百条组")
    return {"orders.parquet": INITIAL + n * 55 // 100, "trades.parquet": n // 10,
            "cancels.parquet": n * 35 // 100}


def check_files(d, m, n, a, b):
    svc, = rows(d / "service.csv")
    times = [int(svc[k]) for k in (
        "last_add", "stop", "feed_join", "book_join", "close_start", "close_end",
        "writer_join", "metrics_join", "joined", "returned",
    )]
    need(b < times[0] and times == sorted(times), "关闭时序")
    need(m["close_ms"] == (times[5] - times[4]) / 1e6, "Close 耗时")
    count = n + INITIAL
    need(int((d / "verified").read_text()) == m["verified"] == count, "逐行读回计数")
    metrics = rows(d / "metrics.csv")[-1]
    need(int(metrics["dropped"]) == 0 and all(
        int(metrics[k]) == count for k in ("feed", "decoded", "book", "added")
    ), "最终指标")
    snaps = int(metrics["snapshots"])
    need(snaps > 0 and snaps % 100 == 0, "快照行数")
    expected = {**event_rows(n), "levels.parquet": 0, "books.parquet": snaps}
    at_cutoff = Counter()
    files = rows(d / "compression.csv")
    need(len(files) == 5 and {x["file"]: int(x["rows"]) for x in files} == expected,
         "五类文件行数")
    need(sum(int(x["bytes"]) for x in files) == m["parquet_bytes"], "文件大小")
    batches, spans = rows(d / "batches.csv"), rows(d / "write.csv")
    totals = Counter()
    # done[i] 只计前 i 次成功回调内的行情，逐批扣除初始行。
    done, stamps, prev, busy, calls = [0], [], 0, 0, 0
    for row, interval in zip(batches, spans, strict=True):
        name, size, t = row["file"], int(row["rows"]), int(row["time"])
        x, y = int(interval["start"]), int(interval["end"])
        need(prev <= x <= y <= t <= times[5], "WriteTable 时序")
        prev = t
        need(0 < size == min(1024, expected[name] - totals[name]), "批次尺寸")
        totals[name] += size
        if t < b:
            at_cutoff[name] += size
        stamps.append(t)
        done.append(max(0, totals["orders.parquet"] - INITIAL)
                    + totals["trades.parquet"] + totals["cancels.parquet"])
        if x < b and y > a:
            calls += 1
            busy += min(b, y) - max(a, x)
    need(all(totals[k] == v for k, v in expected.items()) and done[-1] == n, "回调行数")
    need(math.isclose(m["write_pct"], 100 * busy / (b - a))
         and m["stats"]["write"]["n"] == calls, "WriteTable 占用")
    # bisect_left 等价于 searchsorted(..., side="left")，右端点的回调留给下一窗。
    written = [done[bisect_left(stamps, t)] for t in range(a, b + 1, NS // 10)]
    # 从各文件分别扣掉末秒之前的计划行，防止将上一秒的积压误作末秒计划完成量。
    before = event_rows((m["warm"] + m["seconds"] - 1) * m["rate"])
    last_cohort = sum(max(0, at_cutoff[k] - v) for k, v in before.items())
    return written, snaps, len(batches), last_cohort


def check_windows(d, m, written, last_cohort):
    r, s = m["rate"], m["seconds"]
    series = rows(d / "windows.csv")
    need([int(x["start_ms"]) for x in series] == list(range(0, s * 1000, 100)), "100ms 时间轴")
    for key in ("market", "writer"):
        q = [float(x[key + "_p99_us"]) for x in series]
        v = m["stats"][key]
        need(v["min"] <= min(q) <= v["p99"] <= max(q) <= v["max"], key + " 窗口 P99")
    windows = dict(m["windows"])
    windows["written"] = [written[i] - written[i-10] for i in range(10, len(written), 10)]
    for k, values in windows.items():
        need(len(values) == s and min(values) >= 0 and mean(values) == m[k + "_s"], k + " 吞吐")
    # 反推出起点存量。后续各 100ms 端点都用批次完成数和存量重建累计值。
    book = [n + int(x["end_unwritten"]) for n, x in zip(written[1:], series, strict=True)]
    add = [n - int(x["end_unadded"]) for n, x in zip(book, series, strict=True)]
    for k, counts, peak in (("book", book, "peak_unwritten"), ("added", add, "peak_unadded")):
        counts.insert(0, counts[-1] - sum(windows[k]))
        need(counts == sorted(counts) and all(
            0 <= n <= r * m["warm"] + i * r // 10 for i, n in enumerate(counts)
        ), k + " 累计完成数")
        need([counts[i] - counts[i-10] for i in range(10, len(counts), 10)] == windows[k],
             k + " 每秒完成数")
        gaps = [x - y for x, y in zip(book, written if k == "book" else add, strict=True)]
        need(min(gaps) >= 0 and max(gaps) == m[peak], peak)
    need(book[-1] - book[0] - (written[-1] - written[0]) == m["pending_delta"], "积压变化")
    growth = m["late_last_ns"] - m["late_first_ns"]
    off = {k: [i + 1 for i, v in enumerate(seq) if abs(v - r) * 100 > r]
           for k, seq in windows.items()}
    send_ok = not off["sent"] and growth <= 1_000_000
    rate_ok = send_ok and all(abs(sum(windows[k]) - r * s) * 100 <= r * s
                              for k in ("received", "book", "added"))
    need(send_ok == m["send_ok"] and rate_ok == m["rate_ok"], "达标判断")
    target = (m["warm"] + s) * r
    remaining = dict(book=target-book[-1], added=target-add[-1], written=target-written[-1])
    need(0 <= last_cohort <= r and last_cohort >= r - remaining["written"], "末秒批次完成量")
    return dict(send_ok=send_ok, rate_ok=rate_ok, growth_ns=growth,
                off_seconds={k: v for k, v in off.items() if v},
                last_second={k: seq[-1] for k, seq in windows.items()},
                unfinished_at_cutoff=remaining,
                last_cohort_complete=dict(book=max(0, r - remaining["book"]),
                                          added=max(0, r - remaining["added"]),
                                          written=last_cohort))


def inspect(d, phase, r, k):
    m, trial = read(d / "summary.json"), read(d / "trial.json")
    w, s, g = TIMING[phase]
    n = r * (w + s + g)
    expect = dict(phase=phase, kind=k, rate=r, warm=w, seconds=s, guard=g,
                  args=[str(r), str(w), str(s), str(g), "C"], stride=int(phase == "diagnosis"),
                  burst=0, pause=-1, mode="C", receive="low_latency", status="CHECKED", exits=[0, 0])
    need(all(trial[key] == value for key, value in expect.items()), "试验参数")
    need(all(m[key] == value for key, value in trial.items()) and m["name"] == d.name
         and m["n"] == r * s, "汇总元数据")
    log = (d / "service.log").read_text()
    need(all(x in log for x in ("mode=Mbo", "receive_mode=low_latency", "batch_rows=1024",
                                "feed_queue=16384/16384", "record_queue=16384/16384",
                                "snapshot_ms=3000", "service_stopped")), "服务配置或关闭")
    origin = int((d / "origin").read_text())
    a, b = origin + w * NS, origin + (w + s) * NS
    pub, = rows(d / "publisher.csv")
    need(int(pub["origin"]) == origin and int(pub["sent"]) == n and int(pub["last"]) > b, "发送记录")
    for key in ("late", "market", "send_book", "scheduled_book", "writer", "batch", "send_batch", "send_add"):
        stats = m["stats"][key]
        q = [stats[x] for x in ("min", "p1", "p5", "p50", "p90", "p95", "p99", "p999", "p9999", "max")]
        need(stats["n"] == r * s and q == sorted(q) and 0 <= q[0] <= stats["mean"] <= q[-1], key)
    st = m["stats"]
    for dest, x, y in (("send_add", "send_book", "writer"), ("send_batch", "send_book", "batch"),
                       ("scheduled_book", "send_book", "late")):
        need(math.isclose(st[dest]["mean"], st[x]["mean"] + st[y]["mean"]), dest + " 均值")
    check_cpu(d, m, a, b)
    check_blocks(d, m, a, b)
    written, snaps, calls, last_cohort = check_files(d, m, n, a, b)
    audit = check_windows(d, m, written, last_cohort)
    return m, dict(audit, origin=origin, snapshots=snaps, callbacks=calls,
                   summary_sha256=sha(d / "summary.json"))


def compare(pairs):
    # 差值为 V3 减对照，负数更小。只在双方均达标时汇总延迟收益。
    valid = [(i, x, y) for i, x, y in pairs if x["rate_ok"] and y["rate_ok"]]
    out = dict(paired=[i for i, _, _ in pairs], valid=[i for i, _, _ in valid])
    if not valid:
        return out
    fields = {f"{k}_{p}_us": (lambda m, k=k, p=p: m["stats"][k][p])
              for k in ("market", "send_book", "writer", "batch", "send_batch")
              for p in ("p50", "p99", "p999")}
    for k in ("writer_total_cpu", "service_cpu", "record_block_ns", "over_1ms"):
        fields[k] = lambda m, k=k: m[k]
    for key, value in fields.items():
        delta = [round(value(x) - value(y), 6) for _, x, y in valid]
        out[key] = dict(delta=delta, median=median(delta), wins=sum(v < 0 for v in delta),
                        ties=delta.count(0), losses=sum(v > 0 for v in delta))
    return out


def audit(root, confirm):
    build = check_build(root)
    trials, reports, comparisons, missing = {}, {}, {}, []
    rates = {"diagnosis": (100000,), "matrix": RATES, "confirm": confirm}
    for phase, group in rates.items():
        for r in group:
            rounds = range(1 if phase == "diagnosis" else 3)
            for i in rounds:
                for k in KINDS:
                    name = f"{phase}-{r}-{k}-{i}"
                    if not (root / name / "summary.json").exists():
                        missing.append(name)
                        continue
                    try:
                        trials[name], reports[name] = inspect(root / name, phase, r, k)
                    except Exception as error:
                        raise ValueError(f"{name} {error}") from error
                order = [f"{phase}-{r}-{k}-{i}" for k in KINDS]
                if all(name in reports for name in order):
                    observed = sorted(order, key=lambda name: reports[name]["origin"])
                    if phase != "diagnosis":
                        row = (RATES.index(r) if r in RATES else 0) + i
                        order = [order[(row+j) % 4] for j in (0, 1, 3, 2)]
                    need(observed == order, f"{phase}-{r}-{i} 各方案执行次序")
            for ref in ("async", "base"):
                pairs = []
                for i in rounds:
                    x, y = (trials.get(f"{phase}-{r}-{k}-{i}") for k in ("combo", ref))
                    if x and y:
                        pairs.append((i, x, y))
                if pairs:
                    comparisons[f"{phase}-{r}-combo_vs_{ref}"] = compare(pairs)
    unexpected = sorted(d.name for d in root.iterdir() if d.is_dir() and d.name not in trials
                        and d.name not in missing and d.name != "handoff" and not d.name.startswith("interrupted-"))
    need(not unexpected, f"计划外分组 {unexpected}")
    return dict(build_sha256=build, complete=len(reports), missing=missing,
                interrupted=sorted(d.name for d in root.glob("interrupted-*")),
                verified=sum(m["verified"] for m in trials.values()),
                measured=sum(m["n"] for m in trials.values()),
                snapshots=sum(v["snapshots"] for v in reports.values()),
                callbacks=sum(v["callbacks"] for v in reports.values()),
                send_failed=[k for k, v in reports.items() if not v["send_ok"]],
                rate_failed=[k for k, v in reports.items() if not v["rate_ok"]],
                trials=reports, paired=comparisons)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--partial", action="store_true")
    parser.add_argument("--confirm-rates", nargs="+", type=int)
    args = parser.parse_args()
    root = Path(os.environ["QW_RESULTS"])
    lock_path = root / ".lock"
    with (lock_path if lock_path.exists() else root / "environment.txt").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        confirm = args.confirm_rates or sorted({
            int(d.name.split("-")[1]) for d in root.glob("confirm-*-*-*") if d.is_dir()
        })
        need(len(set(confirm)) == len(confirm), "长测档位重复")
        result = audit(root, confirm)
        need(result["complete"] and (args.partial or not result["missing"]), result["missing"])
        (root / "audit.json").write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
        print({k: v for k, v in result.items() if k not in ("trials", "paired", "missing")})
        print("待完成", len(result["missing"]))


if __name__ == "__main__":
    main()
