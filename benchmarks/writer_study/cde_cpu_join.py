"""C/D/E 离线诊断。运行 python3 -B benchmarks/writer_study/cde_cpu_join.py。

在 $QW_RESULTS/cpu/ 下合并 threads、stat、coverage，生成 joined.csv。
每轮分别列出抽中的慢行情并集、≥100μs、全体最慢千分之一（并列按顺序）。
clean_top 排除接收至更新与 Record Queue 满载重试或快照时段重叠的整条样本。
market 为接收到更新，queue 为成功入队返回到出队的非负等待下界。
*_samples_pct 是样本中碰到调出/抢占的比例。*_exposure_pct 为相交时长之和 /
全部样本该段时长之和，多条行情可能同时等待；仅 *_unique_ms 将同一时段合并一次。
没有跨过窗口边界的调度数据时不外推，单列排除数。所见调出不直接证明是哪个线程抢占。
"""
import argparse
from bisect import bisect_right
import csv
import gzip
import json
import os
from pathlib import Path

NA = "N/A"
KEYS = ("recv", "enq0", "enq1", "pop", "before", "book")


def rows(path):
    op = gzip.open if path.suffix == ".gz" else open
    with op(path, "rt", encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


def save(path, records):
    if not records:
        return
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)


def ratio(num, den):
    return 100 * num / den if den else NA


class Calendar:
    """对已核验且互不重叠的调出区间做前缀和，避免长阻塞时反复遍历。"""
    def __init__(self, spans):
        self.begins, self.ends, self.prefix = [], [], [0]
        for a, b in spans:
            if a >= b or (self.ends and a < self.ends[-1]):
                raise ValueError("调出时间倒序或区间重叠")
            self.begins.append(a)
            self.ends.append(b)
            self.prefix.append(self.prefix[-1]+b-a)

    def to(self, t):
        i = bisect_right(self.ends, t)
        return self.prefix[i] + (max(t-self.begins[i], 0) if i < len(self.ends) else 0)

    def stats(self, name, spans, valid):
        samples = exposed = duration = unique = half = 0
        last = 0
        for a, b in spans:
            overlap = self.to(b) - self.to(a)
            if not 0 <= overlap <= b-a:
                raise ValueError("不合法的调度交集")
            duration += b-a
            samples += overlap > 0
            exposed += overlap
            half += overlap > 0 and 2*overlap >= b-a
            if b > last:
                unique += self.to(b) - self.to(max(a, last))
                last = b
        vals = dict(samples=samples, samples_pct=ratio(samples, len(spans)),
                    at_least_half_pct=ratio(half, len(spans)),
                    exposure_pct=ratio(exposed, duration), unique_ms=unique / 1e6)
        return {name+"_"+k: v if valid else NA for k, v in vals.items()}


def join(p, trial, meta, row, base):
    start, end = meta["start"], meta["end"]
    source = trial/"stage_tail.csv.gz"
    valid = meta["perf_status"] == "ok" and (p/"switch.csv.gz").is_file()
    raw, preempt = [], []
    if valid:
        for x in rows(p/"switch.csv.gz"):
            if x["role"] != "book":
                continue
            a, b = int(x["begin_ns"]), int(x["end_ns"])
            if not (start <= a < b <= end and int(x["tid"]) == meta["tids"]["book"]):
                raise ValueError("调出记录不属于本轮 Book 正式窗口")
            raw.append((a,b))
            if int(x["preempt"]):
                preempt.append((a,b))
    clocks = {"off": Calendar(raw), "preempt": Calendar(preempt)}
    p999 = round(row["market_p999_us"]*1000)
    sets = {"union": [], "ge100us": [], "top0.1pct": [], "clean_top": []}
    # 快照处理可能包含其自身的队满重试，合并区间后判定重叠。
    mask = []
    for a, b in sorted((int(x["begin"]), int(x["end"]))
                       for filename in ("record_blocks.csv", "snapshots.csv")
                       for x in rows(trial/filename)):
        if mask and a <= mask[-1][1]:
            mask[-1] = (mask[-1][0], max(b, mask[-1][1]))
        elif b > a:
            mask.append((a, b))
    busy = Calendar(mask)
    excluded = dict.fromkeys(sets, 0)
    last = 0
    for x in rows(source):
        seq = int(x["seq"])
        t2, lo, hi, pop, before, book = (int(x[k]) for k in KEYS)
        if not (seq > last and t2 <= lo <= hi and lo <= pop <= before <= book):
            raise ValueError("抽样顺序或时间边界有误")
        last = seq
        delay = book-t2
        top = bool(int(x["top"]))
        if (delay > p999 and not top) or (delay < p999 and top):
            raise ValueError("top 与全体行情分位点不符")
        flags = {"union": True, "ge100us": delay >= 100000, "top0.1pct": top,
                 "clean_top": top and busy.to(book) == busy.to(t2)}
        for k, keep in flags.items():
            if not keep:
                continue
            if t2 < start or book > end:
                excluded[k] += 1
            else:
                sets[k].append((t2, book, min(pop, hi), pop))
    for k, samples in sets.items():
        rec = dict(**base, group=k, p999_us=p999/1000, n=len(samples), outside=excluded[k],
                   queue_zero_lower_bound=sum(a==b for _,_,a,b in samples))
        for label, spans in (("market", [(a,b) for a,b,_,_ in samples]),
                             ("queue", [(a,b) for _,_,a,b in samples])):
            spans.sort()
            for typ, cal in clocks.items():
                rec.update(cal.stats(f"{label}_{typ}", spans, valid))
        yield rec


def aggregate(root):
    cpu = root/"cpu"
    out = {k: [] for k in ("threads", "stat", "coverage", "joined")}
    for source in sorted(cpu.glob("*/meta.json")):
        p = source.parent
        d = root/"trials"/p.name
        meta = json.loads(source.read_text())
        if meta["status"] != "ok" or not (d/"cde.json").exists():
            print("跳过不完整轮次", p.name)
            continue
        info = json.loads((d/"cde.json").read_text())
        row = json.loads((d/"row.json").read_text())
        if not (p.name == row["name"] == meta["name"]
                and meta["origin"] == int(next(rows(d/"publisher.csv"))["origin"])
                and meta["mode"] == info["mode"] and meta["profile"] == info["profile"]
                and meta["seconds"] == row["seconds"] and meta["warm"] == row["warm"]):
            raise ValueError(f"{p} 时基或实验标识不符")
        base = dict(name=p.name, arm=info["arm"], mode=info["mode"], profile=info["profile"],
                    perf_status=meta["perf_status"], all_ok=row["all_ok"])
        for kind in ("threads", "stat", "coverage"):
            path = p/(kind+".csv")
            if not path.exists():
                continue
            for x in rows(path):
                if int(x["tid"]) != meta["tids"][x["role"]]:
                    raise ValueError("TID 不一致")
                rec = dict(**base, **x)
                if kind == "stat":
                    # 分母为正式窗口墙钟下真实处理数，计数器实际边界误差另见 coverage。
                    metric = {"book":"book", "feed":"received","writer":"added","bg":"written"}[x["role"]]
                    count = round(row[metric+"_s"]*row["seconds"])
                    rec.update(denominator=metric, completed=count)
                    for event in ("cycles","instructions","mem_load_retired.l1_miss","mem_load_retired.l2_miss"):
                        rec[event+"_each"] = (float(x[event])/count if count and x[event]!=NA
                                               and int(x["within_5ms"]) else NA)
                out[kind].append(rec)
        if info["profile"] == "switch":
            out["joined"].extend(join(p,d,meta,row,base))
    for k, data in out.items():
        save(cpu/(k+".csv"),data)
        print(k, len(data))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", type=Path, default=os.environ.get("QW_RESULTS"))
    opts = parser.parse_args()
    if not opts.root:
        parser.error("指定 QW_RESULTS 或已归档结果路径")
    aggregate(opts.root)
