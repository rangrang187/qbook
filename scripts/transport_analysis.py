"""独立通信与完整服务的逐序号对照。每轮先校验，保留可重绘的紧凑结果。"""
import argparse
import csv
import json
from pathlib import Path

import numpy as np

from latency_analysis import NS, check, due, stats
from transport_cpu import summarize


def write(path, rows):
    temp = path.with_suffix(".csv.tmp")
    with temp.open("w", newline="") as f:
        out = csv.DictWriter(f, fieldnames=list(rows[0]))
        out.writeheader()
        out.writerows(rows)
    temp.replace(path)


def validate(send, recv, entry):
    check(len(send) == len(recv) and (send[:, 1] >= send[:, 0]).all()
          and (send[1:, 0] >= send[:-1, 1]).all(), "发送时间倒退")
    # 发送与接收在两个进程执行，接收可以先于 send() 返回。
    check((recv >= send[:, 0]).all() and (recv[1:] >= recv[:-1]).all(), "接收时间异常")
    if entry is not None:
        check(len(entry) == len(recv) and entry[0] > 0 and (entry <= recv).all()
              and (entry[1:] >= recv[:-1]).all(), "成功 recv 入口不在相邻接收之间")


def tail_indices(latency):
    k = max(1, len(latency) // 1000)
    # 并列时取靠前的序号，保存顺序便于追溯连续积压。
    threshold = np.partition(latency, -k)[-k]
    above = np.flatnonzero(latency > threshold)
    tied = np.flatnonzero(latency == threshold)
    return np.sort(np.r_[above, tied[:k - len(above)]])


def clusters(latency):
    """超过 100 μs 的连续序号段，返回左闭右开的下标对。"""
    mask = np.r_[False, latency > 100000, False]
    return np.flatnonzero(mask[:-1] != mask[1:]).reshape(-1, 2)


def bursts(d, row, send, recv, entry, cohort, planned, latency):
    # 同一轮的连续慢行情未必具有相同原因。截取各段开头和最长段的完整轨迹。
    blocks = clusters(latency)
    row["over100_count"] = int((latency > 100000).sum())
    row["episodes"] = len(blocks)
    row["longest"] = 0
    row["first_in_recv_pct"] = None
    if not len(blocks):
        return
    starts, ends = blocks.T
    lengths = ends - starts
    longest = lengths.argmax()
    row["longest"] = int(lengths[longest])
    j = starts + cohort.start
    if entry is not None:
        before = np.maximum(0, entry[j] - send[j, 0])
        row["first_in_recv_pct"] = float(100*np.mean(2*before < latency[starts]))
    write(d/"episodes.csv", [
        dict(first_seq=k+100001, size=lengths[i], latency_ns=latency[starts[i]],
             scheduled_ns=planned[starts[i]], send_ns=send[k,0], send_end_ns=send[k,1],
             prev_recv_ns=recv[k-1], entry_ns=None if entry is None else entry[k],
             recv_ns=recv[k], peak_ns=latency[starts[i]:ends[i]].max())
        for i,k in enumerate(j)])
    left, right = blocks[longest]
    write(d/"example.csv", [
        dict(seq=i+cohort.start+100001, offset=i-left, planned_ns=planned[i],
             send_ns=send[k,0], send_end_ns=send[k,1], prev_recv_ns=recv[k-1],
             entry_ns=None if entry is None else entry[k], recv_ns=recv[k],
             latency_ns=latency[i])
        for i in range(max(0,left-5), min(len(latency),right+5))
        for k in (cohort.start+i,)])


def analyze(d, cfg, *, record_entry=True, burst_size=None):
    phase, group, rate, rep = d.name.split("-")
    meta = json.loads((d / "trial.json").read_text())
    r, w, s, g = [meta[x] for x in ("rate", "warm", "seconds", "guard")]
    n = r * (w + s + g)
    check(meta["status"] == "CHECKED" and meta["exits"] == [0, 0]
          and meta["mode"] == ("C" if group == "full" else "cal") and r == int(rate),
          "双端未完成或身份错误")
    origin = int((d / "origin").read_text())
    with (d / "publisher.csv").open() as f:
        pub, = csv.DictReader(f)
    check(int(pub["origin"]) == origin and int(pub["sent"]) == n
          and int((d / "verified").read_text()) == n + 100000, "发送或读回数量不符")
    lo = origin + w * NS
    cohort = slice(w * r, (w + s) * r)
    burst = (cfg["burst"] if phase == "burst" else 0) if burst_size is None else burst_size
    check(0 <= burst <= r, "突发大小与速率不符")
    row = dict(trial=d.name, phase=phase, group=group, rep=int(rep), rate=r, burst=burst,
               status="OK", n=r*s, verified=n+100000)

    def array(key, width=1):
        a = np.memmap(d / (key + ".bin"), dtype="<i8", mode="r")
        check(len(a) == n*width, key + " 长度错误")
        return a if width == 1 else a.reshape(n, width)

    send, recv = array("send", 2), array("t2")
    entry = None if phase == "control" or not record_entry else array("enter")
    validate(send, recv, entry)
    sent = send[cohort, 0]
    planned = origin + due(np.arange(cohort.start, cohort.stop), r, burst)
    late = sent - planned
    call = send[cohort, 1] - sent
    latency = recv[cohort] - sent
    check(late.min() >= 0, "发送早于计划")
    if np.median(late[-r:]) - np.median(late[:r]) > 1e6:
        row["status"] = "LATE"
    counts = {}
    for key, values in [("sent", send[:, 1]), ("received", recv)]:
        per = np.diff(np.searchsorted(values, lo + np.arange(s+1)*NS))
        counts[key] = per.tolist()
        row[key+"_s"] = float(per.mean())
        if abs(per.mean()-r) > max(1, r*.01) or (key == "sent" and
                                                np.max(abs(per-r)) > max(1, r*.01)):
            row["status"] = "OFF_TARGET"

    dist = {"transport": stats(latency), "late": stats(late), "call": stats(call),
            "scheduled": stats(recv[cohort] - planned)}
    if group == "full":
        with (d / "metrics.csv").open() as f:
            final = list(csv.DictReader(f))[-1]
        check(int(final["dropped"]) == 0 and
              all(int(final[k]) == n + 100000 for k in ("feed","decoded","book","added")),
              "完整服务计数异常")
        book = array("t10")
        added = array("add") & ((1 << 62) - 1)
        check((book >= recv).all() and (added >= book).all()
              and (book[1:] >= book[:-1]).all() and (added[1:] >= added[:-1]).all(),
              "服务时序异常")
        dist["market"] = stats(book[cohort] - recv[cohort])
        dist["send_book"] = stats(book[cohort] - sent)
    row.update({key+"_us": x for key, x in dist["transport"].items() if key != "n"})
    for key in ("late","call","scheduled","market","send_book"):
        for pct in ("99","999"):
            row[key+pct+"_us"] = dist.get(key, {}).get("p"+pct)
    row.update(summarize(d, lo, lo+s*NS))
    row["over100_pct"] = float(100*np.mean(latency > 100000))
    row["tail_before_pct"] = None
    bursts(d, row, send, recv, entry, cohort, planned, latency)
    ix = tail_indices(latency)
    raw = cohort.start + ix
    before = None
    if entry is not None:
        before = np.maximum(0, entry[raw]-sent[ix])
        if latency[ix].sum():
            row["tail_before_pct"] = 100*float(before.sum())/int(latency[ix].sum())
    write(d/"slow.csv", [dict(seq=int(j)+100001, planned_ns=planned[i], send_ns=sent[i],
                               send_end_ns=send[j, 1], prev_recv_ns=recv[j-1],
                               recv_entry_ns=None if entry is None else entry[j],
                               recv_end_ns=recv[j], latency_ns=latency[i],
                               before_ns=None if before is None else before[k])
                          for k,(i,j) in enumerate(zip(ix,raw))])
    windows = []
    check(r%10 == 0 and (not burst or (r//10)%burst == 0), "不能等分为计划 100ms 窗")
    for i, block in enumerate(latency.reshape(s*10, -1)):
        z = stats(block)
        windows.append(dict(trial=d.name,index=i,p99_us=z["p99"],p999_us=z["p999"],
                            max_us=z["max"],over100=int((block>100000).sum())))
    return dict(row=row, windows=windows, stats=dist, counts=counts)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("--partial", action="store_true", help="初看时仅跳过仍在运行的轮次")
    p.add_argument("--refresh", action="store_true", help="从完整的原始时间戳重新分析")
    a = p.parse_args()
    rows, windows = [], []
    envs = [json.loads(path.read_text()) for path in a.root.glob("*-environment.json")]
    check(envs and all(e == envs[0] for e in envs), "各阶段环境或二进制不一致")
    cfg = envs[0]["config"]
    check(cfg["tail_fraction"] == .001 and cfg["threshold_us"] == 100, "图表统计阈值不符")
    for path in sorted(a.root.glob("*/trial.json")):
        d = path.parent
        if a.partial and json.loads(path.read_text())["status"] == "RUNNING":
            continue
        cache = d/"summary.json"
        if cache.exists() and not a.refresh:
            result = json.loads(cache.read_text())
        else:
            result = analyze(d, cfg)
            tmp = cache.with_suffix(".tmp")
            tmp.write_text(json.dumps(result, allow_nan=False))
            tmp.replace(cache)
        z = result["row"]
        check(z["trial"] == d.name and json.loads(path.read_text())["status"] == "CHECKED",
              "缓存身份或状态不符")
        print(d.name, z["status"], z["p50_us"], z["p99_us"], z["p999_us"],
              z["max_us"], z["tail_before_pct"], flush=True)
        rows.append(z)
        windows.extend(result["windows"])
    check(rows, "无有效测量")
    write(a.root/"trials.csv", rows)
    write(a.root/"windows.csv", windows)


if __name__ == "__main__":
    main()
