"""同一对的两边都通过速率筛查才纳入主对照，并另算全轮次的敏感性。"""

from inspect_rows import load, med
import csv
from pathlib import Path
from statistics import median

out = Path("results/benchmarks/f-study")
data = load(out)
long = [r for r in data if r["phase"] == "long"]
refs = {x["idx"]: x for x in long if x["arm"] == "F"}
pairs = [(refs[x["idx"]], x) for x in long if x["arm"] != "F" and x["idx"] in refs]
fields = "market_mean market_p50 market_p99 market_p999 market_p9999 market_max market_gt1ms writer_mean writer_p50 writer_p99 writer_p999 writer_gt1ms batch_p999 overall_mean overall_p50 overall_p99 overall_p999 internal_p999 sendbook_p999 write_mean write_cpu_us write_p99 write_max cpu book_runq_ms_s bg_runq_ms_s writer_runq_ms_s late_p999 late_max bytes_row".split()
items = []
for name, subset in [
    ("达标配对", [(a, b) for a, b in pairs if a["status"] == b["status"] == "OK"]),
    ("全部配对", pairs),
]:
    if not subset:
        continue
    for k in fields:
        v = [(a[k], b[k]) for a, b in subset]
        x, y = map(median, zip(*v))
        wins = sum(a > b for a, b in v)
        items.append(
            dict(
                scope=name,
                key=k,
                pairs=len(subset),
                F=x,
                candidate=y,
                change_pct=(y / x - 1) * 100 if x else None,
                lower=wins,
                median_difference=median(b - a for a, b in v),
            )
        )
if items:
    with (out / "comparison.csv").open("w", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=items[0].keys())
        w.writeheader()
        w.writerows(items)
    for r in items:
        print(
            r["scope"],
            r["key"],
            round(r["F"], 4),
            round(r["candidate"], 4),
            round(r["change_pct"] or 0, 2),
            r["lower"],
            r["pairs"],
        )
