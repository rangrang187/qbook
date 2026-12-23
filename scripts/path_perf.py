"""仅用于单独的通信诊断轮，四个线程共用一次用户态叶函数采样。"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import csv
import json
import os
from pathlib import Path
import re
import subprocess
from threading import Event
import time

from transport_analysis import check, write
from variant_cpu import ROLES
from writer_profile import EVENTS, PERF, Profile


class _Leaves(Profile):
    """沿用 Profile 的 FIFO 确认与关闭逻辑，省去四路 DWARF 展开。"""

    def __init__(self, folder, tids):
        self.d, self.mode, self.times = folder, "leaves", {}
        self.paths = [folder / "control", folder / "ack"]
        self.fd = []
        cmd = PERF + [
            "record",
            "-e",
            "cycles:u",
            "-F",
            "997",
            "-t",
            ",".join(map(str, tids)),
            "-D",
            "-1",
            "--control",
            "fifo:control,ack",
            "-o",
            "perf.data",
        ]
        (folder / "perf-command.json").write_text(json.dumps(cmd))
        with ExitStack() as cleanup:
            for p in self.paths:
                os.mkfifo(p)
                cleanup.callback(p.unlink)
                self.fd.append(os.open(p, os.O_RDWR | os.O_NONBLOCK))
                cleanup.callback(os.close, self.fd[-1])
            with (folder / "perf.log").open("xb") as log:
                self.p = subprocess.Popen(cmd, cwd=folder, stdout=log, stderr=log)
            cleanup.pop_all()


def _samples(folder, tids):
    # 和 variant_perf 一样，只按最内层 IP 归类。无法解析的符号保留原值。
    ret = subprocess.run(
        PERF + ["script", "-i", "perf.data", "-F", "tid,ip,sym,dso"],
        cwd=folder,
        text=True,
        errors="replace",
        capture_output=True,
        timeout=90,
    )
    (folder / "script.log").write_text(ret.stderr)
    ret.check_returncode()
    log = (folder / "perf.log").read_text(errors="replace") + ret.stderr
    check(
        not re.search(r"lost\s+[1-9]|[1-9]\d* samples lost|PERF_RECORD_LOST", log, re.I),
        "perf record 检测到样本丢失",
    )
    result = {tid: Counter() for tid in tids}
    for line in ret.stdout.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.fullmatch(r"\s*(\d+)\s+[\da-fA-F]+\s+(.+)\s+\((.+)\)\s*", line)
        check(m and int(m[1]) in result, f"无法归类 perf 样本 {line}")
        result[int(m[1])][m[2].strip(), Path(m[3]).name] += 1
    check(all(result.values()), "部分线程缺少 perf 样本")
    return result


def _counters(path):
    fields = {"task-clock": "task_clock_ms"}
    row = {}
    missing = set(EVENTS["stat"].split(","))
    with path.open() as stream:
        for record in csv.reader(stream, delimiter=";"):
            if len(record) < 3 or not record[2]:
                continue
            name = record[2].strip().split(":")[0]
            check(name in missing, f"perf stat 事件缺失或重复 {name}")
            missing.remove(name)
            key = fields.get(name, name.replace("-", "_"))
            value = record[0].strip()
            row[key] = row[key + "_running_pct"] = "N/A"
            if value and not value.startswith("<"):
                if name == "task-clock":
                    check(record[1].strip() in ("msec", "ms"), "task-clock 单位变化")
                row[key] = float(value) if "." in value else int(value)
                if len(record) > 4 and record[4].strip():
                    row[key + "_running_pct"] = float(record[4].strip().rstrip("%"))
    check(not missing, f"perf stat 未输出事件 {missing}")
    c, i = row["cycles"], row["instructions"]
    row["ipc"] = i / c if c not in ("N/A", 0) and i != "N/A" else "N/A"
    return row


def _record(d, tids, plan, stop):
    start = int((d / "origin").read_text()) + plan["warm"] * 10**9
    duration = plan["seconds"] * 10**9
    window = {"enable": start, "disable": start + duration}
    check(len(set(tids.values())) == len(ROLES), "线程号重复")
    controls = {}
    with ExitStack() as group:
        for role, tid in tids.items():
            folder = d / role
            folder.mkdir()
            controls[role] = Profile(folder, "stat", tid)
            group.callback(controls[role].close)
        folder = d / "leaves"
        folder.mkdir()
        record = _Leaves(folder, tids.values())
        group.callback(record.close)
        for command, when in window.items():
            if stop.wait(max(0, (when - time.monotonic_ns()) / 1e9)):
                raise RuntimeError("服务提前退出")
            for control in (*controls.values(), record):
                control.switch(command)

    samples = _samples(record.d, tids.values())
    stats, leaves = [], []
    for role, tid in tids.items():
        hist = samples[tid]
        row = dict(role=role, tid=tid, samples=hist.total())
        for label, control in (("stat", controls[role]), ("record", record)):
            for command, when in window.items():
                lag = control.times[command][1] - when
                row[f"{label}_{command}_lag_ns"] = lag
                check(0 <= lag <= duration // 100, "Perf 启停确认偏差超过正式窗口 1%")
        row.update(_counters(controls[role].d / "perf.csv"))
        stats.append(row)
        for (function, library), n in hist.most_common():
            leaves.append(
                dict(
                    role=role,
                    tid=tid,
                    function=function,
                    library=library,
                    samples=n,
                    total=hist.total(),
                    pct=100 * n / hist.total(),
                )
            )
    write(d / "perf-stat.csv", stats)
    write(d / "hotspots.csv", leaves)


@contextmanager
def collect(q, d, plan):
    """同步调用 q.launch 一次，从它已有的 Monitor 取得已识别的真实 TID。"""
    original = q.Monitor
    stop = Event()
    task = None

    class Monitor(original):
        def sample(self, folder, pub, worker):
            nonlocal task
            super().sample(folder, pub, worker)
            if (
                task is None
                and all(k in self.tasks for k in ROLES)
                and (d / "origin").is_file()
            ):
                check(folder == d, "监测目录和实验轮次不符")
                tids = {k: int(self.tasks[k].name) for k in ROLES}
                task = pool.submit(_record, d, tids, plan, stop)

    with ThreadPoolExecutor(max_workers=1) as pool:
        q.Monitor = Monitor
        try:
            yield
        finally:
            q.Monitor = original
            stop.set()
        check(task is not None, "Perf 未识别所有线程或未拿到发送计划")
        task.result()
