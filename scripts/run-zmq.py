"""固定 libzmq 4.3.5 副本。每轮重启两个进程，实际核对动态库、计划、线程和读回。"""

import argparse
import csv
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import random
import shutil
import time

import numpy as np
from latency_analysis import NS, due, stats
from transport_analysis import analyze, check, write
from variant_cpu import Observer, summarize_variant

ROOT = Path(__file__).resolve().parents[1]
CFG = json.loads((ROOT / "benchmarks/config/Transport-zmq.yaml").read_text())
spec = importlib.util.spec_from_file_location(
    "e2e", ROOT / "scripts/run-e2e-benchmarks.py"
)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Monitor(Observer):
    def __init__(self, target):
        super().__init__("free")
        self.target = target.resolve()
        self.verified = set()
        self.samples = []

    def sample(self, folder, pub, worker):
        super().sample(folder, pub, worker)
        ticks = []
        for proc in (pub, worker):
            path = Path("/proc") / str(proc.pid)
            try:
                if proc.pid not in self.verified:
                    libs = {
                        Path(line.split()[-1]).resolve()
                        for line in (path / "maps").read_text().splitlines()
                        if "/libzmq.so" in line
                    }
                    if libs:
                        check(libs == {self.target}, f"加载了错误的 libzmq {libs}")
                        self.verified.add(proc.pid)
                st = (path / "stat").read_text().rsplit(")", 1)[1].split()
                ticks.append(int(st[11]) + int(st[12]))
            except OSError:
                return
        self.samples.append((time.monotonic_ns(), sum(ticks)))

    def total(self, lo, hi):
        check(len(self.verified) == 2, "无法核实两个进程的 libzmq")
        window = [(t, n) for t, n in self.samples if lo <= t < hi]
        (a, b), (c, d) = window[0], window[-1]
        return 100 * NS * (d - b) / (c - a) / self.hz


def unpack(name):
    parts = name.split("+")
    check(len(set(parts)) == len(parts), "重复组合")
    wait, delivery, spin = "base", "base", 0
    for part in parts:
        if part in ("base", "original"):
            check(len(parts) == 1, "原版不能参与组合")
        elif part in ("first", "eight"):
            check(delivery == "base", "重复交付")
            delivery = part
        else:
            check(wait == "base", "重复等待")
            wait = part.rstrip("0123456789")
            spin = int(part[len(wait) :] or "0")
            check(wait in ("pub", "sub", "both") and spin in (0, 3, 12), "未知策略")
    return wait, delivery, spin


def launch(d, lib, phase, group, variant, r, burst, plan, *, mechanism=None):
    wait, delivery, spin = unpack(variant)

    def env(role):
        out = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("QL_", "QV_", "QZ_", "QM_RX_", "QT_TX", "QT_INJECT"))
        }
        out.update(
            QZ_DIR=str(d),
            QZ_ROLE="pub" if role == "publish" else group,
            QZ_WAIT=wait,
            QZ_DELIVERY=delivery,
            QZ_SPIN_US=str(spin),
            QL_BURST=str(burst),
            QL_STRIDE="0",
            QV_PATH="tcp",
            QV_WAIT="block",
            QZ_COUNT=str(r * sum(plan.values())),
            LD_PRELOAD=str(lib),
        )
        if mechanism is not None:
            out.update(mechanism(role))
        return out

    observer = Monitor(lib)
    runner.run(
        d, plan, r, "C" if group == "full" else "cal", observer=observer, child_env=env
    )
    origin = int((d / "origin").read_text())
    lo = origin + plan["warm"] * NS
    hi = lo + plan["seconds"] * NS
    result = analyze(d, CFG, record_entry=False, burst_size=burst)
    row = result["row"]
    row.update(summarize_variant(d, lo, hi, "free"))
    row.update(
        total_cpu=observer.total(lo, hi),
        variant=variant,
        trial=d.parent.name + "/" + d.name,
        lib_sha256=digest(lib),
        wait=wait,
        delivery=delivery,
        spin_us=spin,
        **plan,
    )
    check(
        all(row[k + "_cpu"] != "" for k in ("feed", "pub", "pub_io", "sub_io")),
        "CPU数据缺失",
    )
    with (d / "publisher.csv").open() as f:
        row["empty_polls"] = int(next(csv.DictReader(f))["empty_polls"])
    if variant != "original":
        for name, task in (("pub", "pub_io"), (group, "sub_io")):
            with (d / (name + "-active.csv")).open() as f:
                (active,) = csv.DictReader(f)
            check(
                active["tid"] == observer.tasks[task].name
                and active["wait"] == wait
                and active["delivery"] == delivery
                and int(active["spin_us"]) == spin
                and int(active["poll"])
                == (wait in ("both", "pub" if name == "pub" else "sub"))
                and int(active["early"]) == (name != "pub" and delivery != "base"),
                "策略或线程不符合计划",
            )
            with (d / (name + "-counts.csv")).open() as f:
                (counts,) = csv.DictReader(f)
            check(
                counts["tid"] == active["tid"]
                and (int(counts["zero_polls"]) > 0) == bool(int(active["poll"])),
                "轮询计数与配置不符",
            )
            row.update({task + "_" + k: int(v) for k, v in counts.items()})
        if burst and delivery != "base":
            check(row["sub_io_early_flush"] > 0, "没有检测到提前发布")
    if phase == "diagnose":
        from zmq_probe import summarize

        result["probe"] = dict(
            trial=row["trial"],
            variant=variant,
            burst=burst,
            **summarize(d, origin, r, plan["warm"], plan["seconds"]),
        )
    for k in ("mean", "p50", "p99", "p999", "max"):
        row["plan_recv" + k.removeprefix("p") + "_us"] = result["stats"]["scheduled"][k]
    if group == "full":
        book_stats(result, d, r, burst, origin, lo, hi)
    for w in result["windows"]:
        w["trial"] = row["trial"]
    return result


def burst_profile(trial, delta, r, burst):
    check(r % burst == 0 and len(delta) % burst == 0, "突发组不完整")
    v = delta.reshape(-1, burst)
    check(np.all(v[:, 1:] >= v[:, :-1]), "同批行情完成顺序异常")
    p50, p95 = np.quantile(v, [0.5, 0.95], axis=0, method="inverted_cdf") / 1000
    positions = [
        dict(trial=trial, position=i + 1, p50_us=float(p50[i]), p95_us=float(p95[i]))
        for i in range(burst)
    ]
    return positions, dict(
        first95_us=float(p95[0]),
        last95_us=float(p95[-1]),
        spill_pct=float(100 * np.mean(v[:, -1] >= burst * NS // r)),
        bursts=len(v),
        last_max_us=float(v[:, -1].max() / 1000),
    )


def book_stats(result, d, r, burst, origin, lo, hi):
    row = result["row"]
    start = row["warm"] * r
    stop = start + row["n"]
    due_ns = origin + due(np.arange(start, stop), r, burst)
    book = np.memmap(d / "t10.bin", dtype="<i8", mode="r")
    recv = np.memmap(d / "t2.bin", dtype="<i8", mode="r")
    delta = book[start:stop] - due_ns
    check(len(list(d.glob("parquet/*/*.parquet"))) == 5, "Parquet 输出不完整")
    for k, val in stats(delta).items():
        if k != "n":
            row["plan_book" + k.removeprefix("p") + "_us"] = val
    edges = np.arange(lo, hi + 1, NS, dtype=np.int64)
    added = np.memmap(d / "add.bin", dtype="<i8", mode="r") & ((1 << 62) - 1)
    for label, arr in (("book", book), ("added", added)):
        count = np.diff(np.searchsorted(arr, edges))
        result["counts"][label] = count.tolist()
        row[label + "_s"] = float(count.mean())
        if abs(count.mean() - r) > max(1, r * 0.01):
            row["status"] = "OFF_TARGET"
    # 只统计业务阶段之间未完成的记录，不能用差值冒充 SPSC 实时深度。
    for tag, source, destination in (
        ("recv_book", recv, book),
        ("book_add", book, added),
    ):
        visible = source[start:stop]
        row[tag + "_peak"] = int(
            np.max(
                np.arange(start + 1, stop + 1)
                - np.searchsorted(destination, visible, side="right")
            )
        )

    row["send_book_p50_us"] = result["stats"]["send_book"]["p50"]
    row["send_book_mean_us"] = result["stats"]["send_book"]["mean"]
    for block, window in zip(delta.reshape(-1, r // 10), result["windows"]):
        v = stats(block)
        window.update(
            plan_book99_us=v["p99"],
            plan_book999_us=v["p999"],
            plan_book_max_us=v["max"],
        )
    if burst:
        result["positions"], extra = burst_profile(row["trial"], delta, r, burst)
        row.update(extra)


def save_rows(path, rows):
    if not rows:
        return
    fields = list(dict.fromkeys(k for row in rows for k in row))
    write(path, [{k: row.get(k, "") for k in fields} for row in rows])


def export(work, output):
    rows = [json.loads(p.read_text()) for p in sorted(work.glob("*/*/result.json"))]
    save_rows(output / "trials.csv", [x["row"] for x in rows])
    save_rows(output / "windows.csv", [w for x in rows for w in x["windows"]])
    save_rows(
        output / "positions.csv", [w for x in rows for w in x.get("positions", [])]
    )
    save_rows(
        output / "probes.csv",
        [
            {**x["probe"], "variant": x["row"]["variant"], "burst": x["row"]["burst"]}
            for x in rows
            if "probe" in x
        ],
    )
    save_rows(
        output / "rates.csv",
        [
            dict(
                trial=x["row"]["trial"],
                second=j,
                **{k: v[j] for k, v in x["counts"].items()},
            )
            for x in rows
            for j in range(x["row"]["seconds"])
        ],
    )
    batches = []
    for p in sorted(work.glob("*/*/qz-batches.csv")):
        if (p.parent / "result.json").exists():
            with p.open() as f:
                batches.extend(
                    dict(trial=str(p.parent.relative_to(work)), **x)
                    for x in csv.DictReader(f)
                )
    save_rows(output / "batches.csv", batches)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("work", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument(
        "phase", choices=["control", "diagnose", "screen", "final", "edge", "confirm"]
    )
    p.add_argument("variants", nargs="+")
    p.add_argument("--bursts", type=int, nargs="+")
    p.add_argument("--reps", type=int, nargs="+")
    a = p.parse_args()
    tmp = a.work.resolve()
    runner.BIN = tmp / "b/benchmarks/latency/qbook_transport"
    check(
        "CMAKE_BUILD_TYPE:STRING=Release"
        in (tmp / "b/CMakeCache.txt").read_text().splitlines(),
        "需要 Release",
    )
    output = a.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    work = tmp / "runs" / output.name
    work.mkdir(exist_ok=True, parents=True)
    libs = {kind: tmp / kind / "libzmq.so.5" for kind in ("original", "main", "probe")}
    identity = dict(
        config=CFG,
        binary=digest(runner.BIN),
        production=digest(ROOT / "config/config.yaml"),
        host=platform.node(),
        kernel=platform.release(),
        cpu=sorted(os.sched_getaffinity(0)),
        workload=json.loads((ROOT / "benchmarks/config/E2E-baseline.yaml").read_text())[
            "workload"
        ],
        **{k: digest(lib) for k, lib in libs.items()},
    )
    check(
        len(set(a.variants)) == len(a.variants)
        and (a.phase != "diagnose" or "original" not in a.variants),
        "诊断库或方案错误",
    )
    check(not a.bursts or set(a.bursts) <= set(CFG["bursts"]), "不支持的突发规模")
    if (work / "identity.json").exists():
        check(
            json.loads((work / "identity.json").read_text()) == identity,
            "实验环境已变化",
        )
    else:
        check(not (output / "trials.csv").exists(), "拒绝覆盖已有数据")
        (work / "identity.json").write_text(json.dumps(identity))
        write(
            output / "environment.csv",
            [dict(key=k, value=json.dumps(v)) for k, v in identity.items()],
        )
    w, s, g, n = CFG[a.phase]
    group = "iso" if a.phase in ("control", "diagnose", "screen") else "full"
    rates = CFG["edge_rates"] if a.phase == "edge" else [CFG["rate"]]
    bursts = a.bursts or ([0] if a.phase == "edge" else CFG["bursts"])
    for rep in a.reps or range(1, n + 1):
        for r in rates:
            for burst in bursts:
                variants = a.variants.copy()
                if a.phase == "confirm":
                    if rep % 2 == 0:
                        variants.reverse()
                else:
                    random.Random(42 + rep + burst + r).shuffle(variants)
                for v in variants:
                    unpack(v)
                    d = work / f"{v}-{burst}" / f"{a.phase}-{group}-{r}-{rep}"
                    d.parent.mkdir(exist_ok=True)
                    if (d / "result.json").exists():
                        continue
                    check(shutil.disk_usage(tmp).free > 2**30, "临时磁盘不足")
                    print(time.strftime("%T"), d.relative_to(work), flush=True)
                    lib = libs[
                        (
                            "original"
                            if v == "original"
                            else "probe" if a.phase == "diagnose" else "main"
                        )
                    ]
                    result = launch(
                        d,
                        lib,
                        a.phase,
                        group,
                        v,
                        r,
                        burst,
                        dict(warm=w, seconds=s, guard=g),
                    )
                    (d / "result.json").write_text(json.dumps(result, allow_nan=False))
                    export(work, output)
                    x = result["row"]
                    print(
                        x["status"],
                        *(
                            round(x[k], 3)
                            for k in ("mean_us", "p99_us", "p999_us", "total_cpu")
                        ),
                        x.get("plan_book99_us", ""),
                        flush=True,
                    )


if __name__ == "__main__":
    main()
