"""低负载拆分组按文件核对批次节奏。相邻满批完成间隔并非每条记录的等待时间。"""

import csv
from itertools import pairwise
import json
import os
from pathlib import Path
from statistics import median

# MarketGenerator::Plan 每组 100 笔中新增 35、修改 20，合计 55 笔 orders。
SHARE = {"orders": 55, "cancels": 35, "trades": 10}
MODES = ("base", "buffer", "handoff", "async", "defer")
RATE = 100000
ROWS = 1024


def read(path):
    with path.open() as f:
        return list(csv.DictReader(f))


def measure(name, ns):
    # p99 采用与 latency_analysis 相同的最近秩。尾部不足 1 个样本时留空。
    count = len(ns)
    return {
        name + "_n": count,
        name + "_median_ms": median(ns) / 1e6 if count else None,
        name
        + "_p99_ms": (
            sorted(ns)[(count * 99 + 99) // 100 - 1] / 1e6 if count >= 100 else None
        ),
    }


def profile(d):
    m = json.loads((d / "summary.json").read_text())
    if (
        m["status"] != "CHECKED"
        or m["rate"] != RATE
        or m["phase"] != "split"
        or m["burst"]
        or m["receive"] != "low_latency"
        or not m["rate_ok"]
    ):
        raise ValueError(f"轮次或速率不符 {d}")
    if any(d.glob("*.bin")) or any(
        (d / f).exists() for f in ("final.txt", "parquet", "check.png", "waits.csv")
    ):
        raise ValueError(f"原始大文件尚未归档清理 {d}")
    expected = RATE * (m["warm"] + m["seconds"] + m["guard"])
    if int((d / "verified").read_text()) != expected + 100000:
        raise ValueError(f"逐行读回数量不符 {d}")
    lo = int((d / "origin").read_text()) + m["warm"] * 10**9
    hi = lo + m["seconds"] * 10**9
    details = {k: [] for k in SHARE}
    total = dict.fromkeys(SHARE, 0)
    prev = 0
    for batch, span in zip(read(d / "batches.csv"), read(d / "write.csv"), strict=True):
        a, b = int(span["start"]), int(span["end"])
        done, n = int(batch["time"]), int(batch["rows"])
        if not (prev <= a <= b <= done and 0 < n <= ROWS):
            raise ValueError(f"回调时间、写入区间或行数异常 {d}")
        prev = done
        kind = batch["file"].removesuffix(".parquet")
        if kind == "books":
            continue
        if total[kind] % ROWS:
            raise ValueError(f"非尾批未满 {d}")
        total[kind] += n
        # 以回调落在正式窗内选满批，保留完整 WriteTable 耗时。
        if n == ROWS and lo <= done < hi:
            details[kind].append((done, b - a))
    for kind, share in SHARE.items():
        if total[kind] != expected * share // 100 + (100000 if kind == "orders" else 0):
            raise ValueError(f"记录比例不符 {kind} {d}")
        items = details[kind]
        gaps = [right[0] - left[0] for left, right in pairwise(items)]
        yield dict(
            trial=d.name,
            mode=m["kind"],
            file=kind + ".parquet",
            rate=RATE,
            share_pct=share,
            rows=ROWS,
            theoretical_ms=ROWS * 1000 / (RATE * share / 100),
            **measure("gap", gaps),
            **measure("write", [dt for _, dt in items]),
        )


if __name__ == "__main__":
    root = Path(os.environ["QW_RESULTS"])
    records = [
        item
        for i in range(3)
        for mode in MODES
        for item in profile(root / f"split-{RATE}-{mode}-{i}")
    ]
    with (root / "per_file.csv").open("x", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=records[0].keys())
        writer.writeheader()
        writer.writerows(records)
