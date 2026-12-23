"""从已归档的逐批记录独立重算计数、占比、时间边界，导出可重绘的表。"""

import csv
import gzip
from collections import defaultdict
from math import isclose
from pathlib import Path
from statistics import median

from codec_service_metrics import table
from combo_audit import check_blocks, need, read, rows
from next_handoff_audit import audit as check_handoff
from next_plan import plan

NS = 10**9


def write(path, records):
    out = table(records)
    path.write_text(out, encoding="utf-8-sig")
    need(path.read_text(encoding="utf-8-sig") == out, "无法复读表格")


def inspect(folder):
    x = read(folder / "row.json")
    m = read(folder / "summary.json")
    conf = read(folder / "trial.json")
    need(
        conf["status"] == "CHECKED" and conf["exits"] == [0, 0] and x["name"] == folder.name,
        folder.name,
    )
    need(
        all(conf[k] == m[k] for k in conf)
        and all(m[k] == x[k] for k in m if k in x and k != "drain_ms"),
        "轮次身份错误",
    )
    r, s, w, g = x["rate"], x["seconds"], x["warm"], x["guard"]
    n = r * (w + s + g) + 100000
    need(x["verified"] == n and x["n"] == r * s, "校验行数")
    mm = rows(folder / "metrics.csv")[-1]
    need(
        int(mm["dropped"]) == 0
        and all(int(mm[k]) == n for k in ["feed", "decoded", "book", "added"]),
        "阶段终值",
    )
    (pub,) = rows(folder / "publisher.csv")
    need(int(pub["sent"]) == n - 100000, "发送计数")
    origin = int(pub["origin"])
    lo, hi = origin + w * NS, origin + (w + s) * NS
    (svc,) = rows(folder / "service.csv")
    times = [
        int(svc[k])
        for k in [
            "last_add",
            "stop",
            "feed_join",
            "book_join",
            "close_start",
            "close_end",
            "writer_join",
            "metrics_join",
            "joined",
            "returned",
        ]
    ]
    need(hi < times[0] and times == sorted(times), "关闭时序")
    check_blocks(folder, m, lo, hi)
    samples = [z for z in rows(folder / "resources.csv") if lo <= int(z["time"]) <= hi]
    hz = read(folder.parent.parent / "checks/environment.json")["hz"]
    for key in ["writer", "bg", "book", "feed", "service"]:
        ticks = key + "_ticks"
        cpu = [
            (int(b[ticks]) - int(a[ticks])) * 100 * NS / (hz * (int(b["time"]) - int(a["time"])))
            for a, b in zip(samples, samples[1:])
        ]
        need(cpu and min(cpu) >= 0 and isclose(sum(cpu) / len(cpu), x[key + "_cpu"]), key + " CPU")
    per_sec = [0] * s
    files = {v["file"].split(".")[0]: v for v in rows(folder / "compression.csv")}
    need(
        len(files) == 5 and sum(int(t["bytes"]) for t in files.values()) == x["parquet_bytes"],
        "文件体积",
    )
    sizes = defaultdict(int)
    triggers = defaultdict(int)
    k = max(1, int(x["QN_K"]))
    last_post, last_done, drain, write, starts, wait_over_100us = 0, [], 0, 0, 0, 0
    post_late = write_late = 0
    with gzip.open(folder / "groups.csv.gz", "rt") as f:
        groups = list(csv.DictReader(f))
        x.update(check_handoff({**conf, **x}, groups, lo, hi))
        for q in groups:
            file = q["file"]
            start, req, grant, post, t0, t1, done = (
                int(q[j]) for j in ["first", "request", "grant", "post", "write", "end", "callback"]
            )
            need(
                last_post <= req
                and start <= req <= grant <= post <= t0 <= t1 <= done
                and (not last_done or last_done[-1] <= t0)
                and (len(last_done) < k or last_done[-k] <= grant),
                "跨批顺序或容量异常",
            )
            last_post = post
            last_done.append(done)
            count = int(q["rows"])
            need(1 <= count <= 1024 and ((count == 1024) == (q["trigger"] == "full")), "满批错误")
            if q["trigger"] == "timeout":
                need(start < int(q["deadline"]) <= req, "未到期")
            if q["trigger"] == "close":
                need(req >= times[4], "停机")
            sizes[file] += count
            if lo <= req < hi:
                triggers[q["trigger"]] += 1
                wait_over_100us += int(grant - req > 100000)
            if lo <= t0 < hi:
                starts += 1
                post_late += int(t0 - post > 1000000)
                write_late += int(t1 - t0 > 1000000)
            if lo <= done < hi and file in ("orders", "trades", "cancels"):
                per_sec[(done - lo) // NS] += count
            drain += max(0, min(grant, hi) - max(req, lo))
            write += max(0, min(t1, hi) - max(t0, lo))
    need(
        last_done[-1] <= times[5]
        and all(sizes[name] == int(value["rows"]) for name, value in files.items()),
        "文件行和回调",
    )
    need(
        isclose(drain * 100 / (s * NS), x["drain_pct"])
        and isclose(write * 100 / (s * NS), x["write_pct"])
        and starts / s == x["calls_s"]
        and triggers["timeout"] == x["timeout_calls"],
        "交接与写入",
    )
    counts = rows(folder / "counts.csv")
    need(
        [int(z["written"]) for z in counts] == per_sec and isclose(sum(per_sec) / s, x["written_s"]),
        "窗口完成率",
    )
    need(
        all([int(z[key]) for z in counts] == m["windows"][key] for key in m["windows"]),
        "每秒记录不符",
    )
    series = rows(folder / "series.csv")
    need(
        len(series) == s * 10 and sum(int(z["over_1ms"]) for z in series) == x["over_1ms"], "慢行情数"
    )
    need(
        isclose(sum(float(z["writing_ms"]) for z in series), write / 1e6)
        and isclose(sum(float(z["blocked_ms"]) for z in series), drain / 1e6),
        "窗口相交",
    )
    for kind in ("market", "writer", "scheduled_book", "batch", "send_book"):
        need(
            all(
                m["stats"][kind][a] == x[kind + "_" + a + "_us"]
                for a in ("mean", "p50", "p99", "p999", "max")
            ),
            "分位数摘要",
        )
    need(isclose(x["writer_total_cpu"], x["writer_cpu"] + x["bg_cpu"]), "线程 CPU")
    if x["detail"]:
        steps = rows(folder / "stages.csv")
        for entry in rows(folder / "files.csv"):
            v = [float(z["mean"]) for z in steps if z["file"] == entry["file"]]
            need(len(v) == 8 and isclose(sum(v), float(entry["book_batch_mean_us"])), "分段总和")
    # 统一以 Book 完成事件计算队尾。处理上一窗口的积压会使回调数短时高于计划数。
    book_count = sum(int(z["book"]) for z in counts)
    added_count = sum(int(z["added"]) for z in counts)
    pending = int(series[-1]["end_unwritten"])
    unadded = int(series[-1]["end_unadded"])
    need(book_count - sum(per_sec) == x["pending_delta"], "跨窗未写入变化")
    entry_pending = pending - x["pending_delta"]
    entry_unadded = unadded - book_count + added_count
    need(
        0 <= entry_pending <= x["peak_unwritten"] and 0 <= entry_unadded <= x["peak_unadded"],
        "跨窗积压计算",
    )
    need(sum(int(z["over_1ms"]) for z in series) == x["over_1ms"], "行情延迟汇总")
    x.update(
        initial_unwritten=entry_pending,
        final_unwritten=pending,
        initial_unadded=entry_unadded,
        final_unadded=unadded,
    )
    x.update(
        physical_groups=len(last_done),
        handoffs_over_100us=wait_over_100us,
        post_over_ms=post_late,
        write_over_ms=write_late,
        callback_net_growth=s * r - sum(per_sec),
        worst_100ms_market_p999_us=max(float(z["market_p999_us"]) for z in series),
        seconds_off_after_book=sum(
            abs(int(z["added"]) - r) > r * 0.01 or abs(int(z["book"]) - r) > r * 0.01 for z in counts
        ),
    )
    return x


def summarize(data):
    grouped = defaultdict(list)
    for x in data:
        grouped[x["phase"], x["rate"], x["label"]].append(x)
    output = []
    for (phase, rate, label), samples in grouped.items():
        sample = samples[0]
        row = dict(
            phase=phase,
            rate=rate,
            label=label,
            seconds=sample["seconds"],
            rounds=len(samples),
            sender_pass=sum(x["send_ok"] for x in samples),
            window_pass=sum(x["all_ok"] for x in samples),
            validated=sum(x["verified"] for x in samples),
            sampled=sum(x["n"] for x in samples),
        )
        for key in sample:
            if key not in row and key not in ("index", "epoch") and type(sample[key]) in (int, float):
                values = [x[key] for x in samples if x[key] is not None]
                row[key] = median(values) if len(samples) == len(values) else None
        for key in [
            "market_p999_us",
            "writer_p999_us",
            "batch_p999_us",
            "trades_due_batch_p999_us",
            "drain_pct",
            "bg_cpu",
            "write_pct",
        ]:
            row["min_" + key] = min(t[key] for t in samples)
            row["max_" + key] = max(t[key] for t in samples)
        output.append(row)
    return output


def combine(root, phases, partial=False):
    folders = sorted(
        t.parent
        for t in (root / "trials").glob("*/row.json")
        if not t.parent.name.startswith("pilot-")
    )
    data = sorted([inspect(folder) for folder in folders], key=lambda x: x["epoch"])
    need(
        len({t["binary_sha"] for t in data}) == 1
        and data[0]["binary_sha"]
        == read(root / "checks/environment.json")["executables"]["next/study/study"],
        "服务程序变更",
    )
    if not partial:
        planned = [job for phase in phases for job in plan(phase)]
        need(len(planned) == len(data), "未完成实验矩阵")
        for job, x in zip(planned, data, strict=True):
            need(
                all(
                    job[key] == x[key]
                    for key in ["phase", "rate", "label", "index", "burst", "detail"]
                )
                and job["duration"] == (x["warm"], x["seconds"], x["guard"]),
                "参数或实验顺序不符 " + x["name"],
            )
    files = []
    for x in data:
        d = root / "trials" / x["name"]
        for rec in rows(d / "files.csv"):
            files.append(dict(phase=x["phase"], index=x["index"], **rec))
    for name, records in [
        ("trials.csv", data),
        ("by_file.csv", files),
        ("summary.csv", summarize(data)),
    ]:
        keys = list(dict.fromkeys(key for rec in records for key in rec))
        write(root / name, [{k: x.get(k) for k in keys} for x in records])
    return data


if __name__ == "__main__":
    import os

    data = combine(Path(os.environ["QW_RESULTS"]), [], partial=True)
    print("verified", len(data), sum(x["verified"] for x in data))
