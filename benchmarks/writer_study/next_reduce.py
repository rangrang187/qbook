"""用文件的实际行组长度关联原行情，核验阶段因果及每轮原始统计。计时统一为 ns。"""

import csv
import gzip
import json
import shutil

import numpy as np
import reduce
from codec_service_metrics import table
from combo_audit import check_blocks, event_rows, need, read, rows
from latency_analysis import due, old, stats

NS = 10**9
FILES = ("orders", "trades", "cancels")


def i64(v):
    return np.fromiter(v, dtype="i8")


def get(d, name):
    return np.loadtxt(d / (name + ".csv"), delimiter=",", skiprows=1, dtype="i8", ndmin=2).T


def completion(tags, batches, initial=100000):
    out = np.empty(len(tags), dtype="i8")
    need(np.all(tags < 3), "记录类型")
    for k, file in enumerate(FILES):
        take = [b for b in batches if b["file"] == file + ".parquet"]
        lengths = i64(b["rows"] for b in take)
        times = i64(b["time"] for b in take)
        n = initial if not k else 0
        select = tags == k
        need(
            np.all((lengths > 0) & (lengths <= 1024))
            and lengths.sum() == select.sum() + n
            and np.all(np.diff(times) >= 0),
            "行组长度或累计时间",
        )
        out[select] = np.repeat(times, lengths)[n:]
    return out


def detail_stats(values, prefix):
    return {prefix + "_" + k + "_us": v for k, v in stats(values).items() if k != "n"}


def analyze(d, target):
    m = read(d / "trial.json")
    need(m["status"] == "CHECKED" and m["exits"] == [0, 0], "子进程失败")
    need("receive_mode=low_latency" in (d / "service.log").read_text(), "模式")
    need(len(set(int(f.read_text()) for f in [*d.glob("tid-*"), d / "bg-tid"])) == 5, "线程")
    w, s, g, r = m["warm"], m["seconds"], m["guard"], m["rate"]
    n = (w + s + g) * r
    origin = int((d / "origin").read_text())
    a, b = origin + w * NS, origin + (w + s) * NS
    cut = slice(w * r, (w + s) * r)
    k = max(1, int(m["QN_K"]))
    groups = rows(d / "batches.csv")
    names = np.asarray([t["file"].split(".")[0] for t in groups])
    count = i64(t["rows"] for t in groups)
    done = i64(t["time"] for t in groups)
    req, grant = get(d, "drain")
    (post,) = get(d, "posted")
    start, stop = get(d, "write")
    timeouts = rows(d / "timeout.csv")
    first = i64(x["first"] for x in timeouts)
    deadlines = i64(x["deadline"] for x in timeouts)
    why = np.asarray([x["reason"] for x in timeouts])
    need(all(len(x) == len(count) for x in (first, req, grant, post, start, stop, done)), "批次配对")
    for earlier, later in zip(
        [first, req, grant, post, start, stop], [req, grant, post, start, stop, done]
    ):
        need(np.all(earlier <= later), "跨线程交接时间倒退")
    need(
        np.all(done[:-k] <= grant[k:])
        and np.all(done[:-1] <= start[1:])
        and np.all(post[:-1] <= req[1:]),
        "超出许可容量或顺序执行错误",
    )
    need(
        np.all((count > 0) & (count <= 1024)) and np.all((count == 1024) == (why == "full")), "完整批"
    )
    need(set(why) <= set(["timeout", "close", "full"]), "提交原因")
    close = old.rows(d / "service.csv")[0]
    need(
        np.all(req[why == "close"] >= close["close_start"]) and np.all(done <= close["close_end"]),
        "尾批",
    )
    need(
        np.all(
            (deadlines[why == "timeout"] > 0) & (req[why == "timeout"] >= deadlines[why == "timeout"])
        ),
        "提前提交",
    )
    need(
        close["feed_join"] <= close["book_join"] <= close["writer_join"] <= close["metrics_join"],
        "join 次序",
    )
    sizes = {x["file"].split(".")[0]: x for x in old.rows(d / "compression.csv")}
    need(
        set(sizes) == set(FILES) | {"levels", "books"}
        and sum(x["bytes"] for x in sizes.values()) == m["parquet_bytes"],
        "文件大小/类型",
    )
    phys = {f: [] for f in sizes}
    for x in old.rows(d / "rowgroups.csv"):
        phys[x["file"].split(".")[0]].append(x["rows"])
    for f in sizes:
        pick = names == f
        need(
            np.array_equal(count[pick], phys[f]) and count[pick].sum() == sizes[f]["rows"],
            "物理行组与回调不一致",
        )
        exp = m["QN_MS"] if f[0].upper() in m["QN_MASK"] else "0"
        need(
            np.all(deadlines[pick] == (first[pick] + int(exp) * 10**6 if int(exp) else 0)),
            "首条起算超时",
        )
        if f in FILES:
            need(sizes[f]["rows"] == event_rows(n)[f + ".parquet"], "MBO 比例")
            need((d / f"recv_{f}.bin").stat().st_size == sizes[f]["rows"] * 8, "本地接收时间")
    need(np.all(req[why != "close"] <= close["close_start"]) and len(groups) < 200000, "容量")
    last = old.rows(d / "metrics.csv")[-1]
    need(
        last["dropped"] == 0
        and all(last[j] == n + 100000 for j in ["feed", "decoded", "book", "added"])
        and sizes["books"]["rows"] == last["snapshots"],
        "阶段或快照计数",
    )
    fn = old.completion_times
    try:
        old.completion_times = completion
        data = reduce.process(d, clean=False)
    finally:
        old.completion_times = fn
    check_blocks(d, data, a, b)
    row = {
        j: data[j]
        for j in [
            "name",
            "phase",
            "index",
            "label",
            "rate",
            "seconds",
            "warm",
            "guard",
            "burst",
            "detail",
            "QN_CODEC",
            "QN_K",
            "QN_MASK",
            "QN_MS",
            "binary_sha",
            "epoch",
            "n",
            "verified",
            "send_ok",
            "rate_ok",
            "sent_s",
            "received_s",
            "book_s",
            "added_s",
            "written_s",
            "writer_cpu",
            "bg_cpu",
            "writer_total_cpu",
            "service_cpu",
            "feed_cpu",
            "book_cpu",
            "peak_mib",
            "service_write_mib_s",
            "record_blocks",
            "feed_blocks",
            "record_failures",
            "feed_failures",
            "peak_unadded",
            "peak_unwritten",
            "pending_delta",
            "over_1ms",
            "tail_write_ms",
            "tail_closed",
            "close_ms",
            "write_pct",
            "parquet_bytes",
        ]
    }
    row.update(
        bytes_event=m["parquet_bytes"] / (n + 100000),
        over_ms_pct=data["over_1ms"] * 100 / (s * r),
        tail_add_ms=data["drain_ms"],
        record_block_ms=data["record_block_ns"] / 1e6,
        feed_block_ms=data["feed_block_ns"] / 1e6,
    )
    for j in [
        "market",
        "writer",
        "batch",
        "scheduled_book",
        "send_book",
        "send_batch",
        "late",
        "write",
    ]:
        for tag, value in data["stats"][j].items():
            if tag not in ["n", "p1", "p5"]:
                row[f"{j}_{tag}_us"] = value

    def clip(x, y):
        return np.maximum(0, np.minimum(y, b) - np.maximum(x, a))

    front = (req >= a) & (req < b)
    back = (start >= a) & (start < b)
    previous = clip(np.maximum(req[k:], start[:-k]), np.minimum(grant[k:], stop[:-k]))
    row.update(
        drain_pct=100 * float(clip(req, grant).sum()) / (s * NS),
        full_overlap_pct=100 * float(previous.sum()) / (s * NS),
        calls_s=float(back.sum() / s),
        timeout_calls=int((front & (why == "timeout")).sum()),
        peak_inflight=int(np.max(np.arange(1, len(done) + 1) - np.searchsorted(done, post, "right"))),
        **detail_stats(grant[front] - req[front], "drain"),
        **detail_stats(start[front] - post[front], "post"),
    )
    written_at = np.searchsorted(done, a + np.arange(s + 1) * NS)
    written = np.diff(np.r_[0, np.cumsum(np.where(np.isin(names, FILES), count, 0))][written_at])
    need(written.mean() == row["written_s"], "批次墙钟完成量不符")
    row["written_ok"] = bool(abs(row["written_s"] - r) <= 0.01 * r)
    row["windows_off"] = int(sum(abs(x - r) > 0.01 * r for x in written))
    for key in data["windows"]:
        row["off_" + key] = int(sum(abs(x - r) > 0.01 * r for x in data["windows"][key]))
    row["all_ok"] = bool(row["written_ok"] and row["rate_ok"])

    def arr(name, dt="<i8"):
        return np.memmap(d / (name + ".bin"), dt, mode="r")

    book = arr("t10")[cut]
    recv = arr("t2")[cut]
    encoded = arr("add", "<u8")
    tags = (encoded >> 62).astype("u1")
    add = (encoded[cut] & ((1 << 62) - 1)).view("<i8")
    row["book_after_cut"] = int(np.count_nonzero(book >= b))
    row["add_after_cut"] = int(np.count_nonzero(add >= b))
    row["after_cut"] = 0
    row["max_oldest_us"] = 0.0
    if m["detail"]:
        pop, append = arr("detail").reshape(-1, 2)[cut].T
        need(np.all((book <= pop) & (pop <= append) & (append <= add)), "出队和追加探针异常")
    files = []
    segment = []
    for kind, f in enumerate(FILES):
        groups_idx = np.flatnonzero(names == f)
        offset = 100000 if kind == 0 else 0
        loc = np.flatnonzero(tags[cut] == kind)
        group = np.repeat(groups_idx, count[groups_idx])[offset:]
        need(len(group) == int((tags == kind).sum()), "分文件记录映射")
        skip = int(np.count_nonzero(tags[: cut.start] == kind))
        group = group[skip : skip + len(loc)]
        plan = origin + due(loc + cut.start, r, m["burst"])
        end = done[group]
        delay = end - plan
        need(
            np.all((plan <= recv[loc]) & (book[loc] <= req[group]))
            and len(loc) == s * r * [55, 10, 35][kind] // 100,
            "凑批时间或类型不符",
        )
        row["after_cut"] += int((end >= b).sum())
        timed = (names == f) & back
        timed_req = (names == f) & front
        num = int(timed.sum())
        oldest = req[timed_req] - first[timed_req]
        row["max_oldest_us"] = max(row["max_oldest_us"], float(oldest.max()) / 1000)
        wait = timed_req & (why == "timeout")
        info = dict(
            name=m["name"],
            file=f,
            rate=r,
            label=m["label"],
            n=len(loc),
            rows=sizes[f]["rows"],
            file_bytes=sizes[f]["bytes"],
            batches=num,
            mean_rows=float(count[timed].mean()),
            timeouts=int(wait.sum()),
            oldest_mean_us=float(oldest.mean()) / 1000,
            oldest_max_us=float(oldest.max()) / 1000,
            timeout_late_max_us=float((req[wait] - deadlines[wait]).max()) / 1000
            if wait.any()
            else None,
            write_pct=100 * float(clip(start, stop)[names == f].sum()) / (s * NS),
            over_100ms=int((delay > 100 * 10**6).sum()),
            over_20ms=int((delay > 20 * 10**6).sum()),
            over_10ms=int((delay > 10 * 10**6).sum()),
            **detail_stats(delay, "due_batch"),
            **detail_stats(end - book[loc], "book_batch"),
            **detail_stats(stop[timed] - start[timed], "write"),
        )
        files.append(info)
        for field in [
            "batches",
            "mean_rows",
            "due_batch_p999_us",
            "due_batch_p99_us",
            "book_batch_p999_us",
            "over_100ms",
            "write_mean_us",
            "write_pct",
            "file_bytes",
        ]:
            row[f + "_" + field] = info[field]
        if m["detail"]:
            steps = [
                book[loc],
                pop[loc],
                append[loc],
                req[group],
                grant[group],
                post[group],
                start[group],
                stop[group],
                end,
            ]
            for key, x, y in zip(
                [
                    "book_pop",
                    "pop_append",
                    "fill",
                    "drain",
                    "prepare",
                    "bg_wait",
                    "write",
                    "callback",
                ],
                steps,
                steps[1:],
            ):
                delta = y - x
                need(delta.min() >= 0, "阶段倒退")
                segment.append(dict(name=m["name"], file=f, stage=key, **stats(delta)))
            need(
                abs(sum(x["mean"] for x in segment[-8:]) - info["book_batch_mean_us"]) < 0.0001,
                "分解和不符",
            )
        del loc, group, delay, end, plan
    # 时间窗内的数量以正式墙钟统计，延迟按原计划序号选样。原始 Add 完成可能晚于满批交接。
    need(sum(x["n"] for x in files) == s * r, "正式原始样本总量")
    chrono = []
    for j, win in enumerate(rows(d / "windows.csv")):
        lo = a + j * NS // 10
        hi = lo + NS // 10
        part = slice(j * r // 10, (j + 1) * r // 10)
        stamp = book[part] - recv[part]
        q = stats(stamp)
        need(float(win["market_p99_us"]) == q["p99"], "时间序列不符")
        values = dict(**win, market_p999_us=q["p999"], over_1ms=int((stamp > 10**6).sum()))
        if m["phase"] in ("steady", "recheck"):
            values["writer_p999_us"] = stats(add[part] - book[part])["p999"]
        for key, x, y in [("writing", start, stop), ("blocked", req, grant)]:
            x0 = np.searchsorted(y, lo, "right")
            x1 = np.searchsorted(x, hi)
            values[key + "_ms"] = (
                float((np.minimum(y[x0:x1], hi) - np.maximum(x[x0:x1], lo)).sum()) / 1e6
            )
        chrono.append(values)
    need(sum(x["over_1ms"] for x in chrono) == row["over_1ms"], "窗内慢行情数")
    need(abs(sum(x["blocked_ms"] for x in chrono) - row["drain_pct"] * s * 10) < 0.001, "等位占比")
    from next_zoom import save

    save(d, m, a, start, stop)
    (d / "series.csv").write_text(table(chrono))
    (d / "files.csv").write_text(table(files))
    if segment:
        (d / "stages.csv").write_text(table(segment))
    (d / "counts.csv").write_text(
        table(
            [
                dict(
                    second=i + 1,
                    **{key: x[i] for key, x in data["windows"].items()},
                    written=int(written[i]),
                )
                for i in range(s)
            ]
        )
    )
    # 归档轻量表格和可重绘数据。每批明细压缩成一张 CSV。
    with gzip.open(d / "groups.csv.gz", "wt", compresslevel=2) as z:
        out = csv.writer(z)
        out.writerow(
            [
                "file",
                "rows",
                "trigger",
                "first",
                "deadline",
                "request",
                "grant",
                "post",
                "write",
                "end",
                "callback",
            ]
        )
        out.writerows(
            zip(names, count, why, first, deadlines, req, grant, post, start, stop, done, strict=True)
        )
    with gzip.open(d / "groups.csv.gz", "rt") as z:
        need(sum(1 for _ in z) == len(done) + 1, "明细重读")
    (d / "row.json").write_text(json.dumps(row, allow_nan=False, indent=1))
    need(read(d / "row.json") == row, "轮次结果")
    reduce.compact(d)
    for key in ["rowgroups", "posted", "batches", "timeout", "drain", "write", "windows", "qw_pause"]:
        (d / (key + ".csv")).unlink()
    for p in d.iterdir():
        if p.suffix not in (".csv", ".gz", ".json", ".yaml"):
            p.unlink()
    shutil.move(str(d), str(target))
    print(
        row["name"],
        "valid rate",
        row["all_ok"],
        "write%/drain%",
        round(row["write_pct"], 2),
        round(row["drain_pct"], 2),
        "market P99.9",
        row["market_p999_us"],
        "writer",
        row["writer_p999_us"],
        "trade ms",
        row["trades_due_batch_p999_us"] / 1000,
        flush=True,
    )
    return row
