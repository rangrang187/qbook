"""V11/V12 同机 TCP 诊断、汇总与证据管理。正式时延单位 μs。"""

from collections import defaultdict
import json
from pathlib import Path
import shutil
import statistics as st

import numpy as np
from latency_analysis import check, stats
from latency_compress import compress
from path_evidence import pack_trace
import path_analysis as pa


def counters(d, row):
    h, t = [json.loads((d / f"{k}.json").read_text()) for k in ("handoff", "tcp")]
    every = row["every"]
    check(h["every"] == every and h["calls"] >= row["verified"] and h["fd"] == 0, "V11 接收身份")
    check(
        h["max_skipped"] <= max(0, every - 1) and bool(h["skipped"]) == (every > 1),
        "V11 控制路径无界或未生效",
    )
    check(bool(h["empty"]) == bool(every) and bool(h["hits"]) == bool(every), "V11 游标策略不符")
    check(t["try_budget"] == row["attempt"] and t["drain_budget"] == row["drain"], "V12 预算")
    check(
        t["arms"] == t["disarms"] == 1 and t["skipped"] == 0 and t["reads"] > 0,
        "接收连接不唯一或未生效",
    )
    check(
        t["epoll"] == row["sub_io_zero_polls"] and t["epoll_empty"] == row["sub_io_empty_polls"],
        "I/O 线程计数不符",
    )
    check(
        t["tries"] == t["hits"] + t["empty"] + t["errors"]
        and bool(t["tries"]) == bool(row["attempt"] + row["drain"]),
        "试读身份错误",
    )
    check(t["hits"] <= t["reads"] <= t["read_calls"] and t["hit_bytes"] <= t["bytes"], "试读计数")
    if row["phase"] == "pool":
        limit = 2 if row["variant"] == "Pool2" else 0
        check(
            (every, t["try_budget"], t["drain_budget"]) == (128, 1, 0) and t["hits"] > 0,
            "备用块试读条件",
        )
        check(int(row["v9_limit"]) == limit and int(row["v9_diag"]) == 0, "诊断开关")
        check(
            0 <= int(row["v9_used"]) <= limit
            and bool(int(row["v9_used"])) == bool(limit)
            and bool(int(row["v9_hits"])) == bool(limit),
            "备用块未实际生效",
        )
    if row["library"] == "interest":
        on = row["variant"] == "IOn"
        check(
            t["interest"] == int(on)
            and t["interest_polls"] > 0
            and t["interest_updates"] > 0
            and bool(t["interest_masked"]) != on,
            "EPOLLIN 状态",
        )
    for k, data in (("h", h), ("t", t)):
        row.update({k + "_" + key: v for key, v in data.items()})
    row.update(
        checks_per_frame=h["checks"] / row["verified"],
        activate_per_frame=h["activate"] / row["verified"],
        read_calls_per_frame=t["read_calls"] / row["verified"],
        empty_per_frame=t["empty"] / row["verified"],
        hit_bytes_pct=100 * t["hit_bytes"] / t["bytes"],
        epoll_per_frame=t["epoll"] / row["verified"],
    )


def validate(d, obj):
    row = obj["row"]
    check(
        row["verified"] == int(row["v9_borrowed"]) + int(row["v9_spill"])
        and row["v7_mode"] == "D"
        and row["v7_every"] == "128"
        and row["feed_mode"] == "spin",
        "D128 配置",
    )
    check(sum(w["over1ms_n"] for w in obj["windows"]) == row["over1ms_n"], "慢记录数")
    if any(
        abs(row[name + "_s"] / row["rate"] - 1) > 0.01000001
        for name in ("sent", "received", "book", "added")
    ):
        row["status"] = "OFF_TARGET"
    rate = row["rate"]
    ids = slice(rate * row["warm"], rate * (row["warm"] + row["seconds"]))
    recv = np.memmap(d / "t2.bin", dtype="<i8", mode="r")[ids]
    sent = np.memmap(d / "send.bin", dtype="<i8", mode="r").reshape(-1, 2)[ids, 0]
    book = np.memmap(d / "t10.bin", dtype="<i8", mode="r")[ids]
    row["comm_over1ms_n"] = int(np.count_nonzero(recv - sent > 1000000))
    row["book_below5_pct"] = float(100 * np.mean(book - sent < 5000))
    row["longest_ms_run"] = 0
    cuts = np.flatnonzero(np.diff(np.r_[False, book - sent > 1000000, False])).reshape(-1, 2)
    if len(cuts):
        row["longest_ms_run"] = int(np.max(cuts[:, 1] - cuts[:, 0]))
    for w, x in zip(obj["windows"], (recv - sent).reshape(-1, rate // 10), strict=True):
        w.update(mean_us=float(x.mean() / 1000), below5_pct=float(100 * np.mean(x < 5000)))
    obj["cdf"] = []
    for label, data in (("comm", recv - sent), ("book", book - sent)):
        levels = np.unique(
            np.r_[
                np.arange(0, 20000, 50), np.geomspace(20000, 10**8, 200).astype(int), data.max() + 1
            ]
        )
        v = np.searchsorted(np.sort(data), levels)
        check(v[-1] == row["n"], "CDF 不完整")
        obj["cdf"].extend(
            dict(trial=row["trial"], boundary=label, threshold_ns=int(k), below_n=int(n))
            for k, n in zip(levels, v)
        )


def archive(tmp, d, out, row):
    if (d / "archived").exists():
        return
    check(
        d.resolve() == d
        and d.is_relative_to(tmp / "runs/receive")
        and not tmp.is_relative_to(pa.ROOT)
        and not any(p.is_symlink() for p in d.rglob("*"))
        and not out.is_relative_to(tmp),
        "仅能清理这次实验",
    )
    check(
        (d / "verified").is_file() and (d / "checked.json").exists() and row["checked"] == 1,
        "未校验",
    )
    # 正常轮先在同一目录重绘逐窗曲线并对比 CSV 与内存的结果，保留归档所需全部数据。
    z = json.loads((d / "checked.json").read_text())
    pa.table(d / "windows.csv", z["windows"])
    pa.redraw(d, z["windows"])
    if row["status"] != "OK" or row["send_book_max_us"] >= 1000 or row["late999_us"] >= 1000:
        dest = out / "evidence" / row["trial"]
        check(dest.resolve().is_relative_to(out) and not dest.exists(), "避免覆盖异常证据")
        compress(d)
        for t in d.glob("trace-*.bin"):
            pack_trace(t)
        shutil.copytree(
            d, dest, ignore=shutil.ignore_patterns("perf.data", "checked.json", "result.json")
        )
    for p in d.glob("*.bin"):
        p.unlink()
    for p in d.glob("*.delta.*"):
        p.unlink()
    shutil.rmtree(d / "parquet")
    (d / "leaves/perf.data").unlink(missing_ok=True)
    (d / "archived").touch(exist_ok=False)


FIELDS = pa.FIELDS + (
    "send_book_p9999_us",
    "plan_book9999_us",
    "book_below5_pct",
    "checks_per_frame",
    "activate_per_frame",
    "read_calls_per_frame",
    "empty_per_frame",
    "hit_bytes_pct",
    "epoll_per_frame",
    "comm_over1ms_n",
    "longest_ms_run",
    "h_max_skipped",
    "sub_io_rq_ms_s",
    "feed_rq_ms_s",
    "pub_io_rq_ms_s",
    "pub_rq_ms_s",
)


def aggregate(rows):
    groups = defaultdict(list)
    ids = {}
    for r in rows:
        phase = r["phase"]
        if phase == "parts" and r["variant"] == "D128" and r["rep"] <= 3:
            phase = "locator"
        key = (phase, r["burst"], r["variant"])
        ident = (*key, r["rep"])
        check(ident not in ids, "轮次重复")
        ids[ident] = r
        groups[key].append(r)
    summaries, pairs = [], []
    for (phase, burst, var), batch in groups.items():
        info = dict(phase=phase, burst=burst, variant=var)
        valid = [r for r in batch if r["status"] == "OK"]
        item = dict(
            **info,
            runs=len(batch),
            ok=len(valid),
            n=sum(r["n"] for r in valid),
            ms_count=sum(r["over1ms_n"] for r in valid),
        )
        if valid and "send_book_max_us" in valid[0]:
            item.update(
                worst_send_book_us=max(r["send_book_max_us"] for r in valid),
                worst_comm_us=max(r["max_us"] for r in valid),
                overall_over1ms_ppm=item["ms_count"] * 1e6 / item["n"],
                overall_below5_pct=sum(r["n"] * r["below5_pct"] for r in valid) / item["n"],
                mean_below5_runs=sum(r["mean_us"] < 5 for r in valid),
            )
        for field in FIELDS:
            v = [r[field] for r in valid if r.get(field) not in (None, "")]
            if v:
                item[field] = st.median(v)
        summaries.append(item)
        for r in valid:
            targets = (["IOn"] if var == "IOff" else [] if var == "IOn" else ["D128"]) + (
                var.split("+") if "+" in var else []
            )
            if phase == "pool":
                targets = ["C128+T1"] if var == "Pool2" else []
            for ref in targets:
                base = ids.get((phase, burst, ref, r["rep"]))
                if not base or var == ref or base["status"] != "OK":
                    continue
                changes = dict(
                    **info,
                    rep=r["rep"],
                    reference=ref,
                    trial=r["trial"],
                    control=base["trial"],
                    cpu_diff_pp=r["total_cpu"] - base["total_cpu"],
                )
                for field in FIELDS:
                    if base.get(field) not in ("", None, 0) and r.get(field) not in ("", None):
                        changes[field + "_pct"] = 100 * (r[field] / base[field] - 1)
                pairs.append(changes)
    return summaries, pairs


def export(tmp, out, cfg, final=False):
    objs = [json.loads(p.read_text()) for p in (tmp / "runs/receive").glob("*/*/checked.json")]
    objs.sort(key=lambda z: z["row"]["started_ns"])
    rows = [o["row"] for o in objs]
    for row in rows:
        check((tmp / "runs/receive" / row["trial"] / "archived").exists(), "缺少归档")
        check(
            row["lib_sha256"] == pa.digest(tmp / row["library"] / "libzmq.so.5"), "动态库已发生变化"
        )
    summary, pairs = aggregate(rows)
    pa.table(out / "trials.csv", rows)
    for r, read in zip(rows, pa.audit.read(out / "trials.csv"), strict=True):
        check(
            all(str(v) == read[k] or v is None and not read[k] for k, v in r.items()),
            "CSV 往返不一致",
        )
    pa.table(out / "summary.csv", summary)
    pa.table(out / "paired.csv", pairs)
    for key in (
        "segments",
        "detail",
        "reads",
        "slow-episodes",
        "worst",
        "percentiles",
        "perf-stat",
        "hotspots",
        "positions",
        "rates",
        "windows",
        "scheduling",
        "cdf",
    ):
        if not final and key in ("cdf", "positions", "scheduling"):
            continue
        data = [a for o in objs for a in o.get(key, [])]
        pa.table(out / (key + ".csv"), data)
        if key == "windows" and final:
            pa.redraw(out, data)
    pa.table(out / "decomposition.csv", [o["decomposition"] for o in objs])
    print(
        "checked",
        len(rows),
        "verified",
        sum(r["verified"] for r in rows),
        "timed",
        sum(r["n"] for r in rows),
        "off-target",
        sum(r["status"] != "OK" for r in rows),
        flush=True,
    )
