"""C/D/E 的线程诊断。额外采样只用于诊断轮，普通轮仅在窗口两端读取 /proc。

with run(name, 'avoid', 'switch', warm=5, seconds=15):
    next_run.trial(...)

只给本轮 Qbook 线程调整亲和性，不改变主机调度配置。所有时间为 CLOCK_MONOTONIC ns。
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import csv
import gzip
import json
import os
from pathlib import Path
import subprocess as sp
from threading import Event
import time

from tail_sched import start_info

NS = 10**9
NOW = time.monotonic_ns
NA = "N/A"
ROLES = ("book", "writer", "bg", "feed")
EVENTS = ("cycles,instructions,branches,branch-misses,context-switches,task-clock,"
          "cpu-migrations,page-faults,mem_load_retired.l1_miss:u,mem_load_retired.l2_miss:u")


def _csv(p, keys, rows):
    op = gzip.open if p.suffix == '.gz' else open
    with op(p, "xt", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys.split())
        w.writeheader()
        w.writerows(rows)


def _status(tid):
    return dict(line.split(":", 1) for line in Path(f"/proc/{tid}/status").read_text().splitlines())


def _attach(tids, mode):
    ids = {int(_status(t)["Tgid"]) for t in tids.values()}
    if len(ids) != 1 or os.getpid() in ids:
        raise RuntimeError("TID 必须属于同一个独立服务进程")
    before = {r: sorted(os.sched_getaffinity(t)) for r, t in tids.items()}
    masks = {r: set(v) for r, v in before.items()}
    if mode != "free":
        pair = Path("/sys/devices/system/cpu/cpu3/topology/thread_siblings_list").read_text().strip()
        if pair != "3,7" or 3 not in masks["book"]:
            raise RuntimeError("当前 CPU 拓扑与 3/7 亲和性方案不符")
        masks["book"] = {3}
        if mode == "avoid":
            for r in ("writer", "bg"):
                masks[r] -= {3, 7}
        for r, mask in masks.items():
            if set(before[r]) != mask:
                os.sched_setaffinity(tids[r], mask)
    for r, t in tids.items():
        if os.sched_getaffinity(t) != masks[r]:
            raise RuntimeError("亲和性未生效 " + r)
    return ids.pop(), before, {r: sorted(v) for r, v in masks.items()}


def _snap(tids, masks):
    data = {}
    for r in ROLES:
        t = tids[r]
        a = NOW()
        cpu, runq, slices = map(int, Path(f"/proc/{t}/schedstat").read_text().split()[:3])
        status = _status(t)
        if sorted(os.sched_getaffinity(t)) != masks[r]:
            raise RuntimeError("正式窗口边界亲和性发生改变 " + r)
        data[r] = dict(begin=a, end=NOW(), cpu=cpu, runq=runq, slices=slices,
                       voluntary=int(status["voluntary_ctxt_switches"]),
                       involuntary=int(status["nonvoluntary_ctxt_switches"]))
    return data


def _wait(t):
    while True:
        gap = t - NOW()
        if gap <= 0:
            return
        time.sleep(gap / NS)


def _switch_open(p, meta):
    tids = ",".join(str(t) for t in meta["tids"].values())
    cmd = ["sudo", "-n", "perf", "record", "-e", "dummy", "-k", "mono",
           "--no-buildid", "--switch-events", "--sample-cpu", "-T", "-t", tids, "-o", "-"]
    meta["switch_command"] = cmd
    with (p/"perf.log").open("xb") as log:
        mem = os.fdopen(os.memfd_create("cde-switch"), "w+b")
        proc = sp.Popen(cmd, stdout=mem, stderr=log)
    return mem, proc


def _switch_finish(p, meta, capture):
    mem, proc = capture
    with mem, (p/"perf.log").open("ab") as log:
        if proc.wait(timeout=45):
            raise RuntimeError("perf record 失败，见 perf.log")
        mem.seek(0)
        args = ["sudo", "-n", "perf", "script", "-i", "-", "--show-switch-events",
                "--ns", "--show-lost-events"]
        data = sp.run(args, stdin=mem, stdout=sp.PIPE, stderr=log, timeout=60, check=True)
        with gzip.open(p/"switch.txt.gz", "xb", compresslevel=2) as f:
            f.write(data.stdout)
    from tail_offcpu import trace
    spans = trace(p, meta)
    start, end = meta["start"], meta["end"]
    summary = {}
    intervals = []
    for role, tid in meta["tids"].items():
        if role not in spans:
            continue
        for x, y, u, v, flag in spans[role]:
            a, b = max(x, start), min(y, end)
            if b > a:
                intervals.append(dict(role=role, tid=tid, begin_ns=a, end_ns=b,
                                      off_us=(b-a)/1000, from_cpu=u, to_cpu=v,
                                      preempt=int("preempt" in flag)))
        subset = [x for x in intervals if x["role"] == role]
        summary[role] = dict(switches=len(subset), off_ms=sum(z["off_us"] for z in subset)/1000,
                             preempt_ms=sum(z["off_us"] for z in subset if z["preempt"])/1000,
                             off_max_us=max((z["off_us"] for z in subset), default=0))
    _csv(p/"switch.csv.gz", "role tid begin_ns end_ns off_us from_cpu to_cpu preempt", intervals)
    if "book" not in spans:
        raise RuntimeError("没有可核验的 Book 调出记录")
    return summary


def _stat_finish(p, meta, profiles):
    rows = []
    coverage = []
    for r, obj in profiles.items():
        obj.close()
        a, b = obj.times["enable"]
        c, d = obj.times["disable"]
        vals = {}
        with (obj.d/"perf.csv").open() as f:
            for row in csv.reader(f, delimiter=";"):
                if len(row) >= 5 and row[0] and not row[0].startswith(("#", "<")):
                    vals[row[2].strip().split(":")[0]] = (float(row[0]), float(row[4]))
        cols = [k.split(":")[0] for k in EVENTS.split(",")]
        fields = {k: vals.get(k, (NA, NA))[0] for k in cols}
        for event in EVENTS.split(","):
            key = event.split(":")[0]
            coverage.append(dict(role=r, tid=meta["tids"][r], event=event,
                                 count=fields[key], running_pct=vals.get(key, (NA, NA))[1],
                                 enable_lo_ns=a, enable_hi_ns=b, disable_lo_ns=c, disable_hi_ns=d))
        cyc, ins = fields["cycles"], fields["instructions"]
        fields.update(role=r, tid=meta["tids"][r], IPC=ins/cyc if cyc not in (NA, 0) and ins!=NA else NA,
                      min_running_pct=min((v[1] for v in vals.values()), default=NA),
                      start_lag_us=(b-meta["start"])/1000, end_lag_us=(d-meta["end"])/1000,
                      within_5ms=int(meta["start"] <= a <= b <= meta["start"] + 5000000
                                     and meta["end"] <= c <= d <= meta["end"] + 5000000))
        rows.append(fields)
    _csv(p/"stat.csv", "role tid " + " ".join(cols) +
         " IPC min_running_pct start_lag_us end_lag_us within_5ms", rows)
    _csv(p/"coverage.csv", "role tid event count running_pct enable_lo_ns enable_hi_ns "
         "disable_lo_ns disable_hi_ns", coverage)


def _watch(source, p, mode, profile, warm, seconds, abort):
    meta = dict(name=source.name, mode=mode, profile=profile, warm=warm, seconds=seconds,
                status="error", perf_status=NA)
    profiles, capture = {}, None
    try:
        for _ in range(120):
            if abort.is_set():
                return
            try:
                origin, tids = start_info(source, 1)
                break
            except TimeoutError:
                continue
        else:
            raise TimeoutError(f"未发现本轮服务线程 {source}")
        start = origin + int(warm*NS)
        end = start + int(seconds*NS)
        tgid, before, masks = _attach(tids, mode)
        meta.update(origin=origin, start=start, end=end, tids=tids, tgid=tgid, before=before,
                    affinity=masks, attached=NOW())
        if meta["attached"] >= start:
            raise RuntimeError("本轮未能在预热期完成亲和性设置")
        try:
            if profile == "switch":
                capture = _switch_open(p, meta)
            elif profile == "stat":
                import writer_profile
                writer_profile.EVENTS["cde"] = EVENTS
                for r in ROLES:
                    folder = p/r
                    folder.mkdir()
                    profiles[r] = writer_profile.Profile(folder, "cde", tids[r])
        except Exception as e:
            meta["perf_error"] = repr(e)
        meta["ready"] = NOW()
        _wait(start)
        try:
            for o in profiles.values():
                o.switch("enable")
        except Exception as e:
            meta["perf_error"] = repr(e)
        left = _snap(tids, masks)
        _wait(end)
        try:
            for o in profiles.values():
                o.switch("disable")
        except Exception as e:
            meta["perf_error"] = repr(e)
        right = _snap(tids, masks)
        meta.update(left=left, right=right)
        summary = {}
        try:
            if profile != "none" and "perf_error" not in meta:
                if meta["ready"] >= start:
                    raise RuntimeError("Perf 启动晚于正式窗口")
                if profile == "switch":
                    summary = _switch_finish(p, meta, capture)
                else:
                    _stat_finish(p, meta, profiles)
                meta["perf_status"] = "ok"
        except Exception as e:
            meta["perf_error"] = repr(e)
        rows = []
        for r in ROLES:
            a, b = left[r], right[r]
            dt = b["begin"] - a["begin"]
            diff = {k: b[k]-a[k] for k in ("cpu","runq","slices","voluntary","involuntary")}
            row = dict(role=r, tid=tids[r], affinity=",".join(map(str, masks[r])),
                       start_lag_us=(a["end"]-start)/1000, end_lag_us=(b["end"]-end)/1000,
                       cpu_pct=100*diff["cpu"]/dt, runq_ms=diff["runq"]/1e6,
                       slices=diff["slices"], voluntary=diff["voluntary"],
                       involuntary=diff["involuntary"])
            for k in ("switches", "off_ms", "preempt_ms", "off_max_us"):
                row[k] = summary.get(r, {}).get(k, NA)
            rows.append(row)
        _csv(p/"threads.csv", " ".join(rows[0]), rows)
        meta["status"] = "ok"
    except Exception as e:
        meta["error"] = repr(e)
        raise
    finally:
        (p/"meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False))
        if "perf_error" in meta:
            print(source.name, "Perf N/A", meta["perf_error"], flush=True)
        if capture:
            capture[0].close()
        for child in ([capture[1]] if capture else []) + [o.p for o in profiles.values()]:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except sp.TimeoutExpired:
                    child.kill()
                    child.wait()
        # 正常关闭时 Profile.close 已清理 FIFO。出错时仅清理本轮残留。
        for o in profiles.values():
            for fd, path in zip(o.fd, o.paths):
                if path.is_fifo():
                    try:
                        if os.path.samestat(os.fstat(fd), path.stat()):
                            os.close(fd)
                    except OSError:
                        pass
                    path.unlink()


@contextmanager
def run(name, mode, profile, warm=5, seconds=15):
    """监视即将启动的单轮服务。禁止复用旧轮次的 TID 文件。"""
    if mode not in ("free","pin","avoid") or profile not in ("switch","stat","none"):
        raise ValueError((mode, profile))
    source = Path(os.environ["QW_SCRATCH"])/"runs"/name
    p = Path(os.environ["QW_RESULTS"])/"cpu"/name
    if (source/"origin").exists():
        raise FileExistsError(source)
    p.mkdir(parents=True)
    abort = Event()
    with ThreadPoolExecutor(max_workers=1) as executor:
        job = executor.submit(_watch, source, p, mode, profile, warm, seconds, abort)
        try:
            yield p
        finally:
            abort.set()
        job.result()
