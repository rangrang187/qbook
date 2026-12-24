"""对逐条接收至订单簿更新超过 1 ms 的行情做区间核查。仅离线读取归档。

python3 -B benchmarks/writer_study/tail_event_audit.py results/benchmarks/writer-tail results/benchmarks/writer-tail/event_audit

只使用正式计划序号中的慢行情，实际耗时完整保留至订单簿更新，含跨测量边界者。
四个标志依次为 RecordQueue 满重试、FeedQueue 满重试、快照、>=50 µs 的 Apply。
一条慢行情只有一个掩码。各项交集可以重叠（如快照内也可能等 RecordQueue），不可相加。
重合只表示在同一段时间内观测到该工作，不能推导因果或 CPU 占用。
before_1ms 只看接收前 1 ms 内已经结束的操作，作为积压延续的线索。这个窗口不构成归因。
"""
import argparse
import csv
import gzip
import json
from bisect import bisect_right
from collections import Counter
from pathlib import Path

MS = 1_000_000
KINDS = ("record", "feed", "snapshot", "apply")


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


class Timeline:
    """每一类工作由单个线程顺序执行。用前缀时长求 [recv, book) 内总交集。"""

    def __init__(self):
        self.begin = []
        self.end = []
        self.prefix = [0]

    def push(self, a, b):
        check(a < b and (not self.end or self.end[-1] <= a), "同类工作区间无效或重叠")
        self.begin.append(a)
        self.end.append(b)
        self.prefix.append(self.prefix[-1] + b - a)

    def until(self, t):
        i = bisect_right(self.end, t)
        value = self.prefix[i]
        if i < len(self.begin) and self.begin[i] < t:
            value += t - self.begin[i]
        return value

    def before(self, t):
        i = bisect_right(self.end, t)
        return i > 0 and self.end[i-1] > t-MS


def work(folder):
    spans = {key: Timeline() for key in KINDS}
    feed_seq = set()
    for queue in ("record", "feed"):
        for x in read(folder / (queue + "_blocks.csv")):
            check(x["queue"].lower() == queue + "queue" and int(x["failures"]) > 0,
                  f"{folder} 队列重试记录异常")
            spans[queue].push(int(x["begin"]), int(x["end"]))
            if queue == "feed":
                feed_seq.add(int(x["seq"]))
    for x in read(folder/"book_work.csv"):
        kind = {"1": "apply", "2": "snapshot"}[x["kind"]]
        a, b = int(x["begin"]), int(x["end"])
        check(kind == "snapshot" or b-a >= 50_000, f"{folder} Apply 阈值错误")
        spans[kind].push(a, b)
    return spans, feed_seq


def flags(mask):
    return {key: (mask >> i) & 1 for i, key in enumerate(KINDS)}


def inspect(folder, trial):
    meta = load(folder/"row.json")
    check(folder.name == trial["name"] == meta["name"] and trial["exits"] == [0, 0],
          f"{folder} 轮次身份或退出码错误")
    start = 100001 + trial["warm"] * trial["rate"]
    stop = start + meta["n"]
    spans, feed_seq = work(folder)
    apply_ends = set(spans["apply"].end)
    counts, half, before, examples = Counter(), Counter(), Counter(), {}
    previous = (0, 0, 0, 0)
    same_apply = same_feed = 0
    with gzip.open(folder/"slow.csv.gz", "rt", newline="") as f:
        stream = csv.reader(f)
        check(next(stream) == ["seq", "recv_ns", "book_ns", "add_ns"], "慢行情列名错误")
        for row in stream:
            seq, recv, book, add = map(int, row)
            dt = book-recv
            check(start <= seq < stop and seq > previous[0] and dt > MS and book <= add
                  and recv >= previous[1] and book >= previous[2] and add >= previous[3],
                  f"{folder} 序号、时长或顺序异常 {seq}")
            previous = (seq, recv, book, add)
            mask = prior = 0
            overlaps = []
            for i, (key, span) in enumerate(spans.items()):
                overlap = span.until(book) - span.until(recv)
                overlaps.append(overlap)
                if overlap:
                    mask |= 1 << i
                    half[key] += int(overlap * 2 >= dt)
                if span.before(recv):
                    prior |= 1 << i
            counts[mask] += 1
            if not mask and prior:
                before["any"] += 1
                for key, hit in flags(prior).items():
                    before[key] += hit
            # Apply 结束时间与这一条行情的 book 时间戳采自同一次读钟。
            # Feed 队列重试也可能属于后来的行情，另按精确序号核对。
            same_apply += int(book in apply_ends)
            same_feed += int(seq in feed_seq)
            if mask not in examples or dt > examples[mask]["latency_ns"]:
                examples[mask] = dict(name=folder.name, mask=mask, seq=seq, recv_ns=recv,
                                      book_ns=book, add_ns=add, latency_ns=dt, before_1ms_mask=prior,
                                      own_apply=int(book in apply_ends), own_feed_retry=int(seq in feed_seq),
                                      **{k+"_ns": v for k, v in zip(KINDS, overlaps)})
    total = sum(counts.values())
    check(total == meta["over_1ms"], f"{folder} 慢行情条数不符")
    summary = dict(name=folder.name, phase=meta["phase"], arm=trial.get("arm", ""),
                   label=meta["label"], level=trial.get("tail_level", ""),
                   all_ok=meta["all_ok"], n=meta["n"], slow=total, no_overlap=counts[0],
                   no_record_snapshot_apply=counts[0]+counts[2],
                   no_overlap_with_prior_1ms=before["any"], own_slow_apply=same_apply,
                   own_feed_retry=same_feed)
    masks = [dict(name=folder.name, mask=m, **flags(m), slow=counts[m]) for m in range(16)]
    for k in KINDS:
        summary[k] = sum(x["slow"] for x in masks if x[k])
        summary[k+"_ge_half"] = half[k]
        summary["no_overlap_prior_1ms_"+k] = before[k]
        check(summary[k] >= half[k], f"{folder} 重合统计有误")
    check(sum(x["slow"] for x in masks) == total and summary["apply"] >= same_apply,
          f"{folder} 互斥计数有误")
    return summary, masks, list(examples.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path, help="必须为新目录")
    parser.add_argument("--phases", nargs="+", help="只检查指定 phase，默认检查全部")
    args = parser.parse_args()
    runs, masks, examples = [], [], []
    for path in sorted((args.root/"trials").glob("*/trial.json")):
        trial = load(path)
        if trial.get("status") != "CHECKED" or (args.phases and trial["phase"] not in args.phases):
            continue
        folder = path.parent
        if not (folder/"book_work.csv").exists() and not int(trial.get("tail_level", 0)):
            continue
        summary, cells, cases = inspect(folder, trial)
        runs.append(summary)
        masks.extend(cells)
        examples.extend(cases)
    check(runs, "没有带 Book 探针且已核验的轮次")
    args.out.mkdir(parents=True, exist_ok=False)
    for key, data in (("runs", runs), ("masks", masks), ("examples", examples)):
        with (args.out/(key+".csv")).open("x", newline="", encoding="utf-8-sig") as stream:
            columns = (list(data[0]) if data else
                       "name mask seq recv_ns book_ns add_ns latency_ns before_1ms_mask own_apply "
                       "own_feed_retry record_ns feed_ns snapshot_ns apply_ns".split())
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            writer.writerows(data)
    print("runs", len(runs), "slow", sum(x["slow"] for x in runs),
          "no_overlap", sum(x["no_overlap"] for x in runs), "examples", len(examples))


if __name__ == "__main__":
    main()
