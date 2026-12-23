"""独立诊断轮记录 Feed 与两端 I/O 线程的用户态采样。不同于阻塞时间。"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
import json
import os
from pathlib import Path
import re
import select
import subprocess
from threading import Event
import time

from transport_analysis import check, write
from writer_profile import PERF, Profile


def _record(folder, observer, plan, stop):
    roles = ("feed", "pub_io", "sub_io")
    start = time.monotonic()
    while not (all(role in observer.tasks for role in roles) and (folder/"origin").is_file()):
        if stop.wait(.01) or time.monotonic()-start > 20:
            raise RuntimeError("缺少诊断线程或发送计划起点")
    tids = {role: int(observer.tasks[role].name) for role in roles}
    begin = int((folder/"origin").read_text()) + plan["warm"]*10**9
    end = begin + plan["seconds"]*10**9
    controls = []
    try:
        for role, tid in tids.items():
            path = folder/role
            path.mkdir()
            controls.append(Profile(path, "stat", tid))
        # 只需对每个线程归类叶符号。减少栈展开的扰动。
        paths = [folder/"control", folder/"ack"]
        for p in paths:
            os.mkfifo(p)
        fds = [os.open(p, os.O_RDWR | os.O_NONBLOCK) for p in paths]
        cmd = PERF + ["record", "-e", "cycles:u", "-F", "997", "-t",
                      ",".join(map(str,tids.values())), "-D", "-1", "--control",
                      "fifo:control,ack", "-o", "perf.data"]
        with (folder/"record.log").open("xb") as log:
            proc = subprocess.Popen(cmd, cwd=folder, stdout=log, stderr=log)
            stamps = {}
            try:
                for command, when in (("enable",begin), ("disable",end)):
                    if stop.wait(max(0, (when-time.monotonic_ns())/1e9)):
                        raise RuntimeError("服务提前结束")
                    for control in controls:
                        control.switch(command)
                    os.write(fds[0], (command+"\n").encode())
                    if not select.select([fds[1]], [], [], 2)[0] or not os.read(fds[1],64).startswith(b"ack"):
                        raise RuntimeError("perf record 未确认")
                    stamps[command] = time.monotonic_ns()
            finally:
                for fd in fds:
                    os.close(fd)
                for path in paths:
                    path.unlink()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    proc.wait(timeout=5)
            check(proc.returncode == 0, "perf record 退出异常")
    finally:
        for control in controls:
            control.close()
    check(stamps["enable"] < end, "错过正式窗口")
    raw = subprocess.check_output(PERF + ["script", "-i", "perf.data", "-F", "tid,ip,sym,dso"],
                                  cwd=folder, text=True, errors="replace")
    samples = {k:Counter() for k in tids.values()}
    for line in raw.splitlines():
        match = re.match(r"\s*(\d+)\s+[\da-fA-F]+\s+(.+)\s+\((.+)\)\s*$", line)
        if match and int(match[1]) in samples:
            samples[int(match[1])][(match[2].strip(), Path(match[3]).name)] += 1
    lines = sum(bool(line.strip()) and not line.lstrip().startswith("#") for line in raw.splitlines())
    parsed = sum(x.total() for x in samples.values())
    lost = bool(re.search(r"lost [1-9]|[1-9]\d* samples lost|PERF_RECORD_LOST",
                         (folder/"record.log").read_text(), re.I))
    if not all(samples.values()) or parsed != lines or lost:
        (folder/"record.txt").write_text(raw)
        raise ValueError(f"perf 样本不完整 {parsed}/{lines}, lost={lost}")
    data = []
    for role,tid in tids.items():
        histogram = samples[tid]
        timing = json.loads((folder/role/"perf-window.json").read_text())
        counters = {}
        with (folder/role/"perf.csv").open() as f:
            for row in csv.reader(f, delimiter=";"):
                if len(row) > 2 and row[2]:
                    counters[row[2]] = row[0]
                    counters[row[2]+"_running_pct"] = row[4] if len(row)>4 else ""
        for (sym, lib), count in histogram.most_common():
            data.append(dict(role=role, tid=tid, function=sym, library=lib, samples=count,
                             total=histogram.total(), pct=100*count/histogram.total(),
                             stat_enable_lag_ns=timing["enable"][1]-begin,
                             stat_disable_lag_ns=timing["disable"][1]-end,
                             record_enable_lag_ns=stamps["enable"]-begin,
                             record_disable_lag_ns=stamps["disable"]-end, parsed_total=parsed, **counters))
    write(folder/"hotspots.csv", data)


def diagnostic(runner, folder, plan, rate, observer):
    stop = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(_record, folder, observer, plan, stop)
        try:
            runner.run(folder, plan, rate, "C", observer=observer)
        finally:
            stop.set()
        task.result()
