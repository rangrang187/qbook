"""服务退出后，逐条检查慢行情附近的在途数。只观察已有时间戳。"""

import numpy as np
import csv, json, time, sys
from pathlib import Path


def examine(d):
    t = json.loads((d / "trial.json").read_text())
    r = t["rate"]
    l = t["warm"] * r
    h = l + t["seconds"] * r
    recv, book, a = [
        np.memmap(d / f, mode="r", dtype="<i8")
        for f in ("t2.bin", "t10.bin", "add.bin")
    ]
    add = a & ((1 << 62) - 1)
    assert len(book) == (t["warm"] + t["seconds"] + t["guard"]) * r and len(
        book
    ) == len(add)
    origin = int((d / "origin").read_text())
    records = []
    # 前一笔完成，但下一笔已经到达时 Book 停顿超过 100us。
    for i in range(l, h, 1000000):
        j = min(i + 1000000, h)
        ids = (
            np.flatnonzero(
                book[i:j] - np.maximum(book[i - 1 : j - 1], recv[i:j]) >= 100000
            )
            + i
        )
        for k in ids:
            left = max(book[k - 1], recv[k])
            right = book[k]
            records.append(
                dict(
                    seq=k + 100001,
                    begin_ns=left,
                    end_ns=right,
                    elapsed_us=(right - left) / 1000,
                    ms=(left - origin) / 1e6 - t["warm"] * 1000,
                    book_minus_add_begin=k - add.searchsorted(left, "right"),
                    book_minus_add_end=k - add.searchsorted(right, "right"),
                    feed_minus_book_end=recv.searchsorted(right, "right") - k,
                )
            )
    with (d / "gaps_live.csv").open("w") as f:
        writer = csv.DictWriter(
            f,
            fieldnames="seq begin_ns end_ns elapsed_us ms book_minus_add_begin book_minus_add_end feed_minus_book_end".split(),
        )
        writer.writeheader()
        writer.writerows(records)
    print(
        d.name,
        len(records),
        max((r["book_minus_add_begin"] for r in records), default=0),
        flush=True,
    )


if __name__ == "__main__":
    out = Path("results/benchmarks/f-study")
    while True:
        for p in out.glob("long-*/verify.log"):
            d = p.parent
            if (d / "t2.bin").exists() and not (d / "gaps_live.csv").exists():
                examine(d)
        if Path("build/f-research/monitor-done").exists():
            break
        time.sleep(1)
