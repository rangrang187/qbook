"""复核后台 WriteTable 的独占时间。整批按调用起点归窗，禁止逐段拼接 P99。"""

import csv
import json
import os
import sys
from pathlib import Path

import numpy as np

FIELDS = [
    "seq",
    "order_id",
    "price",
    "qty",
    "new_qty",
    "event_ns",
    "recv_ns",
    "instrument_id",
    "side",
    "type",
    "action",
]
STAGES = [
    ("start", "批次开始", "进入 WriteTable 到首次创建压缩器，含行组准备"),
    ("codec", "压缩器管理", "累计创建 Codec 和调用 ZSTD_freeCCtx 的时间"),
    ("prep", "列准备与编码", "各列首次压缩前的工作，含编码、统计及内存操作"),
    ("first", "字典页压缩", "ZSTD 第一次调用，压缩该列不同取值组成的字典"),
    ("second", "数据页压缩", "ZSTD 第二次调用，压缩引用字典的编号等数据"),
    ("other", "页面组织与收尾", "首次压缩后的其余耗时，含页头、列间交接及批尾"),
    ("write", "写给操作系统", "累计 write() 调用时间，未测断电安全落盘"),
]
ORIGINAL = (
    Path(__file__).resolve().parents[2]
    / "results/benchmarks/writer-combo/20261223T082004Z"
)


def rows(path):
    with path.open() as f:
        return list(csv.DictReader(f))


def save(root, name, data):
    with (root / name).open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(data[0]))
        writer.writeheader()
        writer.writerows(data)


def stats(a):
    p50, p99 = np.quantile(a, [0.50, 0.99], method="inverted_cdf")
    return {"mean_us": a.mean() / 1000, "p50_us": p50 / 1000, "p99_us": p99 / 1000}


def trial(d, kind):
    m = json.loads((d / "summary.json").read_text())
    assert (m["rate"], m["warm"], m["seconds"], m["guard"]) == (1250000, 5, 15, 2)
    assert (
        m["status"] == "CHECKED"
        and m["receive"] == "low_latency"
        and m["kind"] == "combo"
    )
    assert (
        m["verified"] == int((d / "verified").read_text()) == 27600000 and m["send_ok"]
    )
    a = int((d / "origin").read_text()) + 5 * 10**9
    begin, end = np.loadtxt(d / "write.csv", delimiter=",", skiprows=1, dtype="i8").T
    batches = rows(d / "batches.csv")
    file = np.array([b["file"] for b in batches])
    count = np.array([int(b["rows"]) for b in batches])
    callback = np.array([int(b["time"]) for b in batches])
    assert len(begin) == len(file) and np.all(begin < end) and np.all(end <= callback)
    assert np.all(callback[:-1] <= begin[1:])
    pick = (file == "orders.parquet") & (begin >= a) & (begin < a + 15 * 10**9)
    assert np.all(count[pick] == 1024)
    wall = (end - begin)[pick]
    result = dict(
        run=d.name, kind=kind, batches=len(wall), **stats(wall), verified=m["verified"]
    )
    if kind != "probe":
        return result, None
    path = d / "stages_raw.csv"
    if not path.exists():
        path = path.with_suffix(".csv.gz")
    raw = np.loadtxt(path, delimiter=",", skiprows=1, dtype="i8")
    (
        idx,
        j,
        cpu,
        start,
        codec,
        pre,
        post,
        z2start,
        w1end,
        zstart,
        zend,
        z,
        wstart,
        wend,
        w,
        release,
        nbytes,
        source,
        packed,
        z1,
        in1,
        out1,
        nw,
        nz,
        nfree,
    ) = raw.T
    # 不能用列号猜批次，逐批核验每个文件的结构、调用计数及字节总量。
    ncols = np.bincount(idx, minlength=len(begin))
    assert np.array_equal(idx, np.repeat(np.arange(len(begin)), ncols))
    assert np.array_equal(
        j, np.arange(len(j)) - np.repeat(np.cumsum(ncols) - ncols, ncols)
    )
    for item in rows(d / "compression.csv"):
        name = item["file"]
        expected = {"orders": 11, "cancels": 7, "books": 7, "trades": 9, "levels": 7}[
            name.split(".")[0]
        ]
        assert np.all(ncols[file == name] == expected)
        assert nbytes[file[idx] == name].sum() == int(item["compressed"])
    assert np.all((nz == 2) & (nw == 4) & (nfree == 2) & (pre + post == release))
    assert np.all((in1 < source) & (out1 < packed) & (packed < nbytes))
    stop = np.where(j + 1 < ncols[idx], np.roll(start, -1), end[idx])
    assert np.all(
        (begin[idx] <= start)
        & (start + codec + pre <= zstart)
        & (zstart + z1 <= wstart)
    )
    assert np.all((wstart < w1end) & (w1end <= z2start) & (z2start + z - z1 == zend))
    assert np.all((zend <= wend) & (wend <= stop) & (w <= wend - wstart))
    # 不在压缩或 write 内部重复计时。剩余区间按每列首次压缩的入口切开。
    prep = zstart - start - codec - pre
    other = stop - zstart - z - w - post
    assert np.all((prep >= 0) & (other >= 0) & (z > z1) & (z1 > 0) & (w > 0))
    chosen = pick[idx]

    def columns(x):
        return x[chosen].reshape(-1, len(FIELDS))

    def sums(x):
        return columns(x).sum(axis=1)

    first = columns(start)[:, 0] - begin[pick]
    parts = np.stack(
        [
            first,
            sums(codec + release),
            sums(prep),
            sums(z1),
            sums(z - z1),
            sums(other),
            sums(w),
        ],
        axis=1,
    )
    assert np.array_equal(parts.sum(axis=1), wall)
    costs = np.stack(
        [
            columns(x)
            for x in [prep, codec + release, z, other, w, nbytes, source, z1, z - z1]
        ],
        axis=2,
    )
    assert np.array_equal(costs[:, :, :5].sum(axis=(1, 2)) + first, wall)
    return result, (parts, costs, columns(cpu)[:, 0], np.flatnonzero(pick))


def main(root, number=3):
    if not __debug__:
        raise RuntimeError("需要开启断言")
    runs = []
    if ORIGINAL.is_dir():
        for i in range(3):
            runs.append(trial(ORIGINAL / f"confirm-1250000-combo-{i}", "history")[0])
    else:
        runs = rows(Path(__file__).with_name("stage_history.csv"))
    probes = []
    for kind in ("base", "probe"):
        for i in range(1, number + 1):
            r, info = trial(root / f"{kind}-{i}", kind)
            runs.append(r)
            if info is not None:
                probes.append(info)
    parts, costs, cpu, ids = [np.concatenate(x, axis=0) for x in zip(*probes)]
    wall = parts.sum(axis=1)
    slow = np.argsort(-wall, kind="stable")[: (len(wall) + 99) // 100]
    data = []
    for j, (k, label, note) in enumerate(STAGES):
        a = parts[:, j]
        data.append(
            dict(
                key=k,
                label=label,
                **stats(a),
                share_pct=a.sum() * 100 / wall.sum(),
                slow_us=a[slow].mean() / 1000,
                note=note,
            )
        )
    per_col = []
    for field, values in zip(FIELDS, costs.mean(axis=0)):
        prep, codec, z, other, w, size, source, z1, z2 = values
        per_col.append(
            {
                "field": field,
                "prep_us": prep / 1000,
                "codec_us": codec / 1000,
                "compress_us": z / 1000,
                "other_us": other / 1000,
                "write_us": w / 1000,
                "bytes": size,
                "input_bytes": source,
                "first_us": z1 / 1000,
                "second_us": z2 / 1000,
            }
        )
    save(root, "runs.csv", runs)
    save(root, "stages.csv", data)
    save(root, "columns.csv", per_col)
    detail = []
    for i, (p, _, t, _) in enumerate(probes, 1):
        v = p.sum(axis=1)
        detail.append(
            dict(
                run=f"probe-{i}",
                wall_us=v.mean() / 1000,
                cpu_us=t.mean() / 1000,
                **{
                    k + "_us": p[:, j].mean() / 1000 for j, (k, *_) in enumerate(STAGES)
                },
            )
        )
    save(root, "stage_by_run.csv", detail)
    groups = []
    for label, ix in [("all", np.arange(len(wall))), ("slow", slow)]:
        groups.append(
            dict(
                group=label,
                n=len(ix),
                **stats(wall[ix]),
                cpu_us=cpu[ix].mean() / 1000,
                wall_minus_cpu_us=(wall[ix] - cpu[ix]).mean() / 1000,
            )
        )
    save(root, "cpu.csv", groups)
    series = np.concatenate([np.full(len(x[0]), i) for i, x in enumerate(probes, 1)])
    save(
        root,
        "slow_batches.csv",
        [
            dict(
                run=f"probe-{series[i]}",
                batch=ids[i],
                wall_ns=wall[i],
                cpu_ns=cpu[i],
                **{k + "_ns": parts[i, j] for j, (k, *_) in enumerate(STAGES)},
            )
            for i in slow
        ],
    )
    print(groups)


if __name__ == "__main__":
    main(Path(os.environ["QW_RESULTS"]), int(sys.argv[1]) if len(sys.argv) > 1 else 3)
