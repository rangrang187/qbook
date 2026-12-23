"""清理前复核每轮原始时间戳、计数和分解。另存配对变化及同一批慢行情的时间去向。"""

import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path

import numpy as np

from latency_analysis import NS, check, stats
from transport_analysis import tail_indices, write


def read(path):
    with path.open() as stream:
        return list(csv.DictReader(stream))


def times(d, key, n, cols=1):
    arr = np.memmap(d / f"{key}.bin", dtype="<i8", mode="r")
    check(arr.size == cols * n, f"探针长度不符 {d} {key}")
    return arr if cols == 1 else arr.reshape(n, cols)


def scheduled(origin, rate, warm, seconds, burst):
    # 按整批重复创建计划时刻，独立于编排器使用的逐序号取余公式。
    width = burst or 1
    check(rate % width == 0, "需整批到达")
    ticks = np.arange(warm * rate, (warm + seconds) * rate, width, dtype=np.int64)
    return origin + np.repeat(ticks * NS // rate, width)


def trace(trial, d):
    r, w, s, g, b = [
        int(trial[key]) for key in ("rate", "warm", "seconds", "guard", "burst")
    ]
    n = r * (w + s + g)
    a = w * r
    stop = a + r * s
    t = json.loads((d / "trial.json").read_text())
    check(
        t["status"] == "CHECKED"
        and t["exits"] == [0, 0]
        and n + 100000 == int(trial["verified"]) == int((d / "verified").read_text()),
        "未完成读回",
    )
    check(
        trial["group"] == ("full" if t["mode"] == "C" else "iso")
        and [t[key] for key in ("rate", "warm", "seconds", "guard")] == [r, w, s, g],
        "身份不符",
    )
    send = times(d, "send", n, 2)[a:stop, 0]
    rx = times(d, "t2", n)[a:stop]
    origin = int((d / "origin").read_text())
    due = scheduled(origin, r, w, s, b)
    full = trial["group"] == "full"
    end = times(d, "t10", n)[a:stop] if full else rx
    if full:
        paths = list(d.glob("parquet/*/*.parquet"))
        check(len(paths) == 5 and all(p.stat().st_size for p in paths), "缺失文件")
    delta = end - due
    check((send >= due).all() and (rx >= send).all() and (end >= rx).all(), "时间倒退")
    st = stats(delta)
    prefix = "plan_book" if full else "plan_recv"
    for k in ("99", "999"):
        check(st["p" + k] == float(trial[prefix + k + "_us"]), "计划延迟与导出结果不符")
    if full and b:
        pos = delta.reshape(-1, b)
        for label, col in (("first", 0), ("last", -1)):
            check(
                stats(pos[:, col])["p95"] == float(trial[label + "95_us"]),
                "突发位置延迟不符",
            )
    # 从完整链路选同一组最慢消息，再回看三个分段。不要把各自的 P99 相加。
    slow = tail_indices(delta)
    out = dict(
        trial=trial["trial"],
        boundary="book" if full else "recv",
        slow_n=len(slow),
        over100us=int((delta > 100000).sum()),
        over1ms=int((delta > 1000000).sum()),
        max_seq=int(delta.argmax()) + 100001 + a,
    )
    for k, values in (
        ("total", delta),
        ("late_send", send - due),
        ("transport", rx - send),
        ("market", end - rx),
    ):
        if full or k != "market":
            out[k + "_mean_us"] = float(values.mean() / 1000)
            out[k + "_slow_mean_us"] = float(values[slow].mean() / 1000)
        else:
            out[k + "_mean_us"] = out[k + "_slow_mean_us"] = ""
    for k in ("min", "p50", "p90", "p95", "p99", "p999", "p9999", "max"):
        out["total_" + k + "_us"] = st[k]
    return out


def paired(rows):
    groups = defaultdict(dict)
    for row in rows:
        key = tuple(row[k] for k in ("phase", "group", "rate", "burst", "rep"))
        check(row["variant"] not in groups[key], "重复轮次")
        groups[key][row["variant"]] = row
    comparisons = []
    for (phase, group, rate, burst, rep), batch in sorted(groups.items()):
        if phase not in ("screen", "final", "edge", "confirm"):
            continue
        check("base" in batch or "original" in batch, "没有对照组")
        base = batch.get("base", batch.get("original"))
        for v, current in batch.items():
            if current == base:
                continue
            ok = base["status"] == current["status"] == "OK"
            out = dict(
                phase=phase,
                group=group,
                rate=rate,
                burst=burst,
                rep=rep,
                ref=base["trial"],
                candidate=current["trial"],
                comparable=int(ok),
            )
            for key in (
                "mean_us",
                "p99_us",
                "p999_us",
                "plan_recv99_us",
                "plan_book99_us",
                "plan_book999_us",
                "first95_us",
                "last95_us",
                "total_cpu",
            ):
                valid = (
                    ok and base.get(key) and current.get(key) and float(base[key]) > 0
                )
                out[key + "_delta_pct"] = (
                    100 * (float(current[key]) / float(base[key]) - 1) if valid else ""
                )
            comparisons.append(out)
    return comparisons


def schedule(trial, d):
    # 取自同一线程的连续采样。这里按计划时刻选行情，不声称它恰在此时运行。
    r, w, s, g, b = [
        int(trial[key]) for key in ("rate", "warm", "seconds", "guard", "burst")
    ]
    origin = int((d / "origin").read_text())
    n = r * (w + s + g)
    due = scheduled(origin, r, w, s, b)
    ids = slice(w * r, (w + s) * r)
    send = times(d, "send", n, 2)[ids, 0]
    recv = times(d, "t2", n)[ids]
    end = times(d, "t10", n)[ids] if trial["group"] == "full" else recv
    start = origin + w * NS
    stop = start + s * NS
    prev = {}
    for row in read(d / "scheduling.csv"):
        role = row["role"]
        left = prev.get(role)
        prev[role] = row
        if not left or not (left["rq_ns"] and row["rq_ns"]):
            continue
        x, y = int(left["time_ns"]), int(row["time_ns"])
        if x < start or y > stop or left["tid"] != row["tid"]:
            continue
        lo, hi = np.searchsorted(due, [x, y])
        if hi == lo:
            continue
        wait_ms = (int(row["rq_ns"]) - int(left["rq_ns"])) / 1e6
        select = slice(lo, hi)
        delay = end[select] - due[select]
        ix = lo + int(delay.argmax())
        yield dict(
            trial=trial["trial"],
            role=role,
            tid=row["tid"],
            start_ms=(x - start) / 1e6,
            end_ms=(y - start) / 1e6,
            rq_ms=wait_ms if int(row["rq_ns"]) else "",
            n=int(hi - lo),
            max_seq=int(ix + w * r + 100001),
            max_us=float(delay.max() / 1000),
            late_at_max_us=float((send[ix] - due[ix]) / 1000),
            transport_at_max_us=float((recv[ix] - send[ix]) / 1000),
            market_at_max_us=(
                float((end[ix] - recv[ix]) / 1000) if trial["group"] == "full" else ""
            ),
            over1ms=int((delay > 1000000).sum()),
        )


def main(work, output):
    root = work / "runs" / output.name
    rows = read(output / "trials.csv")
    check(rows and len(rows) == len(list(root.glob("*/*/trial.json"))), "有未归档轮次")
    manifest = json.loads((root / "identity.json").read_text())
    traces = []
    for row in rows:
        lib = (
            "original"
            if row["variant"] == "original"
            else "probe" if row["phase"] == "diagnose" else "main"
        )
        check(row["lib_sha256"] == manifest[lib], "库身份错误")
        traces.append(trace(row, root / row["trial"]))
    write(output / "decomposition.csv", traces)
    write(output / "paired.csv", paired(rows))
    write(
        output / "scheduler.csv",
        [s for row in rows for s in schedule(row, root / row["trial"])],
    )
    print(
        "总轮数",
        len(rows),
        "实测",
        sum(int(r["n"]) for r in rows),
        "全部核验",
        sum(int(r["verified"]) for r in rows),
        "不达标",
        [r["trial"] for r in rows if r["status"] != "OK"],
    )


def preserve(work, output, names):
    """只归档未达标轮与指定尖峰，原始文件从临时目录移动前验证来源。"""
    from latency_compress import compress
    import shutil
    import gzip
    import hashlib

    root = work / "runs" / output.name
    rows = read(output / "trials.csv")
    valid = {r["trial"] for r in rows}
    check(set(names) <= valid, "找不到指定异常轮")
    for row in rows:
        name = row["trial"]
        if row["status"] == "OK" and name not in names:
            continue
        source = root / name
        target = output / "evidence" / name
        check(
            source.resolve().is_relative_to(root.resolve())
            and not target.exists()
            and target.resolve().is_relative_to(output),
            "异常轮归档目标无效",
        )
        check(
            (source / "verified").is_file()
            and not any(x.is_symlink() for x in source.rglob("*")),
            "必须是已校验的独立实验目录",
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), target)
        compress(target)
        for item in [target / "example.csv", target / "final.txt"]:
            if item.exists():
                dst = item.with_suffix(item.suffix + ".gz")
                with item.open("rb") as src, gzip.open(
                    dst, "xb", compresslevel=1
                ) as out:
                    shutil.copyfileobj(src, out)
                with gzip.open(dst, "rb") as src, item.open("rb") as ref:
                    check(
                        hashlib.file_digest(src, "sha256").digest()
                        == hashlib.file_digest(ref, "sha256").digest(),
                        "压缩证据有误",
                    )
                item.unlink()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--archive", nargs="*", help="完成复核及重绘后，移出未达标轮和列出的异常轮"
    )
    a = parser.parse_args()
    main(a.work.resolve(), a.output.resolve())
    if a.archive is not None:
        preserve(a.work.resolve(), a.output.resolve(), a.archive)
