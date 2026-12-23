"""从完整 V3 的输出选出相同的 Arrow 输入，保留文件直到所有验证通过。"""

import csv
import hashlib
import json
import os

import combo_audit
import reduce
import run


def capture():
    if not __debug__:
        raise RuntimeError("实验需要开启断言")
    root = run.out / "capture"
    if root.exists():
        raise FileExistsError(root)
    process = reduce.process
    # 原有 trial 先读回所有业务行。延后清理，以便取得通过验证的原始订单。
    reduce.process = lambda d: process(d, clean=False)
    rate, warm, seconds, guard = 1_250_000, 1, 4, 1
    try:
        run.trial(
            "capture", kind="combo", rate=rate, warm=warm, seconds=seconds, guard=guard, phase="capture"
        )
    finally:
        reduce.process = process
    combo_audit.TIMING["capture"] = warm, seconds, guard
    _, audit = combo_audit.inspect(root, "capture", rate, "combo")
    if not audit["send_ok"]:
        raise RuntimeError("采集输入速率异常")
    start = int((root / "origin").read_text()) + warm * 10**9
    end = start + seconds * 10**9
    with (root / "batches.csv").open() as b, (root / "write.csv").open() as w:
        orders = [
            (int(rec["rows"]), int(span["start"]), int(span["end"]))
            for rec, span in zip(csv.DictReader(b), csv.DictReader(w), strict=True)
            if rec["file"] == "orders.parquet"
        ]
    first = next(i for i, (_, t, _) in enumerate(orders) if t >= start)
    # 避开测量开始时跨过边界的一组，前 128 组仅用于预热。
    first += 1
    chosen = orders[first : first + 128 + 2048]
    assert len(chosen) == 2176 and all(n == 1024 and start <= a < b <= end for n, a, b in chosen)
    (original,) = (root / "parquet").glob("*/orders.parquet")
    frozen = root / "orders.parquet"
    os.link(original, frozen)
    with frozen.open("rb") as f:
        sha = hashlib.file_digest(f, "sha256").hexdigest()
    (root / "from.txt").write_text(f"{first}\n")
    manifest = dict(
        sha256=sha,
        start_group_zero_based=first,
        warm_groups=128,
        groups=2048,
        batch_rows=1024,
        size_bytes=frozen.stat().st_size,
        first_ns=chosen[0][1],
        last_ns=chosen[-1][2],
        audit=audit,
    )
    (root / "selection.json").write_text(json.dumps(manifest, indent=2))
    reduce.compact(root)
    print("captured", sha, first, len(chosen))


if __name__ == "__main__":
    capture()
