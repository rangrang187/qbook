"""在仓库外的已冻结的测量库间切换。每次只跑一对进程，保留所有轮次和完成状态。"""

import argparse
from contextlib import nullcontext
import path_perf
import importlib
import json
import os
from pathlib import Path
import random
import shutil
import time

from latency_analysis import check
import path_probe

m = importlib.import_module("run-mechanisms")
q = m.q
audit = m.audit
ROOT = Path(__file__).resolve().parents[1]
CFG = json.loads((ROOT / "benchmarks/config/Transport-path.yaml").read_text())


def options(name, phase):
    params = dict(
        V7="off",
        WAIT_US="12",
        EVERY="32",
        V8="0",
        V9="0",
        V10="A",
        DIAG=str(int(phase == "memory")),
    )
    seen = set()
    for part in name.split("+"):
        diff = CFG["profiles"][part]
        check(not seen.intersection(diff) and (diff or part == name), "策略冲突")
        seen.update(diff)
        params.update(diff)
    return params


def verify_path(d, row, params):
    data = {}
    for kind in ("v7", "v8", "v9", "v10", "notify"):
        (v,) = audit.read(d / (kind + ".csv"))
        data[kind] = v
    a, b, c, e, notify = data.values()
    check(
        a["mode"] == params["V7"]
        and a["every"] == params["EVERY"]
        and a["wait_us"] == params["WAIT_US"],
        "V7 参数",
    )
    check((int(a["armed"]) > 0) == (params["V7"] != "off"), "V7 未激活")
    if a["mode"] in ("B", "C"):
        check(int(a["armed"]) == int(a["hits"]) + int(a["empty"]), "通知确认")
    elif a["mode"] == "D":
        check(
            0 < int(a["polls"]) <= int(a["turns"]) * int(a["every"]) and int(a["hits"]) > 0,
            "D 未轮询",
        )
    check(b["limit"] == params["V8"] and int(b["starts"]) > 0, "V8 参数")
    if int(b["limit"]) and row["burst"]:
        check(int(b["limited"]) > 0, "V8 在突发中没有命中上限")
    check(
        c["limit"] == params["V9"] and c["diag"] == params["DIAG"] and int(c["calls"]) > 0,
        "V9 参数",
    )
    check(int(c["borrowed"]) + int(c["spill"]) == row["verified"], "解码帧数与读回不符")
    check(int(c["calls"]) == sum(int(c[k]) for k in ("reuse", "allocs", "hits")), "取块计数")
    check(e["mode"] == params["V10"] and int(e["total"]) == row["verified"], "V10 配置")
    if e["mode"] != "A":
        check(e["acquired"] == e["returned"] == e["total"], "槽未归还")
    check(row["verified"] == int(notify["flush_total"]), "XPUB 交付计数")
    check(0 <= int(notify["notify_timed"]) <= row["n"], "通知计数")
    return data


def trial(tmp, name, phase, rep, burst, plan, rate, index):
    d = tmp / "runs/path" / f"{name}-{burst}" / f"{phase}-full-{rate}-{rep}"
    d.parent.mkdir(parents=True, exist_ok=True)
    libtype = {"REF": "mech", "TRACE": "trace"}.get(name, "path")
    params = options(name, phase)
    if phase == "parts":
        check(libtype == "path" and params["V10"] == "A", "诊断帧要求使用原始逐笔复制路径")
        libtype = "parts"
    lib = tmp / libtype / "libzmq.so.5"
    q.runner.BIN = tmp / ("newexe" if libtype in ("path", "parts") else "oldexe")
    if (d / "result.json").exists():
        old = json.loads((d / "result.json").read_text())
        prior = old["row"]
        check(
            prior["variant"] == name and prior["trial"] == d.parent.name + "/" + d.name,
            "已有轮次身份不一致",
        )
        check(prior.get("exe_sha256") == q.digest(q.runner.BIN), "已有可执行文件身份不一致")
        if libtype in ("path", "parts"):
            verify_path(d, prior, params)
        check(
            all(prior[k] == v for k, v in plan.items())
            and prior["lib_sha256"] == q.digest(lib),
            "已有轮次不同",
        )
        return
    check(not d.exists(), "保留未完成的实验，请另起轮次")
    check(
        shutil.disk_usage(tmp).free
        > 500 * 2**20
        + int(rate * sum(plan.values()) * (250 if libtype in ("trace", "parts") else 85)),
        "磁盘余量不足，先复核和归档",
    )
    io, feed, fn = m.policy("V3+V6", 12, False, plan)

    def env(role):
        return {
            **fn(role),
            **{"QP_" + k: v for k, v in params.items()},
            "QP_DIR": str(d),
            "QP_SKIP": str(100000 + rate * plan["warm"]),
            "QP_N": str(rate * plan["seconds"]),
        }

    print(time.strftime("%T"), d.parent.name, d.name, flush=True)
    ts = time.time_ns()
    with path_perf.collect(q, d, plan) if phase == "perf" else nullcontext():
        result = q.launch(d, lib, phase, "full", io, rate, burst, plan, mechanism=env)
    # V8 触顶即写，不检查空队列，可能没有可跳过的 EPOLLOUT。
    m.measure(result, d, "V3" if params["V8"] != "0" else "V3+V6", 12, feed)
    row = result["row"]
    check(int(result["tx"]["unsafe"]) == 0, "不安全的可写登记")
    row.update(variant=name, exe_sha256=q.digest(q.runner.BIN), started_ns=ts, order=index)
    if libtype in ("path", "parts"):
        result.update(verify_path(d, row, params))
    if name == "TRACE" or phase == "parts":
        result["segments"] = path_probe.summarize(d, row)
    (d / "result.json").write_text(json.dumps(result, allow_nan=False))
    print(
        row["status"],
        *(
            round(row[k], 3)
            for k in ("mean_us", "p99_us", "p999_us", "send_book_mean_us", "total_cpu")
        ),
        flush=True,
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("tmp", type=Path)
    p.add_argument("phase", choices=[k for k, v in CFG.items() if isinstance(v, list)])
    p.add_argument("profiles", nargs="+")
    p.add_argument("--reps", nargs="+", type=int)
    p.add_argument("--burst", type=int, default=0, choices=(0, 100, 1000))
    p.add_argument("--rate", type=int, default=CFG["rate"])
    a = p.parse_args()
    check(
        "CMAKE_BUILD_TYPE:STRING=Release"
        in (a.tmp / "b/CMakeCache.txt").read_text().splitlines(),
        "非 Release",
    )
    check(len(set(a.profiles)) == len(a.profiles), "重复版本")
    check(not any(k.startswith("QP_") for k in os.environ), "请移除外部 QP 参数")
    w, s, g, n = CFG[a.phase]
    for rep in a.reps or range(1, n + 1):
        order = a.profiles[:]
        # 三方确认按轮旋转起点，让每种方案各占一次第一、第二和第三位置。
        if a.phase == "confirm" and len(order) == 3:
            offset = (rep - 1) % len(order)
            order = order[offset:] + order[:offset]
        elif a.phase in ("probe", "confirm", "sustain", "perf", "memory", "parts"):
            if rep % 2 == 0:
                order.reverse()
        else:
            random.Random(CFG["seed"] + rep + a.burst).shuffle(order)
        for i, name in enumerate(order):
            trial(
                a.tmp.resolve(),
                name,
                a.phase,
                rep,
                a.burst,
                dict(warm=w, seconds=s, guard=g),
                a.rate,
                i,
            )


if __name__ == "__main__":
    main()
