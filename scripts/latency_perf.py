"""复用 Writer 的线程级 perf 采集和折叠栈，独立执行一次 E2E 诊断。"""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from threading import Event
import time

from writer_plot import flame
from writer_profile import Profile, collapse


def draw_flame(d, stage):
    """保留原始符号，替换 Writer 绘图器硬编码的根帧。"""
    if stage not in {"book", "feed", "writer"}:
        raise ValueError("未知业务线程")
    flame(d)
    svg = d / "flame.svg"
    text = svg.read_text()
    if "Writer · cycles:u" not in text:
        raise ValueError("火焰图根帧格式发生变化")
    svg.write_text(
        text.replace("Writer · cycles:u", f"{stage.title()} · cycles:u").replace(
            'font-weight="bold">', f'font-weight="bold">{stage.title()} · ', 1
        )
    )


def _capture(d, plan, mode, stage, stopped):
    tid_path, origin_path = d / f"tid-{stage}", d / "origin"
    timeout = time.monotonic() + 45
    while not (tid_path.exists() and origin_path.exists()):
        if stopped.wait(0.005) or time.monotonic() > timeout:
            raise RuntimeError("未取得业务线程 TID 或发送时钟")
    tid = int(tid_path.read_text())
    if tid <= 0:
        raise ValueError("无效 TID")
    start = int(origin_path.read_text()) + int(plan["warm"]) * 10**9
    stop = start + int(plan["seconds"]) * 10**9
    intervals = {"enable": start, "disable": stop}
    target = dict(stage=stage, tid=tid, mode=mode, planned_ns=intervals)
    meta = d / "perf-target.json"
    meta.write_text(json.dumps(target))
    profile = Profile(d, mode, tid)
    try:
        for command, due in intervals.items():
            if stopped.wait(max(0, (due - time.monotonic_ns()) / 1e9)):
                raise RuntimeError("业务线程过早退出")
            profile.switch(command)
    finally:
        profile.close()
    target["ack_delay_ns"] = {k: profile.times[k][1] - v for k, v in intervals.items()}
    meta.write_text(json.dumps(target, indent=2))
    if profile.times["enable"][1] >= stop:
        raise RuntimeError("perf 启用过晚，未覆盖测量窗")
    if mode == "record":
        collapse(d)
        draw_flame(d, stage)


def run_profile(runner, d, plan, rate, mode, stage="book"):
    """主线程按 E2E 的顺序启动、校验和终止服务。观察线程仅控制 perf。"""
    d = Path(d)
    if d.exists():
        raise FileExistsError(d)
    if mode not in {"stat", "cache", "record"} or stage not in {
        "book",
        "feed",
        "writer",
    }:
        raise ValueError("不支持的 perf 模式或业务线程")
    stopped = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(_capture, d, plan, mode, stage, stopped)
        try:
            result = runner.run(d, plan, rate, "C")
        finally:
            stopped.set()
        job.result()
    return result
