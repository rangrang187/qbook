"""从批次明细复核交批时机。python3 next_deadline_audit.py "$QW_RESULTS"。

归属用前台 request 落入正式测量窗判断。每个定时成交批只作一次中心，向两侧各找
时间最接近的一批定时订单和撤单，候选允许在窗外，避免边界截断。三批截止时刻
最大值减最小值 <= 100 µs 才算同步。没有样本的百分比留空。
"""

import csv
import gzip
import json
import os
import sys
from bisect import bisect_left, bisect_right
from pathlib import Path
from statistics import median

FILES = ("orders", "cancels", "trades")
NS = 10**9


def pct(n, d):
    return round(n * 100 / d, 6) if d else ""


def read(folder, name):
    with (folder / f"{name}.csv").open() as f:
        return list(csv.DictReader(f))


def audit(folder):
    row = json.loads((folder / "row.json").read_text())
    origin = int(read(folder, "publisher")[0]["origin"])
    lo = origin + row["warm"] * NS
    hi = lo + row["seconds"] * NS
    with gzip.open(folder / "groups.csv.gz", "rt") as f:
        groups = [
            {key: value if key in ("file", "trigger") else int(value) for key, value in group.items()}
            for group in csv.DictReader(f)
        ]
    selected = [i for i, g in enumerate(groups) if lo <= g["request"] < hi]
    timer = [i for i in selected if groups[i]["trigger"] == "timeout"]
    if len(timer) != row["timeout_calls"]:
        raise ValueError(f"{folder} 计时窗口不符")
    requests = [g["request"] for g in groups]
    if any(b < a["post"] for a, b in zip(groups, requests[1:])):
        raise ValueError(f"{folder} 交接顺序错误")
    times = {f: [] for f in FILES}
    following = {}
    last = {}
    for i, g in enumerate(groups):
        f = g["file"]
        if f in last:
            following[last[f]] = i
        last[f] = i
        if g["trigger"] == "timeout":
            times[f].append((g["deadline"], i))
    if any(v != sorted(v) for v in times.values()):
        raise ValueError(f"{folder} 同文件的截止时间乱序")

    def closest(file, deadline):
        x = times[file]
        n = bisect_left(x, (deadline,))
        if x:
            return min(x[max(n - 1, 0) : n + 1], key=lambda pair: abs(pair[0] - deadline))[1]
        return None

    # 各计数的分母明确区分。near_* 按定时交批次数，triple_* 按定时成交批次数。
    near10 = near100 = expired_in_wait = due_before_prev_post = 0
    anchor = overlap10 = overlap100 = 0
    next_available = next_near10 = next_near100 = 0
    triple_gaps = []
    for i in timer:
        g = groups[i]
        deadline = g["deadline"]
        nearby = [closest(f, deadline) for f in FILES if f != g["file"]]
        peers = [j for j in nearby if j is not None]
        gaps = [abs(groups[j]["deadline"] - deadline) for j in peers]
        if gaps:
            near10 += min(gaps) <= 10_000
            near100 += min(gaps) <= 100_000
        j = bisect_right(requests, deadline) - 1
        if 0 <= j < i and groups[j]["file"] != g["file"]:
            expired_in_wait += deadline < groups[j]["grant"]
        if i and groups[i - 1]["file"] != g["file"] and deadline < groups[i - 1]["post"]:
            due_before_prev_post += 1
        if g["file"] != "trades":
            continue
        anchor += 1
        if len(peers) != 2:
            continue
        ids = [i, *peers]
        deadlines = [groups[k]["deadline"] for k in ids]
        gap = max(deadlines) - min(deadlines)
        overlap10 += gap <= 10_000
        if gap > 100_000:
            continue
        overlap100 += 1
        triple_gaps.append(gap)
        if all(k in following for k in ids):
            # 如果前台等到三个文件都交出才继续消费，下一次首行会再次挤到一起。
            starts = [groups[following[k]]["first"] for k in ids]
            next_available += 1
            if min(starts) >= groups[max(ids)]["post"]:
                next_near10 += max(starts) - min(starts) <= 10_000
                next_near100 += max(starts) - min(starts) <= 100_000

    # 第 i 批申请额度，最晚要等第 i-K 批释放。分别与该前序批开写前、写入中、
    # 写完后三个区间求交。K>1 时，开写前可能还有更早的批正在写。
    k = max(1, int(row["QN_K"]))
    blocked = prewrite = writing = postwrite = 0
    for i, g in enumerate(groups):
        start, end = max(g["request"], lo), min(g["grant"], hi)
        if end <= start:
            continue
        if i < k:
            raise ValueError(f"{folder} 缺少前序批次")
        prev = groups[i - k]
        blocked += end - start
        prewrite += max(min(end, prev["write"]) - start, 0)
        writing += max(min(end, prev["end"]) - max(start, prev["write"]), 0)
        postwrite += max(end - max(start, prev["end"]), 0)
    if (
        blocked != prewrite + writing + postwrite
        or abs(blocked * 100 / (hi - lo) - row["drain_pct"]) > 1e-6
        or abs(writing * 100 / (hi - lo) - row["full_overlap_pct"]) > 1e-6
    ):
        raise ValueError(f"{folder} 等位分解不符")
    win = max(read(folder, "series"), key=lambda w: float(w["blocked_ms"]))
    max_wait = max(selected, key=lambda j: groups[j]["grant"] - groups[j]["request"])
    prev = groups[max_wait - k]
    return dict(
        name=row["name"],
        phase=row["phase"],
        label=row["label"],
        index=row["index"],
        rate=row["rate"],
        all_ok=row["all_ok"],
        timer_batches=len(timer),
        near_10us=near10,
        near_100us=near100,
        near_100us_pct=pct(near100, len(timer)),
        deadline_inside_other_grant_wait=expired_in_wait,
        due_before_prev_post=due_before_prev_post,
        trade_anchors=anchor,
        triple_10us=overlap10,
        triple_100us=overlap100,
        triple_100us_pct=pct(overlap100, anchor),
        triple_median_gap_us=median(triple_gaps) / 1000 if triple_gaps else "",
        triples_with_next=next_available,
        next_first_after_all_posts_10us=next_near10,
        next_first_after_all_posts_100us=next_near100,
        next_first_after_all_posts_10us_pct=pct(next_near10, next_available),
        blocked_ms=blocked / 1e6,
        before_write_ms=prewrite / 1e6,
        in_write_ms=writing / 1e6,
        after_write_ms=postwrite / 1e6,
        in_write_pct_of_blocked=pct(writing, blocked),
        wall_blocked_pct=row["drain_pct"],
        wall_writing_pct=row["write_pct"],
        worst_request_offset_ms=(groups[max_wait]["request"] - lo) / 1e6,
        worst_grant_wait_us=(groups[max_wait]["grant"] - groups[max_wait]["request"]) / 1000,
        preceding_post_to_write_us=(prev["write"] - prev["post"]) / 1000,
        preceding_write_us=(prev["end"] - prev["write"]) / 1000,
        worst_blocked_window_ms=win["start_ms"],
        worst_window_blocked_ms=win["blocked_ms"],
        worst_window_market_p99_us=win["market_p99_us"],
        worst_window_writer_p99_us=win["writer_p99_us"],
        sender_late_max_us=row["late_max_us"],
        record_blocks=row["record_blocks"],
        writer_p99_us=row["writer_p99_us"],
        writer_p999_us=row["writer_p999_us"],
        market_p999_us=row["market_p999_us"],
        batch_p999_us=row["batch_p999_us"],
    )


def main(root):
    data = [
        audit(p.parent)
        for p in sorted((root / "trials").glob("*/row.json"))
        if p.parent.name.split("-")[0] in ("timer", "sync", "mechanism", "normal")
    ]
    if not data:
        raise ValueError("还没有 timer 或 sync 轮次")
    checks = root / "checks"
    checks.mkdir(exist_ok=True)
    with (checks / "deadline_audit.csv").open("w", newline="") as f:
        out = csv.DictWriter(f, fieldnames=data[0])
        out.writeheader()
        out.writerows(data)
    for label in sorted({x["label"] for x in data}):
        part = [v for v in data if v["label"] == label]

        def total(key):
            return sum(v[key] for v in part)

        print(
            label,
            f"n={len(part)}",
            f"near={total('near_100us')}/{total('timer_batches')}",
            f"triple={total('triple_100us')}/{total('trade_anchors')}",
            f"next10={total('next_first_after_all_posts_10us')}/{total('triples_with_next')}",
            f"overlap={pct(total('in_write_ms'), total('blocked_ms'))}",
        )


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else os.environ["QW_RESULTS"]))
