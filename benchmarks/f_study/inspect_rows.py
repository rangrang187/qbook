"""读取已完成的每轮摘要，不合并不同条件。"""

import sys, json, statistics as st
from pathlib import Path
from collections import defaultdict


def load(out):
    rows = [json.loads(p.read_text()) for p in sorted(out.glob("*/row.json"))]
    for r in rows:
        d = out / r["name"]
        assert (
            int((d / "verified").read_text())
            == r["verified"]
            == 100000 + (r["warm"] + r["seconds"] + r["guard"]) * r["rate"]
        )
        assert json.loads((d / "trial.json").read_text())["status"] == "CHECKED"
        assert "receive_mode=" + r["mode"] in (d / "service.log").read_text()
    return rows


def grouped(rows):
    gs = defaultdict(list)
    for r in rows:
        gs[r["phase"], r["rate"], r["arm"]].append(r)
    return gs


def med(rows, key):
    return st.median(r[key] for r in rows)


def inspect(rows, fields):
    for (phase, rate, arm), gr in grouped(rows).items():
        valid = [r for r in gr if r["status"] == "OK"]
        print(
            f"{phase:8} {rate:7} {arm:20} {len(valid)}/{len(gr)}",
            *(round(med(valid or gr, k), 3) for k in fields),
        )


if __name__ == "__main__":
    fields = "market_mean market_p99 market_p999 writer_p999 overall_p999 write_mean write_max cpu".split()
    data = load(Path("results/benchmarks/f-study"))
    if sys.argv[1:]:
        data = [r for r in data if r["phase"] in sys.argv[1:]]
    print(*fields)
    inspect(data, fields)
