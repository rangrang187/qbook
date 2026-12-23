"""通信对照实验的线程放置与调度采样。所有时间戳使用 CLOCK_MONOTONIC。"""

import csv
import os
import time
from pathlib import Path

from transport_cpu import Sampler, summarize


ROLES = ("pub", "pub_io", "sub_io", "feed")
FIELDS = ("role", "tid", "time_ns", "policy", "pin_cpu", "allowed",
          "rq_ns", "migrations")


def placement(policy):
    """只使用当前 cpuset 允许的 CPU，物理核关系按客户机报告的拓扑判断。"""
    if policy == "free":
        return {}
    if policy not in ("split", "sibling"):
        raise ValueError(f"未知绑核策略 {policy}")
    groups = {}
    for cpu in sorted(os.sched_getaffinity(0)):
        path = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list")
        groups.setdefault(path.read_text().strip(), []).append(cpu)
    cores = list(groups.values())
    if len(cores) < 4:
        raise RuntimeError("需要至少 4 个可用物理核")
    # 两组共用同一分配顺序，即使只有一个核允许两条 SMT 线程。
    pair = next((c for c in cores[2:] + cores[:2] if len(c) > 1), None)
    if pair:
        cores.remove(pair)
        cores.insert(2, pair)
    pins = dict(zip(ROLES, (core[0] for core in cores)))
    if policy == "sibling":
        if not pair:
            raise RuntimeError("当前 cpuset 没有可用的 SMT 同核线程对")
        pins["feed"] = pair[1]
    return pins


def _counters(task):
    try:
        wait = int((task / "schedstat").read_text().split()[1])
    except (OSError, ValueError, IndexError):
        wait = ""
    migrations = ""
    try:
        for line in (task / "sched").read_text().splitlines():
            key, _, value = line.partition(":")
            if key.strip() == "se.nr_migrations":
                migrations = int(value)
                break
    except (OSError, ValueError):
        pass
    return wait, migrations


class Observer(Sampler):
    """每轮创建一次。只给已启动的四条热路径线程绑核，以免生成器继承掩码。"""

    def __init__(self, policy):
        super().__init__()
        self.policy = policy
        self.pins = placement(policy)
        self.applied = False
        self.scheduling = []

    def sample(self, folder, pub, worker):
        super().sample(folder, pub, worker)
        if self.pins and not self.applied:
            if not (folder / "origin").exists() or not self.pins.keys() <= self.tasks.keys():
                return
            for role, cpu in self.pins.items():
                task = self.tasks[role]
                if not task.is_dir():
                    raise RuntimeError(f"{role} 绑核前已经退出")
                os.sched_setaffinity(int(task.name), {cpu})
            self.applied = True
        for role in ROLES:
            task = self.tasks.get(role)
            if task is None:
                continue
            try:
                mask = sorted(os.sched_getaffinity(int(task.name)))
            except ProcessLookupError:
                continue
            wait, migrations = _counters(task)
            now = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
            self.scheduling.append((role, task.name, now, self.policy, self.pins.get(role, ""),
                                    ",".join(map(str, mask)), wait, migrations))

    def save(self, folder):
        super().save(folder)
        with (folder / "scheduling.csv").open("x", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(FIELDS)
            writer.writerows(self.scheduling)


def summarize_variant(folder, lo, hi, policy):
    """窗内差分，缺失计数留空。绑核需要预热、测量及保护窗口的掩码证据。"""
    result = summarize(folder, lo, hi)
    samples = {role: [] for role in ROLES}
    with (folder / "scheduling.csv").open() as stream:
        for row in csv.DictReader(stream):
            if row["policy"] != policy:
                raise ValueError("采样与分析的绑核策略不一致")
            row["time_ns"] = int(row["time_ns"])
            samples[row["role"]].append(row)
    ok = True
    for role, rows in samples.items():
        result[role + "_pin_cpu"] = ""
        result[role + "_rq_ms_s"] = ""
        result[role + "_migrations_s"] = ""
        window = [r for r in rows if lo <= r["time_ns"] < hi]
        if policy != "free":
            before = [r for r in rows if r["time_ns"] < lo]
            after = [r for r in rows if r["time_ns"] >= hi]
            if not before or not after or len(window) < 2:
                ok = False
            else:
                first = before[-1]
                pin = first["pin_cpu"]
                ok &= bool(pin) and all(
                    r["tid"] == first["tid"] and r["allowed"] == r["pin_cpu"] == pin
                    for r in [first, *window, after[0]]
                )
                if pin:
                    result[role + "_pin_cpu"] = int(pin)
        if len(window) < 2 or len({r["tid"] for r in window}) != 1:
            continue
        start, end = window[0], window[-1]
        span = (end["time_ns"] - start["time_ns"]) / 1e9
        for field, key, scale in (("rq_ns", "_rq_ms_s", 1e6), ("migrations", "_migrations_s", 1)):
            if not start[field] or not end[field] or span <= 0:
                continue
            diff = int(end[field]) - int(start[field])
            # 内核未启用调度延迟记账时，schedstat 第二列可能恒为零。
            if diff >= 0 and (field != "rq_ns" or int(end[field]) > 0):
                result[role + key] = diff / span / scale
    result["affinity_ok"] = int(ok)
    return result
