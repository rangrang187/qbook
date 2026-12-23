"""同一阶段、同一负载和区组配对。负变化率代表数值下降，不将不同窗口混在一起。"""

from collections import defaultdict
import csv
import math
from statistics import median
from latency_analysis import check
from path_analysis import table, audit

MEANS = ("mean_us", "send_book_mean_us")
TAILS = (
    "p99_us",
    "p999_us",
    "send_book99_us",
    "send_book999_us",
    "plan_book99_us",
    "plan_book999_us",
)
EXTREMES = ("p9999_us", "send_book_p9999_us")
METRICS = MEANS + TAILS + EXTREMES


def pick(items):
    """仅短筛选人。先避开中位 Book P99.9 比基线高出 5% 的版本，再看均值。"""
    candidates = {
        r["variant"]: r
        for r in items
        if r["phase"] == "screen" and int(r["burst"]) == 0 and int(r["ok"]) == int(r["runs"]) == 3
    }
    base = candidates["D128"]

    def rank(name):
        r = candidates[name]
        return (
            float(r["send_book999_us"]) > float(base["send_book999_us"]) * 1.05,
            float(r["send_book_mean_us"]),
            float(r["mean_us"]),
            name,
        )

    return [min(names, key=rank) for names in [("B", "C8", "C32", "C128"), ("T1", "T4")]]


def change(a, b):
    return (float(a) / float(b) - 1) * 100


def index(rows):
    out = {}
    for r in rows:
        key = r["phase"], int(r["burst"]), int(r["rep"]), r["variant"]
        check(key not in out, "duplicate trial")
        out[key] = r
    return out


def noise(rows):
    idx = index(rows)
    samples = []
    for key in METRICS:
        values = []
        for phase, reps in (("aa", range(1, 4)), ("confirm", range(2, 5))):
            delta = []
            for rep in reps:
                a = idx.get((phase, 0, rep, "AA" if phase == "aa" else "D128"))
                b = idx.get((phase, 0, rep if phase == "aa" else rep - 1, "D128"))
                if a and b and a["status"] == b["status"] == "OK":
                    delta.append(abs(change(a[key], b[key])))
            values.append(median(delta) if len(delta) == 3 else None)
        samples.append(
            dict(
                metric=key,
                short_pct=values[0],
                long_pct=values[1],
                threshold_pct=max(values) if None not in values else None,
            )
        )
    return samples


def decisions(rows, cfg):
    idx = index(rows)
    measured = {item["metric"]: item["threshold_pct"] for item in noise(rows)}
    tol = cfg["tail_limit_pct"]
    result = []
    for v in sorted({r["variant"] for r in rows if r["phase"] == "confirm"} - {"D128"}):
        group = [
            (idx.get(("confirm", 0, i, v)), idx.get(("confirm", 0, i, "D128"))) for i in range(1, 5)
        ]
        if not all(a and b and a["status"] == b["status"] == "OK" for a, b in group):
            continue
        for key in METRICS + ("total_cpu",):
            cpu = key == "total_cpu"
            delta = [
                float(a[key]) - float(b[key]) if cpu else change(a[key], b[key]) for a, b in group
            ]
            unit = "pp" if cpu else "%"
            lower = sum(d < 0 for d in delta)
            band = measured.get(key)
            if key in MEANS:
                ok = lower >= cfg["min_pairs"] and band is not None and median(delta) < -band
                verdict = "improved" if ok else "unconfirmed"
            elif key in TAILS:
                verdict = (
                    "noisy"
                    if band is None or band > tol
                    else "above_limit" if median(delta) > tol else "within_limit"
                )
            elif cpu:
                verdict = "regressed" if median(delta) > cfg["cpu_limit_pp"] else "within_limit"
            else:
                verdict = "inspect_extreme"
            result.append(
                dict(
                    variant=v,
                    metric=key,
                    unit=unit,
                    base_median=median(float(b[key]) for a, b in group),
                    candidate_median=median(float(a[key]) for a, b in group),
                    median_paired_change=median(delta),
                    lower=lower,
                    pairs=len(delta),
                    min_change=min(delta),
                    max_change=max(delta),
                    noise_pct=band,
                    over_tail_limit=int(median(delta) > tol) if key in TAILS else None,
                    verdict=verdict,
                )
            )
    return result


def contrasts(rows):
    """四格比较，按同一组的实测均值计算，两项独立下降不直接相加。"""
    result = []
    for r in rows:
        if r["phase"] != "confirm" or "+" not in r["variant"]:
            continue
        first, second = r["variant"].split("+")
        group = [
            x
            for x in rows
            if x["phase"] == "confirm" and x["rep"] == r["rep"] and x["status"] == "OK"
        ]
        d = {x["variant"]: x for x in group}
        if len(d) != 4:
            continue
        for k in MEANS:
            a, b, c, both = (float(d[x][k]) for x in ("D128", first, second, r["variant"]))
            result.append(
                dict(
                    rep=r["rep"],
                    metric=k,
                    first=first,
                    second=second,
                    baseline_us=a,
                    first_us=b,
                    second_us=c,
                    combined_us=both,
                    first_alone_us=b - a,
                    second_alone_us=c - a,
                    second_given_first_us=both - b,
                    first_given_second_us=both - c,
                    interaction_us=both - b - c + a,
                )
            )
    return result


def operations(rows):
    """库内计数是生命周期计数。保留分子和分母，不将试读命中率混同字节覆盖率。"""
    for r in rows:
        if r["library"] == "path":
            continue
        tries = int(r["t_tries"])
        calls = int(r["v9_calls"])
        allocs = int(r["v9_allocs"])
        pool_hits = int(r["v9_hits"])
        check(calls == allocs + pool_hits + int(r["v9_reuse"]), "取块计数不闭合")
        yield dict(
            trial=r["trial"],
            phase=r["phase"],
            variant=r["variant"],
            burst=r["burst"],
            rep=r["rep"],
            status=r["status"],
            verified=r["verified"],
            activate_per_frame=r["activate_per_frame"],
            checks_per_frame=r["checks_per_frame"],
            read_calls_per_frame=r["read_calls_per_frame"],
            empty_per_frame=r["empty_per_frame"],
            tries=tries,
            hits=r["t_hits"],
            hit_pct=100 * int(r["t_hits"]) / tries if tries else None,
            bytes_covered_pct=r["hit_bytes_pct"],
            alloc_calls=calls,
            allocs=allocs,
            alloc_pct=100 * allocs / calls,
            spare_hits=pool_hits,
            spare_fallbacks=r["v9_fallback"],
            spare_hits_pct=100 * pool_hits / calls,
            mean_us=r["mean_us"],
            send_book_mean_us=r["send_book_mean_us"],
            book_p999_us=r["send_book999_us"],
            total_cpu_pct=r["total_cpu"],
            feed_voluntary_s=r["feed_voluntary_s"],
        )


def milestones(rows, cfg):
    """把正式对照、追加复测和持续验证并列，按组统计目标命中和个别异常。"""
    by = defaultdict(list)
    for r in rows:
        if r["phase"] in ("confirm", "repeat", "sustain") and r["status"] == "OK":
            by[r["phase"], r["variant"]].append(r)
    for (phase, v), batch in by.items():
        n = sum(int(r["n"]) for r in batch)
        fields = {
            k: median(float(r[k]) for r in batch)
            for k in (
                "mean_us",
                "p50_us",
                "p99_us",
                "p999_us",
                "send_book_mean_us",
                "send_book99_us",
                "send_book999_us",
                "send_book_p9999_us",
                "plan_book999_us",
                "total_cpu",
            )
        }
        slow = sum(int(r["over1ms_n"]) for r in batch)
        nb = sum(float(r["mean_us"]) < cfg["goal_us"] for r in batch)
        yield dict(
            phase=phase,
            variant=v,
            runs=len(batch),
            sec_per_run=batch[0]["seconds"],
            timed=n,
            **fields,
            comm_mean_under5_runs=nb,
            under5_pct=sum(float(r["below5_pct"]) * int(r["n"]) for r in batch) / n,
            book_over1ms=slow,
            book_over1ms_ppm=1e6 * slow / n,
            worst_book_us=max(float(r["send_book_max_us"]) for r in batch)
        )


def spreadsheet(out, items):
    """适合直接在中文电子表格中打开。原始精度仍保留在 milestones.csv。"""
    stage = {"confirm": "四组对照", "repeat": "反序复测", "sustain": "持续验证"}
    translated = []
    for r in items:
        translated.append(
            {
                "阶段": stage[r["phase"]],
                "方案": r["variant"],
                "独立轮次": r["runs"],
                "每轮秒数": r["sec_per_run"],
                "计时行情总数": r["timed"],
                "发送至Feed平均(µs)": round(r["mean_us"], 3),
                "发送至Feed P50(µs)": round(r["p50_us"], 3),
                "发送至Feed P99(µs)": round(r["p99_us"], 3),
                "发送至Feed P99.9(µs)": round(r["p999_us"], 3),
                "通信均值低于5µs的轮数": r["comm_mean_under5_runs"],
                "单条通信低于5µs的比例(%)": round(r["under5_pct"], 4),
                "发送至订单簿更新平均(µs)": round(r["send_book_mean_us"], 3),
                "发送至订单簿更新P99(µs)": round(r["send_book99_us"], 3),
                "发送至订单簿更新P99.9(µs)": round(r["send_book999_us"], 3),
                "发送至订单簿更新P99.99(µs)": round(r["send_book_p9999_us"], 3),
                "计划至订单簿更新P99.9(µs)": round(r["plan_book999_us"], 3),
                "两进程CPU合计(%)": round(r["total_cpu"], 2),
                "发送至订单簿更新超过1ms总数": r["book_over1ms"],
                "每百万条超过1ms的条数": round(r["book_over1ms_ppm"], 3),
                "跨轮最慢发送至订单簿更新(µs)": round(r["worst_book_us"], 3),
            }
        )
    file = out / "comparison-zh.csv"
    with file.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(translated[0]))
        writer.writeheader()
        writer.writerows(translated)
    with file.open(encoding="utf-8-sig", newline="") as f:
        check(
            list(csv.DictReader(f)) == [{k: str(v) for k, v in r.items()} for r in translated],
            "中文表格读回失败",
        )


def burst_tail(rows, decomposition):
    """每轮选计划到 Book 最慢的千分之一，使用同一批序号计算三个非重叠区间。"""
    trials = {r["trial"]: r for r in rows if r["phase"] == "burst" and r["status"] == "OK"}
    grouped = defaultdict(list)
    for d in decomposition:
        if d["trial"] not in trials:
            continue
        r = trials[d["trial"]]
        check(int(d["slow_n"]) * 1000 == int(r["n"]), "突发慢样本计数不符")
        grouped[r["variant"], int(r["burst"])].append(d)
    for (v, b), items in grouped.items():
        n = sum(int(r["slow_n"]) for r in items)

        def component(k):
            return sum(float(r[k + "_slow_mean_us"]) * int(r["slow_n"]) for r in items) / n

        late, comm, book, total = map(component, ["late_send", "transport", "market", "total"])
        check(math.isclose(late + comm + book, total), "慢样本均值未闭合")
        yield dict(
            variant=v,
            burst=b,
            runs=len(items),
            n=n,
            before_send_us=late,
            transport_us=comm,
            after_feed_us=book,
            total_us=total,
            before_send_pct=100 * late / total,
        )


def export(out, cfg):
    rows = audit.read(out / "trials.csv")
    table(out / "operations.csv", list(operations(rows)))
    overview = list(milestones(rows, cfg))
    table(out / "milestones.csv", overview)
    spreadsheet(out, overview)
    table(out / "burst-tail.csv", list(burst_tail(rows, audit.read(out / "decomposition.csv"))))
    table(out / "noise.csv", noise(rows))
    table(out / "decisions.csv", decisions(rows, cfg))
    table(out / "interaction.csv", contrasts(rows))
    by = defaultdict(list)
    for item in audit.read(out / "paired.csv"):
        by[item["phase"], item["burst"], item["variant"], item["reference"]].append(item)
    changes = []
    for (phase, b, v, ref), batch in by.items():
        for metric in METRICS + ("cpu_diff_pp",):
            field = metric if metric == "cpu_diff_pp" else metric + "_pct"
            a = [float(z[field]) for z in batch]
            changes.append(
                dict(
                    phase=phase,
                    burst=b,
                    variant=v,
                    reference=ref,
                    metric=metric,
                    paired_median=median(a),
                    min_change=min(a),
                    max_change=max(a),
                    lower=sum(x < 0 for x in a),
                    pairs=len(a),
                )
            )
    table(out / "changes.csv", changes)
