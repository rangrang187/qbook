"""在固定 V7D128 上逐轮比较 V11、V12。只给接收子进程设置新预算。"""

import argparse
from contextlib import nullcontext
import fcntl
import json
import os
from pathlib import Path
import random
import shutil
import time

from latency_analysis import check
import path_analysis as pa
import path_perf
import rx_results

run = pa.run
q = run.q
CFG = json.loads((pa.ROOT / "benchmarks/config/Transport-receive.yaml").read_text())


def budgets(name):
    keys = name.split("+")
    if len(keys) == 2:
        check(
            keys[0] in ("B", "C8", "C32", "C128") and keys[1] in ("T1", "T4", "F1", "F4"),
            "不兼容的组合",
        )
    else:
        check(len(keys) == 1 and name in CFG["budgets"], "不存在的配置")
    return tuple(map(sum, zip(*(CFG["budgets"][k] for k in keys), strict=True)))


def sequence(phase, names, rep, burst):
    check(len(names) == len(set(names)), "重复配置")
    if phase == "pool" or "Pool2" in names:
        check(phase == "pool" and names == ["C128+T1", "Pool2"] and not burst, "备用缓冲仅诊断")
        return names if rep % 2 else names[::-1]
    if any(n in ("IOn", "IOff") for n in names):
        check(phase == "parts" and names == ["IOn", "IOff"], "EPOLLIN 仅诊断")
        return names if rep % 2 else names[::-1]
    if phase == "confirm":
        check(
            names[0] == "D128" and len(names) == 4 and names[3] == names[1] + "+" + names[2],
            "四格身份",
        )
        check(len(names) == 4 and rep in (1, 2, 3, 4), "确认轮需要四组")
        return [names[int(i)] for i in CFG["balanced_order"][rep - 1]]
    if phase == "aa":
        check(names == ["D128", "AA", "REF"], "A/A 应连续运行")
        return names if rep % 2 else names[::-1]
    if phase in ("screen", "burst", "parts"):
        names = names[:]
        random.Random(CFG["seed"] + rep + burst).shuffle(names)
        return names
    return names if rep % 2 else names[::-1]


def execute(tmp, out, name, phase, rep, burst, index):
    every, attempt, drain = budgets(name)
    w, s, g, _ = CFG["windows"][phase]
    rate = CFG["rate"]
    plan = dict(warm=w, seconds=s, guard=g)
    d = tmp / "runs/receive" / f"{name}-{burst}" / f"{phase}-full-{rate}-{rep}"
    d.parent.mkdir(parents=True, exist_ok=True)
    libname = "path" if name == "REF" else "parts" if phase == "parts" else "rx"
    if name in ("IOn", "IOff"):
        libname = "interest"
    lib = tmp / libname / "libzmq.so.5"
    q.runner.BIN = tmp / "newexe"
    frozen = dict(
        lib_sha256=q.digest(lib),
        exe_sha256=q.digest(q.runner.BIN),
        variant=name,
        order=index,
        library=libname,
        every=every,
        attempt=attempt,
        drain=drain,
    )
    if (d / "checked.json").exists():
        row = json.loads((d / "checked.json").read_text())["row"]
        check(all(row[k] == v for k, v in {**frozen, **plan}.items()), "旧结果条件不同")
        check(
            row["rate"] == rate
            and row["phase"] == phase
            and row["rep"] == rep
            and row["burst"] == burst,
            "旧结果窗口不同",
        )
        rx_results.archive(tmp, d, out, row)
        return
    profile = CFG["base"] + ("+R2" if name == "Pool2" else "")
    params = run.options(profile, phase)
    if not (d / "result.json").exists():
        check(not d.exists(), "目录中有未完成的轮次，请先核实")
        check(
            shutil.disk_usage(tmp).free
            > 500 * 2**20 + rate * (w + s + g + 1) * (550 if phase == "parts" else 160),
            "可用磁盘不足，保留全部已完成及异常证据",
        )
        io, feed, policy = run.m.policy("V3+V6", 12, False, plan)

        def env(role):
            opts = dict(
                **policy(role),
                **{"QP_" + k: v for k, v in params.items()},
                QP_DIR=str(d),
                QP_SKIP=str(100000 + rate * w),
                QP_N=str(rate * s),
            )
            if role != "publish" and name != "REF":
                opts.update(
                    QR_EVERY=str(every),
                    QT_TRY=str(attempt),
                    QT_DRAIN=str(drain),
                    QR_LOG=str(d / "handoff.json"),
                    QT_LOG=str(d / "tcp.json"),
                )
                if libname == "interest":
                    opts["QT_INTEREST"] = "on" if name == "IOn" else "off"
            return opts

        ts = time.time_ns()
        print(time.strftime("%T", time.gmtime()), d.parent.name, d.name, flush=True)
        with path_perf.collect(q, d, plan) if phase == "perf" else nullcontext():
            obj = q.launch(d, lib, phase, "full", io, rate, burst, plan, mechanism=env)
        run.m.measure(obj, d, "V3+V6", 12, feed)
        row = obj["row"]
        check(row["lib_sha256"] == frozen["lib_sha256"], "非预期动态库")
        row.update(started_ns=ts, **frozen)
        obj.update(run.verify_path(d, row, params))
        (d / "result.json").write_text(json.dumps(obj, allow_nan=False))
    check(
        all(json.loads((d / "result.json").read_text())["row"][k] == v for k, v in frozen.items()),
        "未核验的旧轮次不兼容",
    )
    obj = pa.inspect(tmp, d, library=libname, profile=profile)
    row = obj["row"]
    if name != "REF":
        rx_results.counters(d, row)
    if phase == "parts":
        import rx_probe

        rx_probe.summarize(d, obj)
    rx_results.validate(d, obj)
    (d / "checked.tmp").write_text(json.dumps(obj, allow_nan=False))
    (d / "checked.tmp").replace(d / "checked.json")
    rx_results.archive(tmp, d, out, row)
    print(
        row["status"],
        *(
            round(row[k], 3)
            for k in (
                "mean_us",
                "p99_us",
                "p999_us",
                "send_book_mean_us",
                "send_book999_us",
                "total_cpu",
            )
        ),
        row["over1ms_n"],
        flush=True,
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("tmp", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("phase", choices=CFG["windows"])
    p.add_argument("profiles", nargs="+")
    p.add_argument("--burst", type=int, choices=(0, 100, 1000), default=0)
    p.add_argument("--reps", type=int, nargs="+")
    a = p.parse_args()
    tmp, out = a.tmp.resolve(), a.out.resolve()
    check(
        not tmp.is_relative_to(pa.ROOT)
        and not out.is_relative_to(tmp)
        and "CMAKE_BUILD_TYPE:STRING=Release"
        in (tmp / "b/CMakeCache.txt").read_text().splitlines(),
        "仅临时 Release 构建",
    )
    check(not any(k.startswith(("QR_", "QP_", "QT_")) for k in os.environ), "外部策略冲突")
    check(
        (not a.burst or a.phase in ("burst", "parts")) and (a.phase != "burst" or a.burst),
        "突发条件冲突",
    )
    out.mkdir(parents=True, exist_ok=True)
    with (tmp / "serial.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for rep in a.reps or range(1, CFG["windows"][a.phase][-1] + 1):
            for i, name in enumerate(sequence(a.phase, a.profiles, rep, a.burst)):
                execute(tmp, out, name, a.phase, rep, a.burst, i)
            rx_results.export(tmp, out, CFG)


if __name__ == "__main__":
    main()
