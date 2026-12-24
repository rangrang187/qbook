"""CDE 主实验的节奏复核。使用 python3 cde_pace_report.py RESULTS。

rounds、arms 各自按 tail、ge100、over1ms 输出。arms 的比例先汇总事件数，
再除以相应分母。延迟中位数则按轮次计算，不把所有行情混成一次运行。
recv_double 和 record_overlap 是分别按接收所在毫秒、精确经过区间计数。
both_exact、neither_exact 仅在可唯一确定且无窗外样本时给值，空值表示未知。
ms_* 四格表只限正式墙钟内接收的事件，按接收所在毫秒是否达到双倍接收
及该毫秒是否发生 Record 队满重试分类，不保证单条行情与重试实际相交。
pairs 的差值为右臂减左臂，wins 只在耗时和超阈值比例上统计较低者。
不因速率未达标、发现抖动或极端延迟而静默丢弃轮次。
"""
import csv
import gzip
import json
from pathlib import Path
from statistics import median
import sys

import numpy as np

CATEGORIES = ("tail", "ge100", "over1ms")
GROUPS = ("CD", "CE", "DE")
LAT = ("market_p999_us", "market_p99_us", "market_mean_us",
       "writer_p999_us", "batch_p999_us", "over1ms_pct", "ge100_pct")
EXTRA = ("recv_double_ms", "send_double_ms", "record_block_ms", "writer_total_cpu")
CELLS = ("ms_both", "ms_double_only", "ms_record_only", "ms_neither")


def _check(ok, msg):
    if not ok:
        raise ValueError(msg)


def _one(path):
    with path.open(encoding="utf-8-sig") as f:
        row, = csv.DictReader(f)
    return row


def _pct(n, total):
    return None if not total or n is None else n * 100.0 / total


def _rates(counts):
    inside = counts["events"] - counts["outside_n"]
    _check(sum(counts[k + "_n"] for k in CELLS) == inside, "接收毫秒四格计数不守恒")
    rates = {"event_pct": _pct(counts["events"], counts["n"])}
    for k, value in counts.items():
        if k.endswith("_n"):
            rates[k[:-2] + "_pct"] = _pct(value, inside if k.startswith("ms_") else counts["events"])
    return dict(**counts, **rates)


def _qualified(d, row, pace, data, category, dense):
    # 同一毫秒归类只需窗口计数。精确交集不可由边际比例相乘得出。
    values = data[category]
    recorded = data["record_ns"] > 0
    flags = (dense & recorded, dense & ~recorded, ~dense & recorded, ~dense & ~recorded)
    counts = dict(n=int(pace["n"]), events=int(pace[category + "_n"]))
    for suffix in ("outside", "recv_double", "send_double", "record_overlap",
                   "record_prev5ms", "record_next5ms", "prev_recv_double", "feed_overlap"):
        counts[suffix + "_n"] = int(pace[f"{category}_{suffix}_n"])
    for key, mask in zip(CELLS, flags, strict=True):
        counts[key + "_n"] = int(values[mask].sum())
    n, r, b = counts["events"], counts["record_overlap_n"], counts["recv_double_n"]
    _check(0 <= r <= n and b == counts["ms_both_n"] + counts["ms_double_only_n"], d.name)
    _check(np.all((values >= 0) & (values <= data["recv"])), d.name + " 事件数")
    # 用各毫秒中最后一条行情的最晚可能完成时刻排除不可能的相交。
    # 若尚未完成 pre_book 条，之后至少要完成这些条才能覆盖当前毫秒末尾。
    both = neither = None
    if not counts["outside_n"]:
        lower, upper = max(0, b + r - n), min(b, r)
        if lower < upper:
            start = int(_one(d/"publisher.csv")["origin"]) + row["warm"] * 10**9
            with (d/"record_blocks.csv").open() as f:
                spans = [(int(x["begin"])-start, int(x["end"])-start) for x in csv.DictReader(f)]
            begins, ends = np.array(spans, dtype="i8").reshape(-1, 2).T
            _check(np.all(ends[:-1] <= begins[1:]) and np.all(begins < ends), "Record 重试区间")
            ix = np.flatnonzero(values)
            done = data["book"].cumsum()
            j = done.searchsorted(done[ix] + data["pre_book"][ix])
            last = (j + 1) * 10**6
            last[j == len(done)] = np.iinfo(np.int64).max
            possible = begins.searchsorted(last) > ends.searchsorted(ix*10**6, "right")
            upper = min(upper, int(values[ix[possible & dense[ix]]].sum()))
            lower = max(lower, r - int(values[ix[possible & ~dense[ix]]].sum()))
            _check(lower <= upper, d.name + " 精确交集边界不符")
        if lower == upper:
            both, neither = lower, n - b - r + lower
    counts.update(both_exact_n=both, neither_exact_n=neither)
    return counts


def analyze(d):
    """逐轮核验，可单独用于 pilot 或其他 CDE 轮次。"""
    d = Path(d)
    row = json.loads((d/"row.json").read_text())
    arm = {"1":"C", "2":"D", "4":"E"}[str(row["QN_K"])]
    pace = _one(d/"pace.csv")
    _check(row["name"] == d.name == pace["name"], d.name)
    _check(row["n"] == int(pace["n"]) and row["over_1ms"] == int(pace["over1ms_n"])
           and row["market_p999_us"] == float(pace["market_p999_us"]), "正式样本不一致")
    with gzip.open(d/"pace_ms.csv.gz", "rt") as f:
        cols = f.readline().strip().split(",")
        data = dict(zip(cols, np.loadtxt(f, delimiter=",", dtype="i8").T, strict=True))
    _check(np.array_equal(data["ms"], np.arange(row["seconds"]*1000)), "毫秒窗口不连续")
    _check(np.all(data["pre_book"] >= 0) and
           np.array_equal(np.diff(data["pre_book"]), (data["recv"]-data["book"])[1:]),
           "接收与完成计数不守恒")
    _check(abs(data["record_ns"].sum()/1e6-row["record_block_ms"]) < 1e-5, "Record 重试时间")
    dense = data["recv"] * 1000 >= row["rate"] * 2
    _check(dense.sum() == int(pace["recv_double_ms"]), "双倍接收毫秒数")
    for field in ("send", "sent", "recv", "book"):
        _check((data[field]==0).sum() == int(pace[field+"_zero_ms"]), "空窗计数")
    strict = row["all_ok"] and not any(row[k] for k in
                ("windows_off", "off_sent", "off_received", "off_book", "off_added"))
    base = dict(name=d.name, arm=arm, index=row["index"], all_ok=row["all_ok"], strict=strict,
                recv_double_ms=int(pace["recv_double_ms"]), send_double_ms=int(pace["send_double_ms"]),
                recv_zero_ms=int(pace["recv_zero_ms"]), over1ms_pct=_pct(row["over_1ms"], row["n"]),
                ge100_pct=_pct(int(pace["ge100_n"]),row["n"]))
    base.update({k:row[k] for k in LAT + EXTRA if k in row and k not in base})
    counts = {cat:_qualified(d,row,pace,data,cat,dense) for cat in CATEGORIES}
    return base, counts


def _pairs(trials):
    pairs, wins = [], []
    by_index = {(x["index"],x["arm"]):x for x,_ in trials}
    _check(len(by_index) == len(trials), "重复轮次")
    for left, right in GROUPS:
        comparisons = []
        for i in sorted({k for k,_ in by_index}):
            a, b = by_index.get((i,left)), by_index.get((i,right))
            if not (a and b):
                continue
            delta = {k:b[k]-a[k] for k in LAT + EXTRA}
            comparisons.append(dict(index=i, left=left, right=right,
                                    both_ok=a["all_ok"] and b["all_ok"],
                                    both_strict=a["strict"] and b["strict"], **delta))
        pairs.extend(comparisons)
        for scope in ("all", "both_ok", "both_strict"):
            matched = [x for x in comparisons if scope=="all" or x[scope]]
            for key in LAT:
                values = [x[key] for x in matched]
                wins.append(dict(scope=scope, left=left, right=right, metric=key, pairs=len(values),
                                 left_lower=sum(x>0 for x in values), right_lower=sum(x<0 for x in values),
                                 ties=values.count(0), median_delta=median(values) if values else None))
    return pairs, wins


def build(root):
    root = Path(root)
    trials = [analyze(p.parent) for p in sorted((root/"trials").glob("main-*/pace.csv"))]
    _check(trials, "未找到 main 实验")
    rounds = [dict(**base, category=cat, **_rates(cs[cat])) for base,cs in trials for cat in CATEGORIES]
    arms = []
    for arm in "CDE":
        group = [(x,c) for x,c in trials if x["arm"]==arm]
        if not group:
            continue
        base = dict(arm=arm, rounds=len(group), eligible=sum(x["all_ok"] for x,_ in group),
                    strict=sum(x["strict"] for x,_ in group))
        for k in LAT + EXTRA:
            base[k+"_median"] = median(x[k] for x,_ in group)
        for cat in CATEGORIES:
            counts = {}
            for key in group[0][1][cat]:
                values = [c[cat][key] for _,c in group]
                counts[key] = sum(values) if None not in values else None
            arms.append(dict(**base, category=cat, **_rates(counts)))
    pairs, wins = _pairs(trials)
    out = root/"pace_report"
    out.mkdir(exist_ok=True)
    reports = dict(rounds=rounds, arms=arms, pairs=pairs, wins=wins)
    for name, rows in reports.items():
        with (out/(name+".csv")).open("w",encoding="utf-8-sig",newline="") as f:
            if rows:
                w = csv.DictWriter(f,fieldnames=rows[0])
                w.writeheader()
                w.writerows(rows)
    return reports


if __name__ == "__main__":
    build(sys.argv[1])
