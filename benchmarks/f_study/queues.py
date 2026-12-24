"""单独的复现诊断，保留重试和快照区间，不计入性能排名。"""

import csv
import json
import numpy as np
from run import out, trial
from diagnose import _intersections


def waits(d):
    origin = int((d / "origin").read_text())
    lo, hi = origin + 2 * 10**9, origin + 12 * 10**9
    events = list(csv.DictReader((d / "waits.csv").open()))
    rows = []
    for kind in ("book_full", "feed_full", "snapshot"):
        spans = [
            (int(r["begin"]), int(r["end"]))
            for r in events
            if r["kind"] == kind and int(r["begin"]) < hi and int(r["end"]) > lo
        ]
        gaps = [
            r
            for r in csv.DictReader((d / "perf/gaps.csv").open())
            if int(r["inside"]) and float(r["active_us"]) >= 100
        ]
        a, b = [
            np.array([int(x[k]) for x in gaps], dtype=np.int64)
            for k in ["begin_ns", "end_ns"]
        ]
        total = _intersections(spans, a, b)
        rows.append(
            dict(
                kind=kind,
                waits=len(spans),
                elapsed_us=sum(min(y, hi) - max(x, lo) for x, y in spans) / 1000,
                gaps=len(a),
                gaps_hit=int(np.count_nonzero(total)),
                overlap_us=float(total.sum()) / 1000,
                gaps_us=float((b - a).sum()) / 1000,
            )
        )
    with (d / "retry.csv").open("w") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    print(d.name, rows, flush=True)


if __name__ == "__main__":
    for arm in ["F", "combine+lookup+pair2"]:
        trial("retry", arm, 1250000, 1, perf="switch")
        waits(out / ("retry-1250000-1-" + arm))
