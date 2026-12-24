"""从分批证据独立核对写入耗时和计时边界，按文件导出。"""

import csv, gzip, json
from pathlib import Path
from collections import defaultdict
from statistics import mean
from inspect_rows import load

out = Path("results/benchmarks/f-study")
records = []
for r in load(out):
    d = out / r["name"]
    p = d / "batch_cost.csv.gz"
    if not p.exists():
        continue
    start = int((d / "origin").read_text()) + r["warm"] * 10**9
    stop = start + r["seconds"] * 10**9
    groups = defaultdict(list)
    with gzip.open(p, "rt") as f, gzip.open(d / "batches.csv.gz", "rt") as g:
        for a, b in zip(csv.DictReader(f), csv.DictReader(g), strict=True):
            assert (a["file"], a["rows"]) == (b["file"], b["rows"]) and int(
                a["start"]
            ) <= int(a["end"]) <= int(b["time"])
            if start <= int(a["start"]) < stop:
                groups[a["file"].split(".")[0]].append(
                    (int(a["rows"]), int(a["end"]) - int(a["start"]), int(a["cpu_ns"]))
                )
    assert sum(len(x) for x in groups.values()) == r["batches"]
    by_file = (
        {x["file"]: x for x in csv.DictReader((d / "kinds.csv").open())}
        if (d / "kinds.csv").exists()
        else {}
    )
    for k, v in groups.items():
        sizes, wall, cpu = zip(*v)
        fields = dict(
            name=r["name"],
            phase=r["phase"],
            arm=r["arm"],
            rate=r["rate"],
            status=r["status"],
            file=k,
            batches=len(v),
            partial_batches=sum(x < 1024 for x in sizes),
            mean_rows=mean(sizes),
            wall_us=mean(wall) / 1000,
            cpu_us=mean(cpu) / 1000,
            max_us=max(wall) / 1000,
            over1ms=sum(x > 1e6 for x in wall),
        )
        fields.update(
            {
                m: by_file.get(k, {}).get(m, "")
                for m in (
                    "count",
                    "overall_p999",
                    "overall_mean",
                    "writer_mean",
                    "over8ms",
                )
            }
        )
        records.append(fields)
with (out / "files.csv").open("w", encoding="utf-8-sig") as f:
    wr = csv.DictWriter(f, fieldnames=list(records[0]))
    wr.writeheader()
    wr.writerows(records)
