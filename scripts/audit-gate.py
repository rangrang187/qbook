"""验收前核对每轮表格与运行证据，按工况汇总并输出成对差异。"""

import argparse
from collections import defaultdict
from importlib import import_module
import json
import math
from pathlib import Path
from statistics import median

from latency_analysis import check

gate = import_module("run-gate")
read, table = gate.m.audit.read, gate.pa.table
metrics = (
    "mean_us",
    "p50_us",
    "p99_us",
    "p999_us",
    "after_mean_us",
    "send_book_mean_us",
    "send_book_p50_us",
    "send_book99_us",
    "send_book999_us",
    "plan_book99_us",
    "plan_book999_us",
    "receiver_cpu",
    "feed_cpu",
    "sub_io_cpu",
    "sender_cpu",
    "total_cpu",
    "feed_voluntary_s",
    "late999_us",
    "book_s",
    "added_s",
)


def expected():
    for phase, rate, burst, warm, seconds, guard, orders in gate.CASES:
        for rep, order in enumerate(orders, 1):
            for i in order:
                name = gate.NAMES[int(i)]
                yield f"{name}_{burst}/{phase}-full-{rate}-{rep}", name, warm, seconds, guard


def verify(tmp, out, manifest, items):
    by_trial = {r["trial"]: r for r in items}
    ids = list(expected())
    check(
        len(items) == len(ids) and set(by_trial) == {x[0] for x in ids},
        "主矩阵缺项或重复",
    )
    win = defaultdict(list)
    for row in read(out / "windows.csv"):
        win[row["trial"]].append(row)
    slow = defaultdict(list)
    for row in read(out / "slow.csv"):
        slow[row["trial"]].append(row)
    checks = []
    schedule = []
    for k, name, w, s, g in ids:
        p = tmp / "gate" / k
        raw = json.loads((p / "checked.json").read_text())
        r = raw["row"]
        check(
            all(by_trial[k][f] == ("" if v is None else str(v)) for f, v in r.items()),
            "CSV 与统计不一致",
        )
        check(
            r["variant"] == name and [r["warm"], r["seconds"], r["guard"]] == [w, s, g],
            k,
        )
        check(
            r["n"] == s * r["rate"]
            and r["verified"] == 100000 + (w + s + g) * r["rate"],
            k,
        )
        lib, mode, every, attempt = gate.rx.STRATEGIES[name]
        check(
            r["pub_sha256"] == manifest["hashes"]["original/libzmq.so.5"]
            and r["sub_sha256"] == manifest["hashes"][lib + "/libzmq.so.5"]
            and (r["feed_mode"], r["every"], r["attempt"]) == (mode, every, attempt),
            "库或策略不一致",
        )
        verify_trial(p, r)
        check(
            len(win[k]) == 10 * s
            and sum(int(x["over1ms_n"]) for x in win[k]) == r["over1ms_n"],
            "分窗错位",
        )
        samples = [
            (
                int(x["recv_ns"]) - int(x["send_ns"]),
                int(x["book_ns"]) - int(x["send_ns"]),
            )
            for x in slow[k]
        ]
        transport, market = gate.gate_storage.audit(out, r, samples)
        check(
            math.isclose(
                r["mean_us"] + r["after_mean_us"], r["send_book_mean_us"], rel_tol=1e-10
            ),
            "分段均值不符",
        )
        check(
            abs(r["sender_cpu"] + r["receiver_cpu"] - r["total_cpu"]) < 1e-6,
            "进程 CPU 分解不符",
        )
        peak = max(win[k], key=lambda x: float(x["max_us"]))
        origin = int((p / "origin").read_text()) + w * 10**9
        start = {}
        for x in read(p / "scheduling.csv"):
            role = x["role"]
            prev = start.get(role)
            start[role] = x
            if prev is None or prev["tid"] != x["tid"]:
                continue
            left, right = int(prev["time_ns"]) - origin, int(x["time_ns"]) - origin
            if left < 0 or right > s * 10**9:
                continue
            wait = ""
            if prev["rq_ns"] and x["rq_ns"] and int(x["rq_ns"]) > 0:
                wait = (int(x["rq_ns"]) - int(prev["rq_ns"])) / 10**6
            schedule.append(
                dict(
                    trial=k,
                    role=role,
                    start_ms=left / 1e6,
                    end_ms=right / 1e6,
                    runqueue_ms=wait,
                )
            )
        (pub,) = read(p / "publisher.csv")
        (svc,) = read(p / "service.csv")
        marks = [
            int(svc[x])
            for x in (
                "last_add",
                "stop",
                "feed_join",
                "book_join",
                "writer_join",
                "metrics_join",
                "joined",
                "returned",
            )
        ]
        check(marks == sorted(marks), "停止时序异常")
        checks.append(
            dict(
                trial=k,
                status=r["status"],
                verified=r["verified"],
                empty_polls=pub["empty_polls"],
                peak_transport_window_100ms=peak["index"],
                over1ms=r["over1ms_n"],
                slow_transport_dominant=transport,
                slow_market_dominant=market,
                shutdown_ms=(marks[-2] - marks[1]) / 1e6,
                feed_join_ms=(marks[2] - marks[1]) / 1e6,
            )
        )
    table(out / "checks.csv", checks)
    table(out / "schedule.csv", schedule)


def verify_trial(p, r):
    meta = json.loads((p / "trial.json").read_text())
    check(
        meta["exits"] == [0, 0]
        and meta["status"] == "CHECKED"
        and int((p / "verified").read_text()) == r["verified"],
        "未读回",
    )
    files = read(p / "compression.csv")
    check(
        len(files) == 5
        and sum(int(f["rows"]) for f in files if f["file"] != "books.parquet")
        == r["verified"],
        "文件记录数异常",
    )
    last = read(p / "metrics.csv")[-1]
    check(
        int(last["dropped"]) == 0
        and all(
            int(last[f]) == r["verified"] for f in ("feed", "decoded", "book", "added")
        ),
        "服务计数错误",
    )
    check(
        gate.q.digest(p / "production.yaml")
        == gate.q.digest(gate.q.ROOT / "config/config.yaml"),
        "配置漂移",
    )
    if r["library"] == "rx":
        check(
            int(r["t_errors"]) == 0 and int(r["h_max_skipped"]) <= 127,
            "接收试读报错或命令检查不及时",
        )
        if r["variant"] == "V3":
            check(int(r["t_hits"]) > 0, "试读未命中")


def summarize(out, items):
    groups = defaultdict(dict)
    for r in items:
        if r["status"] == "ok" and r["phase"] != "smoke":
            key = (r["phase"], int(r["rate"]), int(r["burst"]), int(r["seconds"]))
            v = groups[key].setdefault(r["variant"], {})
            check(r["rep"] not in v, "重复轮次")
            v[r["rep"]] = r
    results, pairs = [], []
    for (phase, rate, burst, seconds), series in sorted(groups.items()):
        key = dict(phase=phase, rate=rate, burst=burst, seconds=seconds)
        for i, name in enumerate(gate.NAMES):
            v = series.get(name, {})
            if not v:
                continue
            means = {f: median(float(x[f]) for x in v.values()) for f in metrics}
            results.append(
                dict(
                    **key,
                    variant=name,
                    rounds=len(v),
                    **means,
                    over1ms_n=sum(int(x["over1ms_n"]) for x in v.values()),
                    n=sum(int(x["n"]) for x in v.values()),
                    worst_us=max(float(x["send_book_max_us"]) for x in v.values()),
                )
            )
            for base in dict.fromkeys(("Baseline", gate.NAMES[i - 1])) if i else []:
                ref = series.get(base, {})
                for rep in sorted(ref.keys() & v.keys()):
                    x, y = ref[rep], v[rep]
                    delta = {
                        f + "_reduction_pct": 100 * (1 - float(y[f]) / float(x[f]))
                        for f in metrics[:10]
                        if float(x[f])
                    }
                    pairs.append(
                        dict(
                            **key,
                            rep=rep,
                            reference=base,
                            candidate=name,
                            **delta,
                            receiver_cpu_delta_pp=float(y["receiver_cpu"])
                            - float(x["receiver_cpu"]),
                        )
                    )
    table(out / "summary.csv", results)
    table(out / "paired.csv", pairs)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("tmp", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    out = args.out
    manifest = json.loads((out / "experiment.json").read_text())
    for name, sha in manifest["hashes"].items():
        check(gate.q.digest(args.tmp / name) == sha, "实验后哈希不符")
    items = read(out / "trials.csv")
    verify(args.tmp, out, manifest, items)
    summarize(out, items)
    details = read(out / "queue.csv")
    check(
        len(details) == 8
        and {(x["variant"], int(x["rep"])) for x in details}
        == {(name, i) for name in gate.NAMES for i in (1, 2)},
        "入队诊断缺失",
    )
    for r in details:
        path = args.tmp / "gate" / "detail" / r["trial"]
        verify_trial(path, json.loads((path / "checked.json").read_text())["row"])
        check(
            float(r["send_push_lower_mean_us"]) <= float(r["send_push_return_mean_us"]),
            "入队区间无效",
        )
    controls = read(out / "controls.csv")
    check(
        [r["variant"] for r in controls] == ["V2", "V3"]
        and all(
            r["status"] == "PASS"
            and r["pub_sha256"] == manifest["hashes"]["original/libzmq.so.5"]
            and r["sub_sha256"] == manifest["hashes"]["rx/libzmq.so.5"]
            for r in controls
        ),
        "功能控制缺失",
    )
    for phase in ("smoke", "normal", "low", "burst", "high", "sustain", "queue"):
        rows = [r for r in items + details if r["phase"] == phase]
        print(
            phase,
            len(rows),
            sum(r["status"] == "ok" for r in rows),
            sum(int(r["n"]) for r in rows),
            sum(int(r["verified"]) for r in rows),
        )


if __name__ == "__main__":
    main()
