"""复核矩阵覆盖、文件行数、关闭、节奏与 CPU 聚合。复核后清理空闲组逐笔副本。"""

import csv, json, os, math
from pathlib import Path
from collections import Counter
from plans import plan
from PIL import Image

root = Path(os.environ["QW_RESULTS"])


def read(p):
    with p.open(encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def need(ok, path):
    if not ok:
        raise ValueError(str(path))


expected = set()
for args in [
    "probe",
    "causal",
    "detail",
    "idle",
    "search 1000000 1250000",
    "control 1250000",
    "split 100000 3 base buffer handoff async defer",
    "split 1250000 3 base async buffer handoff defer",
    "standard 1250000 3 base async",
    "final 1250000 3 base async",
]:
    plan(lambda name, *a, **kw: expected.add(name), ["", *args.split()])
expected.update(f"quiet-{k}-{i}" for k in ("base", "spin") for i in range(3))
status = Counter()
trials = {r["name"]: r for r in read(root / "trials.csv")}
verified = measured = calls = 0
for name in sorted(expected):
    d = root / name
    m = json.loads((d / "trial.json").read_text())
    need(m["status"] == "CHECKED" and m["exits"] == [0, 0], d)
    phase = m.get("phase", "quiet")
    status[phase] += 1
    n = m["rate"] * (m["warm"] + m["seconds"] + m["guard"])
    if m.get("kind") == "cal":
        need(trials[name]["send_ok"] == "True", d)
        continue
    count = int((d / "verified").read_text())
    need(count == n + 100000, d)
    verified += count
    need(
        "receive_mode=" + m.get("receive", "low_latency") + " version=0.6.0"
        in (d / "service.log").read_text(),
        d,
    )
    c = read(d / "compression.csv")
    need(
        len(c) == 5
        and sum(int(x["rows"]) for x in c if x["file"] != "books.parquet") == count,
        d,
    )
    need(sum(int(x["bytes"]) for x in c) == m["parquet_bytes"], d)
    svc = read(d / "service.csv")[0]
    times = [
        int(svc[k])
        for k in (
            "stop",
            "feed_join",
            "book_join",
            "close_start",
            "close_end",
            "writer_join",
            "metrics_join",
            "joined",
            "returned",
        )
    ]
    need(times == sorted(times) and min(times) > 0, d)
    if phase == "control":
        continue
    spans = read(d / "write.csv")
    batches = read(d / "batches.csv")
    need(len(spans) == len(batches), d)
    totals = Counter()
    prev = 0
    for a, b in zip(spans, batches):
        need(prev <= int(a["start"]) <= int(a["end"]) <= int(b["time"]), d)
        prev = int(b["time"])
        totals[b["file"]] += int(b["rows"])
    need(all(int(x["rows"]) == totals[x["file"]] for x in c), d)
    calls += len(spans)
    if phase in ("quiet", "probe"):
        continue
    need(name in trials, d)
    t = trials[name]
    need(int(t["verified"]) == count, d)
    need(
        math.isclose(
            float(t["writer_total_cpu"]), float(t["writer_cpu"]) + float(t["bg_cpu"])
        ),
        d,
    )
    need(m["kind"] == "async" or float(t["overlap_s"]) == 0, d)
    need(int(t["n"]) == m["rate"] * m["seconds"], d)
    measured += int(t["n"])
    windows = read(d / "windows.csv")
    need(len(windows) == m["seconds"] * 10, d)
    for seg in ("market", "send_book", "writer", "batch"):
        v = [
            float(t[seg + "_" + q + "_us"])
            for q in ("min", "p50", "p99", "p999", "max")
        ]
        need(v == sorted(v), d)
    counters = read(d / "metrics.csv")[-1]
    need(
        int(counters["dropped"]) == 0
        and all(int(counters[k]) == count for k in ("feed", "book", "added")),
        d,
    )
    need(not list(d.glob("*.bin")) and not list(d.rglob("*.parquet")), d)
need(len(read(root / "causal.csv")) == 15, root)
need(len(read(root / "per_file.csv")) == 45, root)
need(len(read(root / "silent.csv")) == 6, root)
need(len(trials) == len(expected) - 12, root)
for name in [
    "waiting",
    "idle",
    "causal",
    "split-100000",
    "split-1250000",
    "split-time",
    "final-time",
    "seconds",
]:
    with Image.open(root / (name + ".png")) as im:
        im.verify()
failures = json.loads(next(root.glob("failure-*.json")).read_text())
need(len(failures) == 2 and all(x["service_exit"] == 1 for x in failures), root)
result = dict(
    groups=dict(status),
    complete=len(expected),
    readback_runs=len(expected) - 2,
    verified_including_initial_warm_guard=verified,
    measured=measured,
    write_callbacks=calls,
    failures_checked=len(failures),
    excluded=sorted(p.name for p in root.glob("interrupted-*")),
)
(root / "audit.json").write_text(json.dumps(result, indent=2))
print(result)
# 无行情对照采样点已包含在 silent.csv 和 resources.csv，额外的逐笔文件只用于测试恢复后正常关闭。
for d in root.glob("quiet-*"):
    need(
        (d / "quiet.json").is_file() and int((d / "verified").read_text()) == 101000, d
    )
    for p in [*d.glob("*.bin"), d / "final.txt", *d.glob("parquet/*/*.parquet")]:
        p.unlink(missing_ok=True)
