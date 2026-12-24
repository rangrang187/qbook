"""只读取已关闭的 trial。按计划窗口选择事件，保留迟到、尾批和过载证据。"""

import argparse
import csv
import hashlib
import json
from pathlib import Path
import statistics
import numpy as np

NS = 10**9
INITIAL = 100000


def check(ok, why):
    if not ok:
        raise ValueError(why)


def rows(file):
    with file.open() as f:
        return [
            {k: int(v) if k != "file" else v for k, v in row.items()}
            for row in csv.DictReader(f)
        ]


def stats(ns):
    check(len(ns) > 0 and ns.min() >= 0, "空样本或负延迟")
    # nearest rank，不对长尾做插值。批均值不能恢复单条分布。
    indexes = [(a * len(ns) + 999) // 1000 - 1 for a in (500, 950, 990, 999)]
    sorted_part = np.partition(ns, indexes)
    return dict(
        zip(
            ("mean", "p50", "p95", "p99", "p999", "max"),
            [float(x) / 1000 for x in [ns.mean(), *sorted_part[indexes], ns.max()]],
        )
    )


def distribution(ns):
    """保存直方图及原图 500 个分位点，删除逐笔记录后仍能重绘。"""
    edges = np.unique(
        np.ceil(np.geomspace(1, max(2, int(ns.max()) + 1), 400)).astype(np.int64)
    )
    boundaries = np.r_[0, edges]
    counts = np.histogram(ns, bins=boundaries)[0]
    return dict(
        edges_ns=boundaries.tolist(),
        counts=counts.tolist(),
        quantiles_us=np.quantile(ns / 1000, np.linspace(0, 1, 500)).tolist(),
    )


def archived(d, m):
    packet = json.loads((d / "compact.json").read_text())
    payload = packet["measurement"]
    check(
        hashlib.sha256(
            json.dumps(payload, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
        == packet["sha256"],
        "精简结果校验和错误",
    )
    check(
        packet["trial"] == d.name
        and all(payload[k] == v for k, v in m.items() if k != "status"),
        "轮次不匹配",
    )
    return payload


def completion_times(tags, batches, initial=INITIAL, *, service=None):
    done = np.zeros(len(tags), dtype=np.int64)
    check(tags.max() <= 2, "原始记录类型无效")
    for kind, name in enumerate(("orders", "trades", "cancels")):
        entries = [b for b in batches if b["file"] == name + ".parquet"]
        lengths = np.array([b["rows"] for b in entries], dtype=np.int64)
        times = np.array([b["time"] for b in entries], dtype=np.int64)
        skip = initial if kind == 0 else 0
        selected = tags == kind
        check(
            np.all((lengths > 0) & (lengths <= 1024))
            and ((service or {}).get(name[:-1] + "_flush_ms", 0) > 0
                 or np.all(lengths[:-1] == 1024))
            and np.all(np.diff(times) >= 0)
            and int(lengths.sum()) == int(selected.sum()) + skip,
            "批次计数或时间错误 " + name,
        )
        done[selected] = np.repeat(times, lengths)[skip:]
    return done


def resources(d, lo, hi, hz):
    data = rows(d / "resources.csv")
    groups = []
    for a, b in zip(data, data[1:]):
        if a["time"] < lo or b["time"] > hi:
            continue
        dt = (b["time"] - a["time"]) / NS
        diff = lambda name: b[name] - a[name]
        record = {
            k[:-6] + "_cpu": diff(k) * 100 / hz / dt for k in b if k.endswith("_ticks")
        }
        record.update(
            seconds=(b["time"] - lo) / NS,
            service_mib=b["service_rss_kib"] / 1024,
            publisher_mib=b["publisher_rss_kib"] / 1024,
            service_write_mib_s=diff("write_bytes") / dt / 2**20,
            device_write_mib_s=(
                diff("device_bytes") / dt / 2**20 if a["device_bytes"] >= 0 else None
            ),
            steal_pct=100 * diff("steal") / max(1, diff("total")),
        )
        groups.append(record)
    check(groups, "缺少资源采样")
    return groups


def analyse(d, hz, *, retain_curves=False):
    m = json.loads((d / "trial.json").read_text())
    if m["status"] != "CHECKED":
        return m
    if (d / "compact.json").exists():
        return archived(d, m)
    rate, w, s, g, mode = [m[k] for k in ("rate", "warm", "seconds", "guard", "mode")]
    n = rate * (w + s + g)
    (pub,) = rows(d / "publisher.csv")
    check(pub["sent"] == n, "发送数量错误")
    start = pub["origin"]
    lo, hi = start + w * NS, start + (w + s) * NS
    window = slice(rate * w, rate * (w + s))
    m.update(status="VALID", total_s=(int((d / "received").read_text()) - start) / NS)
    if mode != "cal":
        check(int((d / "verified").read_text()) == INITIAL + n, "未通过逐行校验")
        (service,) = rows(d / "service.csv")
        for key, a, b in [
            ("close", "close_start", "close_end"),
            ("shutdown", "stop", "returned"),
            ("join", "stop", "metrics_join"),
            ("feed_stop", "stop", "feed_join"),
            ("book_stop", "feed_join", "book_join"),
            ("writer_stop", "book_join", "writer_join"),
        ]:
            m[key + "_ms"] = (service[b] - service[a]) / 1e6
        if "inspection_ns" in service:
            m["shutdown_ms"] -= service["inspection_ns"] / 1e6
            m["cpu_ns_per_event"] = service["cpu_ns"] / n
        else:
            m["shutdown_with_verification_ms"] = m.pop("shutdown_ms")
        if mode == "A":
            m["status"] = "CONTROL"
            return m
    stamps = np.memmap(d / "send.bin", dtype="<i8", mode="r").reshape(-1, 2)
    check(
        len(stamps) == n
        and np.all(stamps[:, 1] >= stamps[:, 0])
        and np.all(stamps[1:, 0] >= stamps[:-1, 1]),
        "发送时间轴错误",
    )
    sent = stamps[window, 0]
    late = (
        sent
        - start
        - (np.arange(rate * w, rate * (w + s), dtype=np.int64) * NS // rate)
    )
    m["late_us"] = stats(late)
    m["send_cost_us"] = stats(stamps[window, 1] - sent)
    if retain_curves:
        m["distributions"] = {"late": distribution(late)}

    def speeds(times):
        return np.diff(np.searchsorted(times, np.arange(lo, hi + 1, NS))).tolist()

    send_rates = speeds(stamps[:, 1])
    m.update(
        sent_s=sum(send_rates) / s,
        send_windows=send_rates,
        late_growth_us=float(np.median(late[-rate:]) - np.median(late[:rate])) / 1000,
    )
    pace_ok = (
        all(abs(x - rate) <= rate * 0.01 for x in send_rates)
        and m["late_growth_us"] <= 1000
    )
    if not pace_ok:
        m["status"] = "INVALID" if mode == "cal" else "OFF_TARGET"
    if mode == "cal":
        return m
    encoded = np.memmap(d / "add.bin", mode="r", dtype="<u8")
    check(len(encoded) == n, "Add 计数不符")
    tags = (encoded >> 62).astype(np.uint8)
    add = (encoded & ((1 << 62) - 1)).astype(np.int64)
    check(
        np.all(np.diff(add) >= 0) and np.all(add >= stamps[:, 0]),
        "跨进程时钟或 Add 顺序错误",
    )
    batches = rows(d / "batches.csv")
    batch = completion_times(tags, batches, service=service)
    check(np.all(batch >= stamps[:, 0]), "批次早于发送")
    check(service["last_add"] == add[-1], "最后一条 Add 不匹配")
    if retain_curves:
        m["distributions"].update(
            processing=distribution(add[window] - sent),
            batch=distribution(batch[window] - sent),
        )
    m.update(
        drain_ms=max(0, int(add[-1] - stamps[-1, 1])) / 1e6,
        processing_us=stats(add[window] - sent),
        batch_us=stats(batch[window] - sent),
        scheduled_us=stats(add[window] - sent + late),
        output_windows=speeds(add),
        tail_after_close=int(np.count_nonzero(batch[window] >= service["close_start"])),
    )
    m["added_s"] = sum(m["output_windows"]) / s
    m["batch_by_kind_us"] = {}
    for k, label in enumerate(("orders", "trades", "cancels")):
        select = tags[window] == k
        if select.any():
            m["batch_by_kind_us"][label] = stats((batch[window] - sent)[select])
    if mode == "C":
        metrics = rows(d / "metrics.csv")
        check(
            sum(b["rows"] for b in batches if b["file"] == "books.parquet")
            == metrics[-1]["snapshots"],
            "快照计数错误",
        )
        m["resources"] = resources(d, lo, hi, hz)
        # 不将独立采样的两个累计值当成队列的精确长度。
        backlog = [
            [
                (a["time"] - lo) / NS,
                a["decoded"] - a["book"],
                a["book"] - a["added"],
                int(np.searchsorted(stamps[:, 1], a["time"])) + INITIAL - a["added"],
            ]
            for a in metrics
            if lo <= a["time"] < hi
        ]
        check(len(backlog) >= s * 5, "缺少稳态窗口")
        m["lag"] = backlog
        m["peak_lag"] = [max(x) for x in list(zip(*backlog))[1:]]
        m["drift"] = [
            float(np.median(x[-5:]) - np.median(x[:5])) for x in list(zip(*backlog))[1:]
        ]
        if pace_ok and (
            abs(m["added_s"] - rate) > rate * 0.01
            or max(m["drift"]) > max(128, rate * 0.01)
        ):
            m["status"] = "SATURATED"
    return m


def main():
    p = argparse.ArgumentParser()
    p.add_argument("directory", type=Path)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    env = json.loads((args.directory / "environment.json").read_text())
    result = {}
    for f in sorted(args.directory.glob("*/trial.json")):
        d = f.parent
        m = analyse(d, env["hz"])
        result[d.name] = m
        print(
            d.name,
            m["status"],
            m.get("sent_s"),
            m.get("added_s"),
            m.get("processing_us", {}).get("p99"),
        )
    plan = env["plan"]
    count = (
        len(plan["rates"]) * plan["repeat"] * (3 if env["phase"] == "overhead" else 1)
    )
    check(count == len(result), "实验不完整")
    summary = {}
    for rate in plan["rates"]:
        trials = [
            m
            for m in result.values()
            if m["rate"] == rate and m["status"] == "VALID" and m["mode"] == "C"
        ]
        if len(trials) != plan["repeat"]:
            continue
        fields = {"added_s": [m["added_s"] for m in trials]}
        for k in ("processing_us", "batch_us"):
            for stat in trials[0][k]:
                fields[k + "_" + stat] = [m[k][stat] for m in trials]
        summary[rate] = {}
        for label, x in fields.items():
            sd = statistics.stdev(x) if len(x) > 1 else None
            summary[rate][label] = dict(
                median=statistics.median(x),
                mean=statistics.mean(x),
                minimum=min(x),
                maximum=max(x),
                stdev=sd,
                cv_pct=(
                    100 * sd / statistics.mean(x)
                    if sd is not None and statistics.mean(x)
                    else None
                ),
            )
    with args.output.open("x") as f:
        json.dump(
            dict(phase=env["phase"], trials=result, summary=summary),
            f,
            indent=2,
            allow_nan=False,
        )


if __name__ == "__main__":
    main()
