"""以每轮为统计单位汇总，不将额外 perf 诊断轮混入性能测量。"""
import argparse
from collections import defaultdict
import csv
import hashlib
import json
from pathlib import Path
from statistics import median

import numpy as np
from transport_analysis import check, write
from latency_analysis import due, stats

METRICS = [
    "min_us", "p1_us", "p5_us", "mean_us", "p50_us", "p99_us", "p999_us", "max_us",
    "late999_us", "call999_us", "scheduled999_us", "market99_us", "market999_us",
    "send_book_p50_us", "send_book99_us", "send_book999_us", "over100_pct", "episodes",
    "longest", "sent_s", "received_s", "plan_book99_us", "plan_book999_us"
] + [role+"_"+key for role in ("feed", "sub_io", "pub_io", "pub")
     for key in ("cpu", "voluntary_s", "involuntary_s", "rq_ms_s", "migrations_s")]


def read(path):
    with path.open() as f:
        return list(csv.DictReader(f))


def aggregate(trials):
    batches = defaultdict(list)
    for row in trials:
        if row["phase"] not in ("screen", "confirm") or row["status"] != "OK":
            continue
        key = tuple(row[x] for x in ("phase", "group", "variant", "rate", "n"))
        batches[key].append(row)
    for (phase, group, variant, rate, n), batch in sorted(batches.items()):
        check(len({x["rep"] for x in batch}) == len(batch), "重复轮次")
        yield dict(
            phase=phase, group=group, variant=variant, rate=rate, per_run_n=n, repeats=len(batch),
            total_over100=sum(int(x["over100_count"]) for x in batch),
            best_run_p999_us=min(float(x["p999_us"]) for x in batch),
            worst_run_p999_us=max(float(x["p999_us"]) for x in batch),
            **{k: median(float(x[k]) for x in batch) if all(x.get(k) for x in batch) else ""
               for k in METRICS})


def check_trial(d, row):
    """交叉核对实际收发数、计时窗和图表数据，防止错用不完整轮次。"""
    result = json.loads((d/"result.json").read_text())
    meta = json.loads((d/"trial.json").read_text())
    n = int(row["n"])
    r = int(row["rate"])
    expected = r * (meta["warm"] + meta["seconds"] + meta["guard"])
    check(meta["exits"] == [0, 0] and meta["status"] == "CHECKED" and
          n == r*meta["seconds"] and
          int((d/"verified").read_text()) == int(row["verified"]) == expected + 100000,
          f"校验数量错误 {d}")
    check(all(str(v if v is not None else "") == row[k] for k,v in result["row"].items()),
          f"逐轮结果与导出不符 {d}")
    check(len(result["windows"]) == meta["seconds"]*10 and
          sum(w["over100"] for w in result["windows"]) == int(row["over100_count"]),
          f"时间片计数不符 {d}")
    check((d/"send.bin").stat().st_size == expected * 16 and
          (d/"t2.bin").stat().st_size == expected * 8, "时间戳不完整")
    if row["group"] == "full":
        check(len(list(d.glob("parquet/*/*.parquet"))) == 5, "Parquet 文件不全")
    if row["status"] == "OK":
        check(row["affinity_ok"] == "1", "绑核状态")
        for end in ("sent_s","received_s"):
            check(abs(float(row[end])-r) <= r*.01, "偏离目标速率")
    return result


def performance_tables(root, work, trials):
    counters, leaves, schedules, plans = [], [], [], []
    for x in trials:
        name = x["trial"]
        d = work/name
        check_trial(d, x)
        origin = int((d/"origin").read_text())
        if x["group"] == "full":
            r = int(x["rate"])
            start = json.loads((d/"trial.json").read_text())["warm"] * r
            end = start + int(x["n"])
            book = np.memmap(d/"t10.bin", dtype="<i8", mode="r")[start:end]
            planned = origin + due(np.arange(start, end), r, 0)
            summary = stats(book - planned)
            plans.append(dict(trial=name, **{"plan_book"+k[1:]+"_us": summary[k]
                                             for k in ("p50","p99","p999","p9999")}))
        # 保留原始采样对齐信息。两次读取来自不同 /proc 文件，时间并非精确同步。
        for sample in read(d/"scheduling.csv"):
            schedules.append(dict(trial=name, relative_ns=int(sample["time_ns"])-origin, **sample))
        if x["phase"] != "profile":
            continue
        by_role = defaultdict(list)
        for record in read(d/"hotspots.csv"):
            by_role[record["role"]].append(record)
        for role, symbols in by_role.items():
            first = symbols[0]
            check(sum(int(s["samples"]) for s in symbols) == int(first["total"]), "样本计数不符")
            counters.append(dict(trial=name, variant=x["variant"], **{
                k:v for k,v in first.items() if k not in ("function","library","samples","pct")}))
            for s in symbols:
                leaves.append(dict(trial=name, variant=x["variant"], **{
                    k:s[k] for k in ("role","function","library","samples","total","pct")}))
    write(root/"scheduler.csv", schedules)
    write(root/"planned-book.csv", plans)
    if counters:
        write(root/"perf.csv", counters)
        write(root/"functions.csv", leaves)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--build", type=Path, help="从临时测量目录复核完整性并导出线程采样")
    a = parser.parse_args()
    root = a.output.resolve()
    trials = read(root/"trials.csv")
    check(len({x["trial"] for x in trials}) == len(trials), "轮次重复")
    if a.build:
        work = a.build.resolve()/"variant-data"/root.name
        identity = json.loads((work/"identity.json").read_text())
        binary = a.build/"benchmarks/latency/qbook_transport"
        check(hashlib.sha256(binary.read_bytes()).hexdigest() == identity["binary"], "二进制变化")
        expected = {f"{v}/screen-{g}-{identity['config']['rate']}-{i}" for v in identity["config"]["variants"]
                    for g in ("iso", "full") if g == "iso" or v not in ("native","shm")
                    for i in range(1, identity["config"]["screen"]["repeat"]+1)}
        check(expected == {x["trial"] for x in trials if x["phase"] == "screen"}, "筛查矩阵不完整")
        performance_tables(root, work, trials)
    if (root/"planned-book.csv").is_file():
        plans = {x["trial"]: x for x in read(root/"planned-book.csv")}
        for row in trials:
            if row["group"] == "full":
                row.update(plans[row["trial"]])
    write(root/"summary.csv", list(aggregate(trials)))
    print(f"{len(trials)} runs, {sum(int(x['verified']) for x in trials)} verified, "
          f"{sum(int(x['n']) for x in trials if x['phase'] != 'profile')} measured")
    print("excluded", [x["trial"] for x in trials if x["status"] != "OK"])


if __name__ == "__main__":
    main()
