"""同机通信实验的线程级 CPU 采样。运行时间用 ns，百分比按一个逻辑核计算。"""

import csv
import os
import time
from pathlib import Path


_FIELDS = ("role", "tid", "name", "time_ns", "runtime_ns", "ticks",
           "hz", "voluntary", "involuntary")
_ROLES = ("feed", "pub", "sub_io", "pub_io", "book", "writer", "spin")


def _io(tasks, prefix):
    # libzmq 的 ctx.cpp 和 io_thread.cpp 生成线程名。完整服务另有 Metrics
    # 的同名 I/O 线程，只有 Feed 的实验副本设置了前缀 7。
    wanted = prefix + "ZMQbg/IO/0"
    matches = []
    for task in tasks.iterdir():
        try:
            if (task / "comm").read_text().strip() == wanted:
                matches.append(task)
        except OSError:
            continue
    return matches[0] if len(matches) == 1 else None


def _read(task, role, hz):
    name = (task / "comm").read_text().strip()
    try:
        runtime = int((task / "schedstat").read_text().split()[0])
    except (OSError, IndexError, ValueError):
        runtime = ""
    now = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    stat = (task / "stat").read_text().rsplit(")", 1)[1].split()
    ticks = int(stat[11]) + int(stat[12])
    status = dict(line.split(":", 1) for line in (task / "status").read_text().splitlines())
    return (role, task.name, name, now, runtime, ticks, hz,
            int(status["voluntary_ctxt_switches"]),
            int(status["nonvoluntary_ctxt_switches"]))


class Sampler:
    """每轮新建一个实例。只缓存该轮已确认的线程，退出后统一写文件。"""

    def __init__(self):
        self.tasks = {}
        self.rows = []
        self.hz = os.sysconf("SC_CLK_TCK")

    def sample(self, folder, pub, worker):
        publisher = Path("/proc") / str(pub.pid) / "task"
        receiver = Path("/proc") / str(worker.pid) / "task"
        self.tasks["pub"] = publisher / str(pub.pid)
        for role in _ROLES:
            try:
                if role not in self.tasks:
                    if role == "pub_io":
                        task = _io(publisher, "")
                    elif role == "sub_io":
                        if "feed" not in self.tasks:
                            continue
                        full = self.tasks["feed"].name != str(worker.pid)
                        task = _io(receiver, "7/" if full else "")
                    else:
                        tid = int((folder / ("tid-" + role)).read_text())
                        task = receiver / str(tid)
                    if task is None:
                        continue
                    self.tasks[role] = task
                self.rows.append(_read(self.tasks[role], role, self.hz))
            except (OSError, ValueError, IndexError, KeyError):
                # 启动时 TID 尚未公布，退出时 /proc 中的线程也可能刚消失。
                continue

    def save(self, folder):
        with (folder / "cpu.csv").open("x", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(_FIELDS)
            writer.writerows(self.rows)


def summarize(folder, lo, hi):
    """只差分测量窗内首末样本。运行时间不可用时退回 utime + stime。"""
    data = {role: [] for role in _ROLES}
    with (folder / "cpu.csv").open() as f:
        for row in csv.DictReader(f):
            if lo <= int(row["time_ns"]) < hi:
                data[row["role"]].append(row)
    result = {}
    for role, rows in data.items():
        for key in ("cpu", "source", "span_s", "voluntary_s", "involuntary_s"):
            result[f"{role}_{key}"] = ""
        if len(rows) < 2 or len({r["tid"] for r in rows}) != 1:
            continue
        first, last = rows[0], rows[-1]

        def delta(key):
            return int(last[key]) - int(first[key])

        span = delta("time_ns") / 1e9
        if span <= 0:
            continue
        if first["runtime_ns"] and last["runtime_ns"] and int(last["runtime_ns"]) > 0:
            cpu = delta("runtime_ns") / 1e9
            source = "schedstat"
        else:
            cpu = delta("ticks") / int(first["hz"])
            source = "stat"
        if cpu < 0:
            continue
        result[f"{role}_cpu"] = 100 * cpu / span
        result[f"{role}_source"] = source
        result[f"{role}_span_s"] = span
        for kind in ("voluntary", "involuntary"):
            result[f"{role}_{kind}_s"] = delta(kind) / span
    return result
