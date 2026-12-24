"""独立调度观察器。与 e2e::Now 同源的 CLOCK_MONOTONIC。采样过程不写文件。

先运行 python3 -B tail_sched.py "$T/runs/$name" "$R/sched/$name" &
服务归档后 python3 -B tail_sched.py --analyze "$R/trials/$name" "$R/sched/$name"

schedstat 记录累计执行纳秒、运行队列等待纳秒和运行次数。等待可能跨多次采样才
一次入账。stat 的 processor 是最近执行过的逻辑 CPU，state 是读取时的瞬间状态。
"""
import argparse
import csv
import gzip
import json
import os
import struct
import time
from bisect import bisect_left, bisect_right
from collections import deque
from contextlib import ExitStack
from pathlib import Path

MS = 1_000_000
SEC = 1_000 * MS
ROLES = {"feed": "tid-feed", "book": "tid-book", "writer": "tid-writer", "bg": "bg-tid"}
CLOCK = time.monotonic_ns
# 预存二进制，采样完毕才转成 CSV。三个时刻依次包围 schedstat、stat 读取。
PACK = struct.Struct("<9q")
COLUMNS = ("sweep begin_ns sched_end_ns end_ns cpu_ns runq_ns slices state processor").split()


def positive(path):
    value = int(path.read_bytes())
    if value <= 0:
        raise ValueError(path)
    return value


def start_info(source, timeout):
    until = CLOCK() + timeout * SEC
    while CLOCK() < until:
        try:
            origin = positive(source / "origin")
            tids = {k: positive(source / f) for k, f in ROLES.items()}
            if len(set(tids.values())) != len(ROLES):
                raise RuntimeError("不同角色 TID 重复")
            return origin, tids
        except (FileNotFoundError, ValueError):
            time.sleep(0.005)
    raise TimeoutError(f"未等到 origin 和线程文件 {source}")


def attach(stack, path, optional=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        if optional:
            return None
        raise
    stack.callback(os.close, fd)
    return fd


def status(fd):
    data = os.pread(fd, 16384, 0)
    if not data:
        raise ProcessLookupError("线程已退出")
    fields = dict(line.split(b":", 1) for line in data.splitlines() if b":" in line)
    return tuple(int(fields.get(k, -1)) for k in
                 (b"Tgid", b"voluntary_ctxt_switches", b"nonvoluntary_ctxt_switches"))


def system(fds):
    stamp = CLOCK()
    dirty = wb = -1
    psi = []
    for key, fd in fds.items():
        try:
            data = os.pread(fd, 8192, 0) if fd is not None else b""
        except OSError:
            data = b""
        if key == "meminfo":
            for line in data.splitlines():
                if line.startswith(b"Dirty:"):
                    dirty = int(line.split()[1])
                elif line.startswith(b"Writeback:"):
                    wb = int(line.split()[1])
        else:
            totals = {line.split()[0]: int(line.rsplit(b"total=", 1)[1])
                      for line in data.splitlines() if b"total=" in line}
            psi.extend((totals.get(b"some", -1), totals.get(b"full", -1)))
    return (stamp, CLOCK(), dirty, wb, *psi)


def distribution(values):
    values = sorted(values)
    if not values:
        return {}
    return {"n": len(values), "median": values[(len(values)-1)//2],
            "p99": values[(99*len(values)-1)//100], "max": values[-1],
            "mean": sum(values) / len(values)}


def write(path, keys, rows):
    with gzip.open(path, "xt", compresslevel=2, newline="") as f:
        writer = csv.writer(f)
        writer.writerow(keys)
        writer.writerows(rows)


def sample(source, out, period=2.0, timeout=240):
    step = round(period*MS)
    if step < MS or timeout < 1:
        raise ValueError("间隔至少 1 ms，超时应大于零")
    if out.exists():
        raise FileExistsError(out)
    origin, tids = start_info(source, timeout)
    blobs = {k: bytearray() for k in ROLES}
    exits, sysrows, ctx = {}, [], []
    # 第二对及补测才增加同样的等待点采集。仅已观察到 D 状态时读 wchan，
    # 单独记录其读取时刻，避免误认与 stat 在同一瞬间发生。
    detail = source.name.startswith(('ram-', 'disk-')) and int(source.name.split('-')[2]) >= 2
    waitfd, waiting, disks = {}, [], []
    # 在线程存活时打开全部文件，之后只读这些 FD，避免 TID 复用。
    with ExitStack() as stack:
        active = {}
        tgids = set()
        for k, tid in tids.items():
            base = Path("/proc") / str(tid)
            active[k] = tuple(attach(stack, base/s) for s in ("schedstat", "stat", "status"))
            if detail:
                waitfd[k]=attach(stack,base/'wchan',True)
            tgids.add(status(active[k][2])[0])
        if len(tgids) != 1 or -1 in tgids:
            raise RuntimeError("四个线程必须属于同一服务进程")
        sysfds = {k: attach(stack, "/proc/" + k, True)
                  for k in ("meminfo", "pressure/cpu", "pressure/io")}
        devices = {p.parent.name:attach(stack,p,True) for p in Path('/sys/block').glob('*/stat')
                   if detail and p.parent.name.startswith(('nvme','sd','vd'))}
        start = CLOCK()
        cpu0 = time.process_time_ns()
        tick = low = start
        missed = sweep = 0
        while active and tick < start + timeout*SEC:
            now = CLOCK()
            if now < tick:
                time.sleep((tick-now) / SEC)
            extra = CLOCK() >= low
            if extra:
                low = CLOCK() + 20*MS
            for k, (sched, stat, sw) in tuple(active.items()):
                try:
                    begin = CLOCK()
                    raw = os.pread(sched, 256, 0)
                    mid = CLOCK()
                    info = os.pread(stat, 4096, 0)
                    end = CLOCK()
                    if not raw or not info:
                        exits[k] = end
                        del active[k]
                        continue
                    # 进程名可含空格和右括号。拿最后一个右括号之后的第 3~N 字段。
                    fields = info.rsplit(b")", 1)[1].split()
                    if fields[0] in (b"Z", b"X"):
                        exits[k] = end
                        del active[k]
                        continue
                    cpu, rq, switches = map(int, raw.split()[:3])
                    blobs[k].extend(PACK.pack(sweep, begin, mid, end, cpu, rq, switches,
                                              fields[0][0], int(fields[36])))
                    if detail and fields[0]==b'D':
                        wc=CLOCK()
                        try:
                            v=os.pread(waitfd[k],512,0).strip() if waitfd[k] is not None else b''
                        except OSError:
                            v=b''
                        waiting.append((k,sweep,mid,end,wc,CLOCK(),v.decode(errors='replace') if v and v!=b'0' else 'N/A'))
                    if extra:
                        a = CLOCK()
                        _, voluntary, forced = status(sw)
                        ctx.append((k, a, CLOCK(), voluntary, forced))
                except (FileNotFoundError, ProcessLookupError):
                    exits[k] = CLOCK()
                    del active[k]
            if extra:
                sysrows.append(system(sysfds))
                for dev,fd in devices.items():
                    if fd is None: continue
                    tick0=CLOCK()
                    try:
                        ns=os.pread(fd,1024,0).split()
                    except OSError:
                        continue
                    if len(ns)>=11:
                        disks.append((dev,tick0,CLOCK(),*(int(ns[j]) for j in [4,6,7,8,9,10])))
            sweep += 1
            tick += step
            over = CLOCK() - tick
            if over >= 0:
                skip = 1 + over // step
                tick += skip * step
                missed += skip
        end = CLOCK()
        cpu_used = time.process_time_ns() - cpu0
    out.mkdir(exist_ok=False, parents=True)
    write(out / "context.csv.gz", "role begin_ns end_ns voluntary involuntary".split(), ctx)
    if detail:
        write(out/"kernel_wait.csv.gz", "role sweep stat_begin stat_end wchan_begin wchan_end symbol".split(),waiting)
        write(out/"device.csv.gz", "device begin_ns end_ns writes sectors_written write_ms inflight io_ms weighted_ms".split(),disks)
    write(out / "system.csv.gz", ("begin_ns end_ns dirty_kib writeback_kib cpu_some_us cpu_full_us "
                                  "io_some_us io_full_us").split(), sysrows)
    summary = dict(name=source.name, origin=origin, tids=tids, tgid=next(iter(tgids)), exits_ns=exits,
                   start_ns=start, end_ns=end, target_ns=step, sweeps=sweep, missed=missed,
                   cpu_ns=cpu_used, logical_cpu_pct=100*cpu_used/(end-start), roles={},
                   wchan_d=detail, device_samples=len(disks))
    for k, blob in blobs.items():
        rows = [(*x[:7], chr(x[7]), x[8]) for x in PACK.iter_unpack(blob)]
        write(out / (k+".csv.gz"), COLUMNS, rows)
        summary["roles"][k] = dict(n=len(rows),
            period_ns=distribution(b[1]-a[1] for a,b in zip(rows, rows[1:])),
            sched_read_ns=distribution(x[2]-x[1] for x in rows),
            sample_ns=distribution(x[3]-x[1] for x in rows))
    (out / "sample.json").write_text(json.dumps(summary, indent=2))
    print("sched", source.name, sweep, "sweeps", round(summary["logical_cpu_pct"], 3),
          "% of one CPU", "missed", missed, flush=True)
    if active or not all(blobs.values()):
        raise RuntimeError(f"采样超时或缺线程数据，保留部分结果 {out}")



def records(path):
    with (gzip.open if path.suffix == ".gz" else open)(path, "rt", encoding="utf-8-sig") as f:
        yield from csv.DictReader(f)


def require(condition, what):
    if not condition:
        raise ValueError(what)


class Counters:
    """把累计量转为相邻读数的增量。入账时间用本次 schedstat 读取结束近似。

    booked 每次增量只记一次。touching 额外纳入边界采样，不能跨窗口累加。
    二者都不是精确等待区间，不能据此计算某个函数被抢占的时间。
    """
    def __init__(self, path, lo, hi):
        self.begins, self.ends, self.deltas = [], [], []
        prev = None
        for rec in records(path):
            a, b = int(rec["begin_ns"]), int(rec["sched_end_ns"])
            counters = tuple(int(rec[k]) for k in ("cpu_ns", "runq_ns", "slices"))
            if prev:
                pa, pb, values, core = prev
                delta = [y-x for x,y in zip(values, counters)]
                require(pa <= pb <= a <= b and min(delta) >= 0, f"{path} 计数或时间倒退")
                self.begins.append(pa)
                self.ends.append(b)
                self.deltas.append((*delta, int(rec["processor"] != core), b-pa, rec["state"]))
            prev = (a, b, counters, rec["processor"])
        require(self.begins and self.begins[0] <= lo and self.ends[-1] >= hi,
                f"{path} 未覆盖整个正式窗口")

    def view(self, a, b):
        left = bisect_right(self.ends, a)
        pos = bisect_right(self.ends, b)
        right = bisect_left(self.begins, b)
        inside = self.deltas[left:pos]
        around = self.deltas[left:right]
        return [len(inside), *[sum(x[i] for x in inside) for i in range(4)],
                sum(x[1] for x in around), max((x[1] for x in around), default=0),
                max((x[4] for x in around), default=0), sum(x[5]=="D" for x in inside)]


def analyze(source, out):
    """离线对齐。以实际接收时间归类慢行情，保留所有 10 ms 窗口作对照。"""
    source, out = Path(source), Path(out)
    meta = json.loads((source / "trial.json").read_text())
    run = json.loads((out / "sample.json").read_text())
    origin = int(next(records(source / "publisher.csv"))["origin"])
    require(run["name"] == source.name == meta["name"] and run["origin"] == origin,
            "采样与实验轮次不符")
    require(meta["status"] == "CHECKED" and meta["exits"] == [0,0], "服务未验证")
    lo, hi = origin + meta["warm"]*SEC, origin + (meta["warm"]+meta["seconds"])*SEC
    width = 10*MS
    dims = ("samples", "cpu_booked_ns", "runq_booked_ns", "slices", "cpu_changes",
            "runq_touching_ns", "max_runq_step_ns", "max_sample_span_ns", "state_D")
    counters = {k: Counters(out/(k+".csv.gz"), lo, hi) for k in ROLES}
    n = (hi-lo)//width
    def blank():
        return [0]*n
    slow, received, prebook, preadd = blank(), blank(), blank(), blank()
    count = 0
    for x in records(source/"actual_ms.csv.gz"):
        require(count == int(x["ms"]), "实际时间窗缺失")
        j = count//10
        count += 1
        slow[j] += int(x["over_1ms_by_recv"])
        received[j] += int(x["received"])
        prebook[j] = max(prebook[j], int(x["pre_book"]))
        preadd[j] = max(preadd[j], int(x["pre_add"]))
    require(count == n*10, "实际毫秒窗未覆盖整轮")
    spans = {"write": blank(), "blocked": blank(), "notify_wait": blank(),
             "acquire": blank(), "ready_gap": blank(), "snapshot": blank(), "apply": blank()}
    events = []
    def mark(kind, a, b, batch, role, cpu=""):
        if a >= b or a >= hi or b <= lo:
            return
        for j in range((max(a,lo)-lo)//width, (min(b,hi)-1-lo)//width+1):
            spans[kind][j] += min(b, lo+(j+1)*width)-max(a, lo+j*width)
        if b-a >= MS:
            events.append([kind, batch, role, a-lo, b-lo, b-a, cpu,
                           *counters[role].view(a,b)])

    for block in records(source/"record_blocks.csv"):
        mark("blocked", int(block["begin"]), int(block["end"]), "", "book")
    for x in records(source/"book_work.csv"):
        mark("snapshot" if x["kind"]=="2" else "apply", int(x["begin"]), int(x["end"]), "", "book")
    k = max(1,int(meta["QN_K"]))
    prior = deque(maxlen=k)
    groups, trace = records(source/"groups.csv.gz"), records(source/"tail.csv.gz")
    for i,(x,y) in enumerate(zip(groups,trace,strict=True)):
        require(i == int(y["batch"]), "批号不连续")
        req, grant = int(x["request"]), int(x["grant"])
        mark("write", int(x["write"]), int(x["end"]), i, "bg", int(y["write_cpu"]))
        mark("acquire", req, grant, i, "writer", int(y["acquire_cpu"]))
        mark("ready_gap", max(int(y["publish_notify"]), prior[-1] if prior else 0),
             int(y["pick"]), i, "bg")
        if i >= k and int(y["wait_calls"]):
            mark("notify_wait", max(req, prior[0], int(y["wait_begin"])),
                 int(y["wait_return"]), i, "writer")
        prior.append(int(y["release_notify"]))
    write(out/"events.csv.gz", ["kind", "batch0", "role", "begin_ns", "end_ns", "wall_ns",
                                "probe_cpu_ns", *dims], sorted(events,key=lambda x:x[3]))
    totals = dict(name=source.name, windows=n, window_ms=10, slow_by_recv=sum(slow),
                  sampler_cpu_pct=run["logical_cpu_pct"], target_ns=run["target_ns"],
                  missed=run["missed"], events=len(events), roles={})
    windows = [[i*10,received[i],slow[i],prebook[i],preadd[i],*[s[i] for s in spans.values()]]
               for i in range(n)]
    keys = ["ms","received","over_1ms_by_recv","peak_prebook","peak_preadd",
            *(k+"_ns" for k in spans)]
    for role, counter in counters.items():
        keys.extend(role+"_"+d for d in dims)
        samples = [counter.view(lo+j*width,lo+(j+1)*width) for j in range(n)]
        for win, values in zip(windows, samples):
            win.extend(values)
        total = counter.view(lo,hi)
        require(sum(x[2] for x in samples)==total[2], "10 ms 窗口运行队列累计值不符")
        by_slow = {}
        for key, wanted in (("with_slow",True),("without_slow",False)):
            rows = [v[2] for j,v in enumerate(samples) if (slow[j]>0)==wanted and v[0]>0]
            by_slow[key] = {"booked_ns": distribution(rows),
                            "runq_ge_1ms": sum(v>=MS for v in rows)}
        totals["roles"][role] = {**dict(zip(dims,total)), **by_slow,
                                  "missing_windows": sum(x[0]==0 for x in samples)}
    write(out/"windows10.csv.gz", keys, windows)
    totals["interpretation"] = (
        "时间窗起点相对正式起点。booked 记录本窗读到的累计计数增量，可能更早发生。"
        "touching 包含读数区间跨越边界的增量，跨窗或事件不可相加。samples 为 0 时"
        "无法推断该窗实际等待。state_D 为瞬时采样。通知到返回只在调用 wait 时计入。"
        "批次号从 0 计。写入、交接和队满区间可能重叠，仅可作同时段线索。")
    (out/"alignment.json").write_text(json.dumps(totals,ensure_ascii=False,indent=2))
    print("aligned", source.name, len(events), "long intervals", sum(slow), "slow updates")
    return totals


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--period-ms", type=float, default=2.0)
    parser.add_argument("--timeout", type=int, default=240)
    parser.add_argument("--analyze", action="store_true")
    args = parser.parse_args()
    if args.analyze:
        analyze(args.source, args.out)
    else:
        sample(args.source, args.out, args.period_ms, args.timeout)
