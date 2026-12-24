"""只读筛查 Writer 历史归档，写出新的 CSV 目录，所有原始时间均以单调钟纳秒计算。

python3 -B benchmarks/writer_study/tail_history.py results/benchmarks/writer-next results/benchmarks/writer-tail/history

开写时间决定批次是否进入正式统计。跨越边界的区间保留完整时长和限定于正式窗口内的交集。
批号从 1 开始，等于 groups.csv.gz 的数据行号（不含表头，计入建簿和预热）。
计划序号窗口里的慢行情与同一时段的实际批写只能比较，不能直接配对。
"""
import argparse
import csv
import gzip
import json
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from pathlib import Path
from typing import NamedTuple

MS = 10**6
SEC = 10**9
WINDOW = 100 * MS
# 未观察到异常时仍提供带列名的空表，以便与高负载结果使用同一套分析脚本。
EMPTY_HEADERS = {
    "windows": ("name planned_ms over_1ms market_p999_us longest_wall_batch "
                "longest_wall_write_ms record_block_ms feed_block_ms"),
    "blocks": ("name queue seq failures_unclipped begin_ms end_ms clipped_ms write_ms "
               "write_ids wait_ms wait_ids after_callback_ms after_next_write_ms"),
    "batches": ("name batch file trigger rows selected flags request_ms write_start_ms "
                "gate_batch after_next_write_ms wait_ms prepare_ms posted_ms ready_gap_ms "
                "write_ms callback_ms deadline_late_ms control_batch control_wait_ms "
                "control_prepare_ms control_posted_ms control_ready_gap_ms control_write_ms "
                "control_callback_ms control_deadline_late_ms"),
}


class Batch(NamedTuple):
    file: str
    rows: int
    trigger: str
    first: int
    deadline: int
    request: int
    grant: int
    post: int
    write: int
    end: int
    callback: int


def rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def check(ok, why):
    if not ok:
        raise ValueError(why)


def read_batches(path, k):
    batches = []
    with gzip.open(path, "rt", newline="") as stream:
        reader = csv.DictReader(stream)
        for i, row in enumerate(reader):
            g = Batch(row["file"], int(row["rows"]), row["trigger"],
                      *(int(row[key]) for key in Batch._fields[3:]))
            check(0 < g.rows <= 1024 and (g.trigger == "full") == (g.rows == 1024)
                  and g.trigger in ("full", "timeout", "close")
                  and (g.trigger != "timeout" or g.first < g.deadline <= g.request)
                  and g.first <= g.request <= g.grant <= g.post <= g.write <= g.end <= g.callback
                  and (not i or (batches[-1].callback <= g.write and batches[-1].post <= g.request))
                  and (i < k or batches[i - k].callback <= g.grant), f"{path} 批次 {i+1} 校验失败")
            batches.append(g)
    return batches


def read_blocks(folder, queue, lo, hi, meta):
    blocks = []
    last = 0
    for x in rows(folder / (queue + "_blocks.csv")):
        a, b = int(x["begin"]), int(x["end"])
        check(last <= a < b, f"{folder} {queue} 重试区间有误")
        last = b
        if b > lo and a < hi:
            blocks.append((max(lo, a), min(hi, b), x["seq"], x["failures"]))
    check(len(blocks) == meta[queue + "_blocks"]
          and sum(b-a for a, b, *_ in blocks) == round(meta[queue + "_block_ms"] * MS),
          f"{folder} {queue} 重试次数或时长不符")
    return blocks


def overlaps(intervals, ends, lo, hi):
    """只对同组内有序且互不重叠的区间求交，返回原索引与交集纳秒数。"""
    j = bisect_right(ends, lo)
    while j < len(ends) and intervals[j][0] < hi:
        a, b = intervals[j][:2]
        dt = min(hi, b) - max(a, lo)
        if dt > 0:
            yield j, dt
        j += 1


def inspect(folder, output):
    meta = load(folder / "row.json")
    trial = load(folder / "trial.json")
    name = folder.name
    check(trial["status"] == "CHECKED" and trial["exits"] == [0, 0]
          and trial["name"] == meta["name"] == name, f"{name} 状态异常")
    origin = int(rows(folder / "publisher.csv")[0]["origin"])
    lo = origin + int(meta["warm"]) * SEC
    hi = lo + int(meta["seconds"]) * SEC
    k = max(1, int(meta["QN_K"]))
    batches = read_batches(folder / "groups.csv.gz", k)
    count = sum(g.rows for g in batches if g.file in ("orders", "trades", "cancels"))
    last = rows(folder / "metrics.csv")[-1]
    check(count == meta["verified"] and int(last["dropped"]) == 0
          and all(int(last[m]) == count for m in ("feed", "decoded", "book", "added")),
          f"{name} 读回行数与阶段计数不符")
    measure = {j for j, g in enumerate(batches) if lo <= g.write < hi}
    series = rows(folder / "series.csv")
    check(len(series) * WINDOW == hi-lo
          and sum(int(x["over_1ms"]) for x in series) == meta["over_1ms"], f"{name} 窗口异常")
    run = {k: meta[k] for k in ("name", "phase", "label", "rate", "seconds", "verified",
                                "all_ok", "market_p999_us", "over_1ms")}
    run.update(batches=len(measure), zoom_ms=(folder / "zoom.csv").is_file(),
               max_write_ms=max((batches[j].end-batches[j].write for j in measure), default=0) / MS,
               crossing=sum(g.write < lo < g.end or g.write < hi < g.end for g in batches))
    for cutoff in (1, 5, 20, 100):
        run[f"write_ge_{cutoff}ms"] = sum(batches[j].end-batches[j].write >= cutoff*MS for j in measure)
    # K 是包含正在写的那批在内的额度。i-K 回调后，后台还会释放表、更新计数并通知。
    # 到 i-K+1 开写时，能确定 i-K 的额度已归还。单槽没有这一观察机会。
    write = [(g.write, g.end) for g in batches]
    wait = [(g.request, g.grant) for g in batches]
    upper, lower = [], []
    for i, g in enumerate(batches):
        u = max(g.request, batches[i-k].callback) if i >= k else g.grant
        l = max(g.request, batches[i-k+1].write) if k > 1 and i >= k else g.grant
        upper.append((u, g.grant))
        lower.append((min(l, g.grant), g.grant))
    stages = dict(write=write, wait=wait, after_callback=upper, after_next_write=lower)
    ends = {s: [b for a, b in spans] for s, spans in stages.items()}

    def overlap(stage, a, b):
        return overlaps(stages[stage], ends[stage], a, b)

    for s in stages:
        run[s + "_ms"] = sum(dt for _, dt in overlap(s, lo, hi)) / MS
    check(run["after_next_write_ms"] <= run["after_callback_ms"] <= run["wait_ms"],
          f"{name} 前台等位上下界异常")

    tags = defaultdict(set)
    block_spans = {}
    for q in ("record", "feed"):
        blocks = read_blocks(folder, q, lo, hi, meta)
        block_spans[q] = (blocks, [b for a, b, *_ in blocks])
        totals = Counter()
        run[q + "_blocks"] = len(blocks)
        run[q + "_block_ms"] = sum(b-a for a, b, *_ in blocks)/MS
        for a, b, seq, failures in blocks:
            rec = dict(name=name, queue=q, seq=seq, failures_unclipped=failures,
                       begin_ms=(a-lo)/MS, end_ms=(b-lo)/MS, clipped_ms=(b-a)/MS)
            for s in stages:
                hits = list(overlap(s, a, b))
                total = sum(dt for _, dt in hits)
                totals[s] += total
                rec[s + "_ms"] = total / MS
                if s in ("wait", "write"):
                    rec[s + "_ids"] = " ".join(str(i+1) for i, _ in hits)
                    for i, _ in hits:
                        tags[i].add(q + "_" + s)
            output["blocks"].append(rec)
        for s in stages:
            run[q + "_" + s + "_ms"] = totals[s]/MS
        check(totals["after_next_write"] <= totals["after_callback"] <= totals["wait"]
              <= sum(b-a for a, b, *_ in blocks), f"{name} 队满交集错误")

    for j, w in enumerate(series):
        a = lo + j * WINDOW
        b = a + WINDOW
        check(int(w["start_ms"]) == j*100, f"{name} 非连续窗口")
        if not int(w["over_1ms"]):
            continue
        calls = [i for i, _ in overlap("write", a, b)]
        slow = max(calls, key=lambda i: batches[i].end-batches[i].write, default=None)
        record = dict(name=name, planned_ms=w["start_ms"], over_1ms=w["over_1ms"],
                      market_p999_us=w["market_p999_us"], longest_wall_batch=slow+1 if slow is not None else "",
                      longest_wall_write_ms=(batches[slow].end-batches[slow].write)/MS if slow is not None else 0)
        for q, spans in block_spans.items():
            record[q+"_block_ms"] = sum(dt for i, dt in overlaps(*spans, a, b))/MS
        output["windows"].append(record)

    def durations(i):
        g = batches[i]
        prev = batches[i-1].callback if i else 0
        return dict(wait=g.grant-g.request, prepare=g.post-g.grant, posted=g.write-g.post,
                    ready_gap=g.write-max(prev,g.post), write=g.end-g.write, callback=g.callback-g.end,
                    deadline_late=max(0,g.request-g.deadline) if g.deadline else 0)

    # 标记所有异常和跨窗影响批次。正常对照从同轮、同文件、同触发、同行数中按时间就近选。
    controls = defaultdict(list)
    for i, g in enumerate(batches):
        if g.request >= hi or g.callback < lo:
            continue
        for key, dt in durations(i).items():
            if dt >= MS:
                tags[i].add(key)
        if i in measure and i not in tags:
            controls[g.file, g.trigger, g.rows].append(i)
    unmatched = 0
    for i in sorted(tags):
        g = batches[i]
        candidates = controls[g.file, g.trigger, g.rows]
        j = bisect_left(candidates, i)
        match = min(candidates[max(0, j-1):j+1], key=lambda x: abs(batches[x].write-g.write), default=None)
        unmatched += match is None
        rec = dict(name=name, batch=i+1, file=g.file, trigger=g.trigger, rows=g.rows,
                   selected=i in measure, flags=" ".join(sorted(tags[i])),
                   request_ms=(g.request-lo)/MS, write_start_ms=(g.write-lo)/MS,
                   gate_batch=i-k+1 if i >= k else "", after_next_write_ms=(lower[i][1]-lower[i][0])/MS)
        rec.update({key+"_ms": val/MS for key,val in durations(i).items()})
        rec["control_batch"] = match+1 if match is not None else ""
        for key,val in (durations(match) if match is not None else dict.fromkeys(durations(i))).items():
            rec["control_"+key+"_ms"] = val/MS if val is not None else ""
        output["batches"].append(rec)
    run.update(flagged=len(tags), unmatched=unmatched)
    output["runs"].append(run)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("out", type=Path, help="必须为新目录")
    args = p.parse_args()
    root = args.root
    if (root/"focus.csv").is_file():
        folders = [root/"trials"/x["name"] for x in rows(root/"focus.csv")]
    else:
        folders = [f.parent for f in sorted((root/"trials").glob("*/trial.json"))
                   if load(f).get("status") == "CHECKED"]
    check(folders and len(set(folders)) == len(folders), "没有已核验的轮次，或名单重复")
    output = defaultdict(list)
    for folder in folders:
        inspect(folder, output)
    args.out.mkdir(parents=True, exist_ok=False)
    for key in ("runs", "blocks", "windows", "batches"):
        records = output[key]
        columns = records[0].keys() if key == "runs" else EMPTY_HEADERS[key].split()
        with (args.out/(key+".csv")).open("x", newline="", encoding="utf-8-sig") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            writer.writerows(records)
        print(key + ".csv", len(records))
    for field in ("batches", "verified", "write_ge_1ms", "write_ge_5ms", "write_ge_20ms", "crossing"):
        print(field, sum(x[field] for x in output["runs"]))


if __name__ == "__main__":
    main()
