"""长测中最久的 Record 满重试和逐笔慢行情，按实际单调时钟排列，批次编号从 0 开始。

python3 -B benchmarks/writer_study/tail_case.py results/benchmarks/writer-tail results/benchmarks/writer-tail/cases

每轮选择正式窗内重试覆盖最长的 Record 段；若有多段 Feed 与其重合，选重合最长的。
runs.csv 中 before / during / after 按真实接收时刻互斥分类，之前和之后包含全轮其他停顿。
timeline.csv 进一步按该次暂停和恢复时刻切开。slow_overlap 是同一条行情区间与该段相交，
不可跨段求和。slow_recv 才能跨段求和。ms.csv 中 pre_book、pre_add 是每毫秒末的未完成数，
并非队列的瞬时长度。所有 ms 相对于正式窗口起点，区间左闭右开，CPU 时长单独标注。
"""
import argparse
from array import array
from bisect import bisect_left, bisect_right
import csv
import gzip
import json
from pathlib import Path

MS = 10**6
SEC = 10**9


def read(path):
    with (gzip.open if path.suffix == ".gz" else open)(path, "rt", encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


def check(ok, why):
    if not ok:
        raise ValueError(why)


def intervals(folder, key, lo, hi):
    last = 0
    for row in read(folder / (key+"_blocks.csv")):
        a, b = int(row["begin"]), int(row["end"])
        check(last <= a < b, f"{folder} 重试时间倒序")
        last = b
        if b > lo and a < hi:
            yield a, b, int(row["seq"])


def inspect(folder, trial, output):
    name = folder.name
    row = json.loads((folder/"row.json").read_text())
    lo = int(next(read(folder/"publisher.csv"))["origin"]) + trial["warm"]*SEC
    hi = lo + trial["seconds"]*SEC
    k = max(1, int(trial["QN_K"]))
    def ms(t):
        return (t-lo)/MS if t else None
    summary = dict(name=name, phase=trial["phase"], arm=trial.get("arm",""), seconds=trial["seconds"],
                   all_ok=row["all_ok"], market_p999_us=row["market_p999_us"], slow=row["over_1ms"])
    recv, book = array("q"), array("q")
    with gzip.open(folder/"slow.csv.gz", "rt") as f:
        check(next(f).strip() == "seq,recv_ns,book_ns,add_ns", "慢行情表头有误")
        prev = 0
        for line in f:
            seq, start, end, add = map(int, line.split(","))
            check(seq > prev and end-start > MS and add >= end and
                  (not recv or start >= recv[-1] and end >= book[-1]), f"{name} 慢行情时间有误")
            prev = seq
            recv.append(start)
            book.append(end)
    check(len(recv) == summary["slow"], f"{name} 慢行情总数不符")
    # 正式计划序号中所有慢行情均保留，实际接收晚于正式墙钟边界也保留。
    def count(a, b):
        return bisect_left(recv, b) - bisect_left(recv, a)
    def overlap(a, b):
        return bisect_left(recv, b) - bisect_right(book, a)
    record = list(intervals(folder, "record", lo, hi))
    feed = list(intervals(folder, "feed", lo, hi))
    check(len(record) == row["record_blocks"] and len(feed) == row["feed_blocks"], "重试次数不符")
    a, b, seq = max(record, key=lambda v: min(v[1],hi)-max(v[0],lo), default=(0,0,0))
    c, d, fseq = max((v for v in feed if v[0] < b and v[1] > a),
                     key=lambda v: min(v[1],b)-max(v[0],a), default=(0,0,0))
    summary.update(record_start_ms=ms(a), record_end_ms=ms(b), record_seq=seq or None,
                   feed_start_ms=ms(c), feed_end_ms=ms(d), feed_seq=fseq or None,
                   slow_before=bisect_left(recv,a) if a else None,
                   slow_during=count(a,b) if a else None,
                   slow_after=len(recv)-bisect_left(recv,b) if a else None,
                   slow_overlap_record=overlap(a,b) if a else None,
                   slow_recv_feed_block=count(c,d) if c else None,
                   slow_overlap_feed=overlap(c,d) if c else None)
    if a:
        check(sum(summary["slow_"+i] for i in ("before","during","after")) == len(recv), "重复计数")
    # 同一批次的 write_cpu 计量整个 WriteTable 期间用掉的线程 CPU。
    # 只有 3 级探针记录所有 write 调用 CPU 之和，也不等于单个最慢调用的 CPU。
    peak = gate = None
    best_write = best_wait = -1
    releases = [None]*k
    for i, (g, t) in enumerate(zip(read(folder/"groups.csv.gz"), read(folder/"tail.csv.gz"), strict=True)):
        check(i == int(t["batch"]), "批次编号错误")
        start, end, request, grant = (int(g[j]) for j in ("write","end","request","grant"))
        io, dt = int(t["io_start"]), int(t["io_max"])
        release = releases[i % k]
        releases[i % k] = tuple(int(t[j]) for j in ("release_begin","release_store","release_notify"))
        if not (request < hi and end > lo):
            continue
        check(not dt or start <= io < io+dt <= end, f"{name} 写入时段越界")
        covered = max(0, min(end,b)-max(start,a))
        waiting = max(0, min(grant,b)-max(request,a))
        if dt >= MS or end-start >= 5*MS or covered or waiting:
            fact = dict(name=name, batch=i, file=g["file"], rows=g["rows"], request_ms=ms(request),
                        grant_ms=ms(grant), wait_ms=(grant-request)/MS,
                        acquire_cpu_ms=int(t["acquire_cpu"])/MS, wait_calls=t["wait_calls"],
                        wait_return_ms=ms(int(t["wait_return"])), gate_batch=i-k if release else None,
                        gate_release_store_ms=ms(release[1]) if release else None,
                        gate_notify_end_ms=ms(release[2]) if release else None,
                        after_notify_ms=max(0,grant-max(request,release[2]))/MS if release else None,
                        write_start_ms=ms(start), write_end_ms=ms(end), write_ms=(end-start)/MS,
                        write_cpu_ms=int(t["write_cpu"])/MS,
                        io_count=t["nwrite"], io_sum_ms=int(t["io"])/MS,
                        io_cpu_sum_ms=int(t["io_cpu"])/MS if trial["tail_level"] >= 3 else None,
                        io_start_ms=ms(io), io_end_ms=ms(io+dt), io_max_ms=dt/MS,
                        record_wait_intersection_ms=waiting/MS, record_write_intersection_ms=covered/MS)
            output["batches"].append(fact)
            if covered > best_write and covered:
                best_write = covered
                peak = fact
            if waiting > best_wait and waiting:
                best_wait = waiting
                gate = fact
    summary.update(peak_overlap_batch=peak["batch"] if peak else None,
                   peak_wait_batch=gate["batch"] if gate else None)
    # 队满重试中间可能有短暂进展。以两级未完成数连续 5 ms 末均低于 128 为恢复观察线。
    recovered = 0
    good = 0
    begin_ms = max(0, (a-lo)//MS - 40)
    bins = 0
    blocked_receives = 0
    blocked_bins = 0
    for j, w in enumerate(read(folder/"actual_ms.csv.gz")):
        x = lo + j*MS
        check(j == int(w["ms"]) and count(x,x+MS) == int(w["over_1ms_by_recv"]),
              f"{name} 接收时窗 {j} 不符")
        bins += 1
        if not a:
            continue
        if c and c <= x and x+MS <= d:
            blocked_receives += int(w["received"])
            blocked_bins += 1
        if j < begin_ms or recovered and x >= recovered + 10*MS:
            continue
        output["ms"].append(dict(name=name, **w))
        if x >= max(b,d) and not recovered:
            good = good + 1 if max(int(w["pre_book"]),int(w["pre_add"])) < 128 else 0
            if good == 5:
                recovered = x+MS
    check(bins == trial["seconds"]*1000, "毫秒窗口缺失")
    summary.update(full_feed_bins=blocked_bins, received_full_feed_bins=blocked_receives if blocked_bins else None,
                   recovery_ms=ms(recovered), recovery_after_record_ms=(recovered-b)/MS if recovered else None)
    output["runs"].append(summary)
    if not a:
        return
    marks = [(min(lo,recv[0] if recv else lo,a),"start"), (a,"record_begin"), (b,"record_end"),
             (max(hi,recv[-1]+1 if recv else hi,d,b),"end")]
    if c:
        marks.extend([(c,"feed_begin"),(d,"feed_end")])
    if recovered:
        marks.append((recovered,"recovered"))
    if peak:
        for key in ("write_start_ms","io_start_ms","io_end_ms","write_end_ms"):
            if peak[key] is not None:
                marks.append((lo+round(peak[key]*MS),key))
    if gate:
        for key in ("request_ms","grant_ms"):
            marks.append((lo+round(gate[key]*MS),key))
    marks.sort()
    n = 0
    for (x,left),(y,right) in zip(marks,marks[1:]):
        if x == y:
            continue
        output["timeline"].append(dict(name=name, start=left, stop=right, begin_ms=ms(x), end_ms=ms(y),
                                       slow_recv=count(x,y), slow_overlap=overlap(x,y)))
        n += count(x,y)
    check(n == len(recv), "实际接收时刻分类不守恒")


def main():
    import argparse
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("out", type=Path, help="必须为新目录")
    p.add_argument("--phases", nargs="+")
    args = p.parse_args()
    output = {k: [] for k in ("runs","batches","ms","timeline")}
    for path in sorted((args.root/"trials").glob("*/trial.json")):
        trial = json.loads(path.read_text())
        if trial.get("status") != "CHECKED" or not trial.get("tail_level"):
            continue
        if args.phases and trial["phase"] not in args.phases:
            continue
        if not args.phases and trial["seconds"] < 60:
            continue
        inspect(path.parent, trial, output)
    check(output["runs"], "未发现匹配的长测")
    args.out.mkdir(parents=True, exist_ok=False)
    for key, rows in output.items():
        if not rows:
            continue
        with (args.out/(key+".csv")).open("x", encoding="utf-8-sig", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
        print(key,len(rows))


if __name__ == "__main__":
    main()
