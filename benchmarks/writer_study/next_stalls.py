"""读回已归档的队满重试与批次时间，按单调时钟求交，绝不把墙钟当作 CPU 时间。

三个视角分别看同一段 Book 重试时间，视角之间不可相加。
    front 等位、提交准备和其余时间
    gate  前台等位中，与释放当前额度的那一批 i-K 的各阶段重合
    bg    所有重试期间，任意后台批次的互斥状态
post 在实际发布之前，callback 在真正归还额度之前。停等可能包含睡眠、调度或
线程间交接，没有调度事件，不能由这些数值直接还原 off-CPU 时间。
"""

import csv
import gzip
from bisect import bisect_right
from pathlib import Path

MS = 10**6
SEC = 10**9


def check(ok, detail):
    if not ok:
        raise ValueError(detail)


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        return list(csv.DictReader(source))


def intervals_empty():
    # 元素为 [start, end)，各桶内部有序且不相交。
    return {
        key: ([], [])
        for key in (
            "front_wait",
            "front_prepare",
            "gate_initial",
            "gate_before_write",
            "gate_write",
            "gate_to_callback",
            "gate_after_callback",
            "bg_ready_gap",
            "bg_write",
            "bg_to_callback",
        )
    }


def intervals(directory, k):
    schedule = intervals_empty()

    def add(key, start, end):
        if start >= end:
            return
        begins, ends = schedule[key]
        check(not ends or ends[-1] <= start, f"{directory} 重叠 {key}")
        begins.append(start)
        ends.append(end)

    history = []
    prev_post = last_released = 0
    with gzip.open(directory / "groups.csv.gz", "rt", newline="") as f:
        for row in csv.DictReader(f):
            request, grant, post, write, end, done = (
                int(row[field]) for field in ("request", "grant", "post", "write", "end", "callback")
            )
            last = history[-1][2] if history else 0
            check(
                prev_post <= request <= grant <= post <= write <= end <= done and last <= write,
                f"{directory} 交接倒序",
            )
            add("front_wait", request, grant)
            add("front_prepare", grant, post)
            # 只有在前批已回调、本批已打 post 探针后才计算空档，排除前批仍在写的时间。
            add("bg_ready_gap", max(last, post), write)
            add("bg_write", write, end)
            add("bg_to_callback", end, done)
            if len(history) >= k:
                start, stop, callback = history[-k]
                # 由于上次获批时更老的那一批已回调，当前等位不会把更老的写入误作空档。
                check(last_released <= request and callback <= grant, f"{directory} 额度提前归还")
                add("gate_before_write", request, start)
                add("gate_write", max(request, start), stop)
                add("gate_to_callback", max(request, stop), callback)
                add("gate_after_callback", max(request, callback), grant)
                last_released = callback
            else:
                # 启动的前 K 批没有更老的依赖，正式窗口中不会出现这种重试。
                add("gate_initial", request, grant)
            prev_post = post
            history.append((write, end, done))
            if len(history) > k:
                history.pop(0)
    return schedule


def coverage(pair, lo, hi):
    begins, ends = pair
    i = bisect_right(ends, lo)
    overlap = 0
    while i < len(ends) and begins[i] < hi:
        overlap += min(hi, ends[i]) - max(lo, begins[i])
        i += 1
    return overlap


def analyze(root, m):
    directory = root / "trials" / m["name"]
    origin = int(read(directory / "publisher.csv")[0]["origin"])
    a = origin + int(m["warm"]) * SEC
    b = a + int(m["seconds"]) * SEC
    blocks = []
    previous = 0
    for r in read(directory / "record_blocks.csv"):
        begin, end = int(r["begin"]), int(r["end"])
        check(previous <= begin < end, f"{directory} 重试倒序")
        previous = end
        lo, hi = max(a, begin), min(b, end)
        if lo < hi:
            blocks.append((lo, hi, begin, end, int(r["seq"]), int(r["failures"])))
    check(len(blocks) == int(m["record_blocks"]), f"{directory} 重试段数不符")
    k = max(1, int(m["QN_K"]))
    # 队列从未阻塞则返回相同列的零值，无需读批次表。
    schedule = intervals(directory, k) if blocks else intervals_empty()

    def split(lo, hi):
        measure = {key: coverage(pair, lo, hi) for key, pair in schedule.items()}
        measure["front_other"] = hi - lo - measure["front_wait"] - measure["front_prepare"]
        measure["bg_unposted"] = (
            hi - lo - sum(v for key, v in measure.items() if key.startswith("bg_"))
        )
        gate = sum(v for key, v in measure.items() if key.startswith("gate_"))
        check(min(measure.values()) >= 0 and gate == measure["front_wait"], f"{directory} 交集校验")
        return measure

    peak = max(blocks, key=lambda x: x[1] - x[0], default=(0, 0, 0, 0, 0, 0))
    lo, hi, _, _, seq, failures = peak
    total = sum(y - x for x, y, *_ in blocks)
    check(total == round(float(m["record_block_ms"]) * MS), f"{directory} 时长不符")
    result = dict(
        name=m["name"],
        phase=m["phase"],
        label=m["label"],
        rate=m["rate"],
        seconds=m["seconds"],
        record_blocks=len(blocks),
        record_block_ms=total / MS,
        clipped_blocks=sum(x != p or y != q for x, y, p, q, *_ in blocks),
        first_begin_ms=(blocks[0][2] - a) / MS if blocks else None,
        longest_ms=(hi - lo) / MS,
        longest_begin_ms=(lo - a) / MS if blocks else None,
        longest_end_ms=(hi - a) / MS if blocks else None,
        longest_seq=seq if blocks else None,
        longest_unclipped_failures=failures,
        cpu_wait="N/A",
    )
    metrics = [split(x, y) for x, y, *_ in blocks]
    for key, value in split(lo, hi).items():
        result["sum_" + key + "_ms"] = sum(part[key] for part in metrics) / MS
        result["longest_" + key + "_ms"] = value / MS
    return result


def run(root, data):
    root = Path(root)
    records = [analyze(root, m) for m in data]
    check(bool(records), "无已完成轮次")
    with (root / "stalls.csv").open("w", newline="", encoding="utf-8-sig") as f:
        out = csv.DictWriter(f, fieldnames=list(records[0]))
        out.writeheader()
        out.writerows(records)
    return records
