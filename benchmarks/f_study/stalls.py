"""逐批将长写与 Book 停顿配对。只记录相交时间，不把同一时刻当作因果结论。"""

import csv, gzip, json
from pathlib import Path
from inspect_rows import load
from collections import defaultdict

out = Path("results/benchmarks/f-study")
rows = []
for r in load(out):
    if r["phase"] != "long":
        continue
    d = out / r["name"]
    origin = int((d / "origin").read_text()) + r["warm"] * 10**9
    hi = origin + r["seconds"] * 10**9
    gaps = list(csv.DictReader((d / "gaps_live.csv").open()))
    with gzip.open(d / "sched.csv.gz", "rt") as f:
        samples = [v for v in csv.DictReader(f) if v["role"] == "book"]
    with gzip.open(d / "batch_cost.csv.gz", "rt") as f:
        long_writes = [
            x
            for x in csv.DictReader(f)
            if origin <= int(x["start"]) < hi
            and int(x["end"]) - int(x["start"]) >= 5000000
        ]
    hits = set()
    for x in long_writes:
        a, b = int(x["start"]), int(x["end"])
        overlap = lambda g: max(
            0, min(b, int(g["end_ns"])) - max(a, int(g["begin_ns"]))
        )
        best = max(gaps, key=overlap, default=None)
        data = dict(
            trial=r["name"],
            status=r["status"],
            arm=r["arm"],
            type="batch>=5ms",
            time_s=(a - origin) / 1e9,
            file=x["file"],
            elapsed_ms=(b - a) / 1e6,
            cpu_ms=int(x["cpu_ns"]) / 1e6,
        )
        if best and overlap(best):
            data.update(
                gap_seq=best["seq"],
                gap_ms=float(best["elapsed_us"]) / 1000,
                overlap_ms=overlap(best) / 1e6,
                begin_delta_ms=(int(best["begin_ns"]) - a) / 1e6,
                end_delta_ms=(int(best["end_ns"]) - b) / 1e6,
                unadded=int(best["book_minus_add_begin"]),
            )
            hits.add(best["seq"])
        rows.append(data)
    for g in gaps:
        if float(g["elapsed_us"]) < 1000 or g["seq"] in hits:
            continue
        a = int(g["begin_ns"])
        data = dict(
            trial=r["name"],
            status=r["status"],
            arm=r["arm"],
            type="other Book gap >=1ms",
            time_s=(a - origin) / 1e9,
            gap_seq=g["seq"],
            gap_ms=float(g["elapsed_us"]) / 1000,
            unadded=int(g["book_minus_add_begin"]),
        )
        for v, u in zip(samples, samples[1:]):
            if int(v["time"]) <= a < int(u["time"]):
                data.update(
                    book_wait_in_sample_ms=(int(u["runq_ns"]) - int(v["runq_ns"]))
                    / 1e6,
                    preempt_count_in_sample=int(u["involuntary"])
                    - int(v["involuntary"]),
                    sample_ms=(int(u["time"]) - int(v["time"])) / 1e6,
                )
                break
        rows.append(data)
if rows:
    with (out / "stalls.csv").open("w", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(
            f, fieldnames=list(dict.fromkeys(k for x in rows for k in x))
        )
        writer.writeheader()
        writer.writerows(rows)
