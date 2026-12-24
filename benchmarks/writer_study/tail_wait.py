"""离线核对真实文件与 memfd 对照。运行 python3 tail_wait.py <结果目录>，可重复重绘。

正式窗口按 WriteTable 开始时间选批。io_* 仅指每批最长一次 write()，
nio 和 all_* 指整批。D 和 wchan 是先后读到的瞬时状态，不能把采样跨度
直接当成阻塞时长。调度计数的覆盖区间含两端采样，记账也可能延后。
设备读数是虚拟机可见的同机全局增量，每扇区按 512 字节换算，无法归因到某个进程。
write_ms 在设备表中是请求耗时累计，可大于窗口长度，inflight 仅是瞬时值。
"""
import argparse
import csv
import json
import sys
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from pathlib import Path

from tail_sched import MS, SEC, records, require

NA = "N/A"
LONG = ("label batch0 batch1 kind write_start_ms write_ms cpu_ms nio all_bytes all_io_ms "
        "all_io_cpu_ms io_start_ms io_ms io_end_ms bg_D wchan record_ms record_first_ms "
        "feed_first_ms inner_devices inner_mib touch_mib bg_cpu_touch_ms bg_runq_touch_ms "
        "name wchan_n wchan_top")
DISK = "device begin_ms end_ms ops mib write_ms io_ms weighted inflight"
SYSTEM = "sys_ms dirty_mib writeback_mib io_some_us"
FIELDS = {
    "summary": ("label sha level checked batches write_max_ms io_max_ms io_ge_1ms io_ge_20ms "
                "bg_D D_outside_max_io known_waits record_blocks over1 market_p999_us "
                "max_device_mib copy_ms name"),
    "long_writes": LONG,
    "focus": LONG,
    "focus_wait": ("batch0 sweep stat_ms state wchan wchan_ms wchan_end_ms bg_cpu_ns "
                   "runq_ns runs label name stat_end_ms in_io"),
    "focus_device": "batch0 " + DISK + " " + SYSTEM + " label name inside_io",
    "focus_system": "batch0 " + SYSTEM + " label name sys_begin_ms",
    "device_counterexamples": "label " + DISK + " max_write_ms D record_overlap_ms name",
}


def optional(path):
    if path.is_file():
        yield from records(path)


def devices(path, lo, hi):
    # 遇到计数重置，跳过有歧义的增量。各设备单独计算，不叠加不同卷。
    prev, out = {}, defaultdict(list)
    for r in optional(path):
        dev = r["device"]
        a, b = int(r["begin_ns"]), int(r["end_ns"])
        cur = tuple(int(r[k]) for k in ("writes", "sectors_written", "write_ms", "io_ms", "weighted_ms"))
        if dev in prev and lo <= b < hi:
            start, old = prev[dev]
            delta = [v - u for u, v in zip(old, cur)]
            if min(delta) >= 0 and start < b:
                out[dev].append((start, b, *delta, int(r["inflight"])))
        prev[dev] = a, cur
    return out


def audit(trial, sched):
    meta = json.loads((trial/"trial.json").read_text())
    run = json.loads((sched/"sample.json").read_text())
    origin = int(next(records(trial/"publisher.csv"))["origin"])
    mode = meta["QN_STORAGE"]
    require(mode == meta["phase"] and mode in ("disk", "ram"), "介质不符")
    require(run["name"] == trial.name == meta["name"] and origin == run["origin"], "时基不符")
    require(meta["status"] == "CHECKED" and meta["exits"] == [0,0], "核验未完成")
    require(meta["tail_level"] >= 2, "未开启 write 计时")
    lo = origin + meta["warm"]*SEC
    hi = lo + meta["seconds"]*SEC
    returned = int(next(records(trial/"service.csv"))["returned"])
    require(returned >= hi, "服务提前结束")
    files = list(records(trial/"storage.csv"))
    require(len(files) == len(set(r["file"] for r in files)) == 5, "文件清单不全")
    for r in files:
        require(r["mode"] == mode and int(r["returned_ns"]) == returned and
                int(r["source_bytes"]) == int(r["output_bytes"]) == meta["storage_bytes"][r["file"]],
                "存储对照文件大小或时间不符")
        start, end = int(r["copy_begin_ns"]), int(r["copy_end_ns"])
        require(returned <= start <= end if mode == "ram" else start == end == 0,
                "拷回时间与模式不符")
    return meta, lo, hi


def analyze(trial, sched):
    meta, lo, hi = audit(trial, sched)
    stats = json.loads((trial/"row.json").read_text())
    tag = dict(label=meta["phase"] + str(meta["index"]), name=trial.name)
    def ms(t):
        return (t-lo)/MS

    def blocks(filename):
        return [(int(r["begin"]), int(r["end"])) for r in records(trial/filename)]

    record, feed = blocks("record_blocks.csv"), blocks("feed_blocks.csv")
    bg = [(int(r["sweep"]), int(r["sched_end_ns"]), int(r["end_ns"]), r["state"],
           int(r["cpu_ns"]), int(r["runq_ns"]), int(r["slices"]))
          for r in records(sched/"bg.csv.gz")]
    times = [r[1] for r in bg]
    require(times and times[0] <= lo and times[-1] >= hi and times == sorted(times),
            "后台状态未覆盖完整测量窗口")
    ds = [x for x in bg if x[3] == "D" and lo <= x[1] < hi]
    dt = [x[1] for x in ds]
    chan = {}
    # 必须匹配同一轮 stat 读取。缺失、权限不足及读到 0 均无有效等待点。
    for r in optional(sched/"kernel_wait.csv.gz"):
        if r["role"] == "bg" and r["symbol"].strip() not in ("", "0", "?", NA):
            chan[int(r["sweep"])] = (r["symbol"], int(r["wchan_begin"]), int(r["wchan_end"]),
                                     int(r["stat_begin"]), int(r["stat_end"]))
    def channel(row):
        c = chan.get(row[0])
        if c and row[3] == "D" and c[3:] == row[1:3] and row[2] <= c[1] <= c[2]:
            return c[:3]
        return "", 0, 0

    disks = devices(sched/"device.csv.gz", lo, hi)
    def disk_row(dev, z):
        a, b, n, sectors, wms, io, weighted, inflight = z
        return dict(**tag, device=dev, begin_ms=ms(a), end_ms=ms(b), ops=n, mib=sectors/2048,
                    write_ms=wms, io_ms=io, weighted=weighted, inflight=inflight)

    times_io, ends_io = [], []
    longest, events, high, outside = None, [], 0, len(ds)
    for batch, (g, t) in enumerate(zip(records(trial/"groups.csv.gz"), records(trial/"tail.csv.gz"),
                                       strict=True)):
        require(batch == int(t["batch"]), "批号错位")
        start, end = int(g["write"]), int(g["end"])
        if not lo <= start < hi:
            continue
        a, wall = int(t["io_start"]), int(t["io_max"])
        b = a + wall
        require(start <= a < b <= end and (not ends_io or ends_io[-1] <= a), "写入时序异常")
        times_io.append(a)
        ends_io.append(b)
        high = max(high, end-start)
        inside = [x for x in ds[bisect_left(dt, a):bisect_left(dt, b)] if x[2] <= b]
        outside -= len(inside)
        if not inside and wall < MS and longest and longest["io_ms"] >= wall/MS:
            continue
        hits = Counter(sym for sym, _, y in map(channel, inside) if sym and y <= b)
        event = dict(**tag, batch0=batch, batch1=batch+1, kind=g["file"], write_start_ms=ms(start),
                     write_ms=(end-start)/MS, cpu_ms=int(t["write_cpu"])/MS,
                     nio=int(t["nwrite"]), all_bytes=int(t["bytes"]), all_io_ms=int(t["io"])/MS,
                     all_io_cpu_ms=int(t["io_cpu"])/MS if meta["tail_level"] >= 3 else NA,
                     io_start_ms=ms(a), io_ms=wall/MS, io_end_ms=ms(b), bg_D=len(inside),
                     wchan=str(hits) if hits else NA, wchan_n=sum(hits.values()),
                     wchan_top=hits.most_common(1)[0][0] if hits else NA)
        if longest is None or longest["io_ms"] < event["io_ms"]:
            longest = event
        if hits or wall >= MS:
            events.append(event)
    require(longest is not None, "无写入计时")
    if longest not in events:
        events.append(longest)
    hits = Counter(sym for sym, _, _ in map(channel, ds) if sym)
    summary = dict(**tag, sha=meta["binary_sha"][:10], level=meta["tail_level"], checked=stats["verified"],
                   batches=len(times_io), write_max_ms=high/MS, io_max_ms=longest["io_ms"],
                   io_ge_1ms=sum(e["io_ms"] >= 1 for e in events),
                   io_ge_20ms=sum(e["io_ms"] >= 20 for e in events),
                   bg_D=len(ds), D_outside_max_io=outside, known_waits=str(hits) if hits else NA,
                   record_blocks=stats["record_blocks"], over1=stats["over_1ms"],
                   market_p999_us=stats["market_p999_us"], copy_ms=meta["copy_ns"]/MS,
                   max_device_mib=max((z[3]/2048 for rows in disks.values() for z in rows), default=NA))
    out = defaultdict(list)
    out["summary"].append(summary)
    for dev, windows in disks.items():
        # 每台设备写入量最高的五个区间。同步列出有没有观察到长调用，避免只挑正例。
        for z in sorted(windows, key=lambda x: -x[3])[:5]:
            a, b = z[:2]
            i, j = bisect_right(ends_io, a), bisect_left(times_io, b)
            if i >= j or z[3] <= 0:
                continue
            out["device_counterexamples"].append(dict(
                **disk_row(dev, z), max_write_ms=max(ends_io[k]-times_io[k] for k in range(i,j))/MS,
                D=bisect_left(dt,b)-bisect_left(dt,a),
                record_overlap_ms=sum(max(0,min(b,v)-max(a,u)) for u,v in record)/MS))

    for event in sorted(events, key=lambda e: -e["io_ms"]):
        a, b = (lo + round(event[k]*MS) for k in ("io_start_ms","io_end_ms"))
        left, right = bisect_right(times, a)-1, bisect_right(times, b)
        covered = 0 <= left < right < len(bg)
        def overlap(spans):
            return [(x,y) for x,y in spans if x < b and a < y]
        rec, fd = overlap(record), overlap(feed)
        # 多设备时不能默认哪个设备对应文件系统，保留逐设备的增量。
        windows = next(iter(disks.values())) if len(disks) == 1 else []
        touching = overlap([z[:2] for z in windows])
        inner = [z for z in windows if a <= z[0] and z[1] <= b]
        event.update(record_ms=sum(min(b,y)-max(a,x) for x,y in rec)/MS,
                     record_first_ms=ms(rec[0][0]) if rec else "",
                     feed_first_ms=ms(fd[0][0]) if fd else "",
                     inner_devices=len(inner) if touching else NA,
                     inner_mib=sum(z[3] for z in inner)/2048 if inner else NA,
                     touch_mib=sum(z[3] for z in windows if z[0] < b and a < z[1])/2048 if touching else NA,
                     bg_cpu_touch_ms=(bg[right][4]-bg[left][4])/MS if covered else NA,
                     bg_runq_touch_ms=(bg[right][5]-bg[left][5])/MS if covered else NA)
        out["long_writes"].append(event)
        if out["focus"] or not event["wchan_n"]:
            continue
        out["focus"].append(event)
        key = dict(**tag, batch0=event["batch0"])
        for x in bg[max(0,left-3):right+4]:
            sym, u, v = channel(x)
            out["focus_wait"].append(dict(
                **key, sweep=x[0], stat_ms=ms(x[1]), stat_end_ms=ms(x[2]), state=x[3],
                wchan=sym, wchan_ms=ms(u) if sym else "", wchan_end_ms=ms(v) if sym else "",
                bg_cpu_ns=x[4], runq_ns=x[5], runs=x[6], in_io=int(a<=x[1] and max(x[2],v)<=b)))
        def nearby(x,y):
            return y >= a-100*MS and x <= b+100*MS

        for r in optional(sched/"system.csv.gz"):
            x,y = int(r["begin_ns"]), int(r["end_ns"])
            if nearby(x,y):
                def value(k, scale):
                    return int(r[k])/scale if int(r[k]) >= 0 else NA
                out["focus_system"].append(dict(
                    **key, sys_ms=ms(y), sys_begin_ms=ms(x), dirty_mib=value("dirty_kib",1024),
                    writeback_mib=value("writeback_kib",1024), io_some_us=value("io_some_us",1)))
        for dev, windows in disks.items():
            for z in windows:
                if not nearby(*z[:2]):
                    continue
                # system 和 device 非同时读取。仅给相近的点附系统值，保留真实时间。
                row = disk_row(dev,z)
                near = min(out["focus_system"], key=lambda s: abs(s["sys_ms"]-row["end_ms"]), default=None)
                if near and abs(near["sys_ms"]-row["end_ms"]) < 5:
                    row.update({k:near[k] for k in SYSTEM.split()})
                row.update(batch0=event["batch0"], inside_io=int(a<=z[0] and z[1]<=b))
                out["focus_device"].append(row)
    return out


def main(root):
    tables = defaultdict(list)
    out = root/"wait"
    out.mkdir(exist_ok=True)
    for s in sorted((root/"sched").glob("*")):
        if not s.is_dir() or not s.name.startswith(("disk-", "ram-")):
            continue
        try:
            run = analyze(root/"trials"/s.name, s)
        except (ValueError, OSError, KeyError, StopIteration, EOFError) as e:
            print("跳过", s.name, e, file=sys.stderr)
            continue
        for key, rows in run.items():
            if key.startswith("focus"):
                continue
            tables[key].extend(rows)
        if run["focus"] and (not tables["focus"] or run["focus"][0]["io_ms"] > tables["focus"][0]["io_ms"]):
            for k in FIELDS:
                if k.startswith("focus"):
                    tables[k] = run[k]
    # 即便本次没有有效等待点也覆盖旧表，防止重绘误用上一轮的事件。
    for key, fields in FIELDS.items():
        with (out/(key+".csv")).open("w",newline="") as f:
            writer = csv.DictWriter(f,fields.split())
            writer.writeheader()
            writer.writerows(tables[key])
    print("有效存储轮次",len(tables["summary"]), "可画等待事件",len(tables["focus"]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root",type=Path)
    main(parser.parse_args().root)
