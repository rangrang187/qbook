"""同机 XPUB→SUB 机制实验。正式组全链路、固定计划、逐轮读回。"""

import argparse
import importlib
import json
import os
import platform
import random
import shutil
import time
from pathlib import Path

import numpy as np
from latency_analysis import check, stats
from transport_analysis import write

q = importlib.import_module("run-zmq")
audit = importlib.import_module("check-zmq")
ROOT = Path(__file__).resolve().parents[1]
CFG = json.loads((ROOT / "benchmarks/config/Transport-mechanisms.yaml").read_text())
BURST = 100  # 每 1 ms 同时计划发送 100 条；CFG['burst'] 存窗口时长


def policy(name, budget, diag, plan):
    parts = name.split("+")
    check(
        len(set(parts)) == len(parts)
        and set(parts) <= {"stock", *(f"V{i}" for i in range(7))},
        name,
    )
    if len(parts) > 1:
        check(
            not set(parts) & {"stock", "V0"}
            and len(set(parts) & {"V1", "V3", "V4", "V5"}) <= 1
            and len(set(parts) & {"V2", "V3"}) <= 1,
            "冲突的等待策略",
        )
    io = (
        "original"
        if name == "stock"
        else "both" if set(parts) & {"V2", "V3"} else "base"
    )
    feed = "spin" if set(parts) & {"V1", "V3"} else "block"
    if "V4" in parts:
        feed = "hybrid12" if budget == 12 else "hybrid"
    rx = budget if "V5" in parts else 0
    tx = ("diag" if diag else "on") if "V6" in parts else ("shadow" if diag else "off")

    def environment(role):
        if role == "publish":
            return dict(QT_TX=tx)
        return dict(
            QV_WAIT=feed,
            QM_RX_US=str(rx),
            QM_RX_DIAG=str(int(diag)),
            QM_RX_WARM=str(100000 + plan["warm"] * CFG["rate"]),
            QM_RX_N=str(plan["seconds"] * CFG["rate"]),
        )

    return io, feed, environment


def measure(result, folder, name, budget, feed):
    row = result["row"]
    row.update(
        variant=name,
        feed_mode=feed,
        budget_us=budget if set(name.split("+")) & {"V4", "V5"} else 0,
    )
    a = row["rate"] * row["warm"]
    ids = slice(a, a + row["n"])
    sent = np.memmap(folder / "send.bin", dtype="<i8", mode="r").reshape(-1, 2)[ids, 0]
    end = np.memmap(folder / "t10.bin", dtype="<i8", mode="r")[ids]
    latency = end - sent
    for k, v in stats(latency).items():
        if k != "n":
            row["send_book_" + k + "_us"] = v
    row.update(
        under1_pct=float(np.mean(latency < 1000) * 100),
        over1ms_ppm=float(np.mean(latency > 10**6) * 10**6),
        over1ms_n=int((latency > 10**6).sum()),
        under1_n=int((latency < 1000).sum()),
    )
    for win, chunk in zip(
        result["windows"], latency.reshape(-1, row["rate"] // 10), strict=True
    ):
        st = stats(chunk)
        win.update(
            send_book99_us=st["p99"],
            send_book999_us=st["p999"],
            over1ms_n=int((chunk > 10**6).sum()),
        )
    result["decomposition"] = audit.trace(row, folder)
    for kind in ["rx", "tx"]:
        f = folder / (kind + ".csv")
        if f.exists():
            (data,) = audit.read(f)
            result[kind] = data
    if row["phase"] == "diag" or "V6" in name:
        tx = result["tx"]
        check(
            int(tx["unsafe"]) == 0 and int(tx["candidates"]) > 0, "可写登记条件不成立"
        )
        if "V6" in name:
            check(int(tx["skipped"]) > 0, "发送优化未生效")
    if row["phase"] == "diag" or "V5" in name:
        rx = result["rx"]
        check(int(rx["rx_us"]) == (budget if "V5" in name else 0), "接收策略不符")
        if "V5" in name:
            check(int(rx["spins"]) > 0, "接收策略未生效")


def export(work, out):
    q.export(work, out)
    allrows = [json.loads(p.read_text()) for p in sorted(work.glob("*/*/result.json"))]
    for key in ("rx", "tx", "decomposition"):
        q.save_rows(
            out / (key + ".csv"),
            [dict(x[key], trial=x["row"]["trial"]) for x in allrows if key in x],
        )


def verify(work, out, env):
    rows = audit.read(out / "trials.csv")
    check(len(rows) == len(list(work.glob("*/*/trial.json"))), "有未完成的实验")
    scheduler = []
    totals = []
    breakdown = []
    spikes = []
    episodes = []
    for row in rows:
        d = work / row["trial"]
        check(
            row["lib_sha256"] == env["stock" if row["variant"] == "stock" else "mech"],
            "库身份不符",
        )
        check(
            audit.trace(row, d)
            == json.loads((d / "result.json").read_text())["decomposition"],
            "重算失败",
        )
        a = int(row["warm"]) * int(row["rate"])
        n = int(row["n"])
        ids = slice(a, a + n)
        sent = np.memmap(d / "send.bin", dtype="<i8", mode="r").reshape(-1, 2)[ids, 0]
        done = np.memmap(d / "t10.bin", dtype="<i8", mode="r")[ids]
        recv = np.memmap(d / "t2.bin", dtype="<i8", mode="r")[ids]
        delta = done - sent
        tail = audit.tail_indices(delta)
        # 将超过 1ms 的消息按连续序号分段，检查是否整批一起变慢。
        boundaries = np.flatnonzero(np.diff(np.r_[False, delta > 10**6, False]))
        burst = int(row["burst"])
        for left, right in boundaries.reshape(-1, 2):
            pos = slice(left, right)
            episodes.append(
                dict(
                    trial=row["trial"],
                    first_seq=int(100001 + a + left),
                    last_seq=int(100000 + a + right),
                    count=int(right - left),
                    batch_start_position=int(left % burst) + 1 if burst else "",
                    batch_end_position=int((right - 1) % burst) + 1 if burst else "",
                    batches=(
                        int((right - 1) // burst - left // burst + 1) if burst else ""
                    ),
                    send_span_us=(int(sent[right - 1]) - int(sent[left])) / 1000,
                    transport_mean_us=float((recv[pos] - sent[pos]).mean() / 1000),
                    market_mean_us=float((done[pos] - recv[pos]).mean() / 1000),
                    max_us=float(delta[pos].max() / 1000),
                )
            )
        # 先用实际发送到更新选出最慢千分之一，再拆分同一批消息。
        breakdown.append(
            dict(
                trial=row["trial"],
                n=len(tail),
                total_us=float(delta[tail].mean() / 1000),
                transport_us=float((recv[tail] - sent[tail]).mean() / 1000),
                market_us=float((done[tail] - recv[tail]).mean() / 1000),
            )
        )
        for i in tail:
            spikes.append(
                dict(
                    trial=row["trial"],
                    seq=int(100001 + a + i),
                    send_ns=int(sent[i]),
                    recv_ns=int(recv[i]),
                    book_ns=int(done[i]),
                    elapsed_ns=int(delta[i]),
                )
            )
        delta.sort()
        for k, quant in [("99", 990), ("999", 999)]:
            check(
                delta[(n * quant + 999) // 1000 - 1] / 1000
                == float(row["send_book" + k + "_us"]),
                "实际延迟重算失败",
            )
        check(
            np.searchsorted(delta, 1000) == int(row["under1_n"])
            and n - np.searchsorted(delta, 10**6, side="right")
            == int(row["over1ms_n"]),
            "阈值计数不符",
        )
        scheduler.extend(audit.schedule(row, d))
        totals.append(int(row["verified"]))
    q.save_rows(out / "scheduler.csv", scheduler)
    q.save_rows(out / "actual-tail.csv", breakdown)
    q.save_rows(out / "slowest.csv", spikes)
    q.save_rows(out / "episodes.csv", episodes)
    print(
        "核验轮数、总帧、计时帧", len(rows), sum(totals), sum(int(r["n"]) for r in rows)
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument(
        "phase", choices=["diag", "screen", "confirm", "burst", "sustain", "verify"]
    )
    parser.add_argument("variants", nargs="*")
    parser.add_argument("--budget", type=int, choices=[5, 12], default=5)
    parser.add_argument("--reps", type=int, nargs="+")
    a = parser.parse_args()
    tmp = a.work.resolve()
    out = a.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    work = tmp / "runs" / out.name
    work.mkdir(parents=True, exist_ok=True)
    q.runner.BIN = tmp / "b/benchmarks/latency/qbook_transport"
    check(
        "CMAKE_BUILD_TYPE:STRING=Release"
        in (tmp / "b/CMakeCache.txt").read_text().splitlines(),
        "不是Release",
    )
    libs = {"stock": tmp / "original/libzmq.so.5", "mech": tmp / "mech/libzmq.so.5"}
    env = dict(
        config=CFG,
        executable=q.digest(q.runner.BIN),
        production=q.digest(ROOT / "config/config.yaml"),
        workload=json.loads((ROOT / "benchmarks/config/E2E-baseline.yaml").read_text())[
            "workload"
        ],
        cpu=sorted(os.sched_getaffinity(0)),
        model=next(
            s
            for s in Path("/proc/cpuinfo").read_text().splitlines()
            if s.startswith("model name")
        ),
        host=platform.node(),
        kernel=platform.release(),
        **{k: q.digest(v) for k, v in libs.items()},
    )
    identity = work / "identity.json"
    if not identity.exists():
        check(not (out / "trials.csv").exists(), "不覆盖实验数据")
        identity.write_text(json.dumps(env))
        write(
            out / "environment.csv",
            [dict(key=k, value=json.dumps(v)) for k, v in env.items()],
        )
    check(json.loads(identity.read_text()) == env, "环境或二进制有变更")
    if a.phase == "verify":
        export(work, out)
        verify(work, out, env)
        return
    check(a.variants and len(set(a.variants)) == len(a.variants), "请明确版本")
    w, s, g, n = CFG[a.phase]
    plan = dict(warm=w, seconds=s, guard=g)
    rate = CFG["rate"]
    burst = BURST if a.phase == "burst" else 0
    for rep in a.reps or range(1, n + 1):
        order = a.variants[:]
        if a.phase == "confirm":
            if rep % 2 == 0:
                order.reverse()
        elif a.phase != "diag":
            random.Random(CFG["seed"] + rep + burst).shuffle(order)
        for name in order:
            io, feed, fn = policy(name, a.budget, a.phase == "diag", plan)
            d = work / f"{name}-{burst}" / f"{a.phase}-full-{rate}-{rep}"
            d.parent.mkdir(exist_ok=True)
            if (d / "result.json").exists():
                prior = json.loads((d / "result.json").read_text())["row"]
                check(prior["budget_us"] in (0, a.budget), "已有轮次预算不一致")
                continue
            check(shutil.disk_usage(tmp).free > 2**30, "临时磁盘空间不足")
            print(time.strftime("%T"), d.relative_to(work), flush=True)
            lib = libs["stock" if name == "stock" else "mech"]
            result = q.launch(
                d, lib, a.phase, "full", io, rate, burst, plan, mechanism=fn
            )
            measure(result, d, name, a.budget, feed)
            (d / "result.json").write_text(json.dumps(result, allow_nan=False))
            export(work, out)
            row = result["row"]
            print(
                row["status"],
                *(
                    round(row[k], 3)
                    for k in (
                        "send_book_mean_us",
                        "send_book99_us",
                        "send_book999_us",
                        "total_cpu",
                        "over1ms_ppm",
                    )
                ),
                flush=True,
            )
            if a.phase == "diag":
                print(result["rx"], result["tx"], flush=True)


if __name__ == "__main__":
    main()
