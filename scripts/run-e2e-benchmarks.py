"""逐轮运行 Linux MBO 实验。显式选择阶段，原始证据存入排他目录。"""

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "build/release/qbook_e2e_bench"
CONFIG = ROOT / "benchmarks/config/E2E-baseline.yaml"
PRODUCTION = ROOT / "config/config.yaml"


def proc(base):
    stat = (base / "stat").read_text().rsplit(")", 1)[1].split()
    status = dict(
        line.split(":", 1) for line in (base / "status").read_text().splitlines()
    )
    return [
        sum(int(s) for s in stat[11:13]),
        int(status["voluntary_ctxt_switches"]),
        int(status["nonvoluntary_ctxt_switches"]),
        int(status["VmRSS"].split()[0]),
    ]


def sample(d, pub, worker):
    row = {"time": time.monotonic_ns()}
    service = Path("/proc") / str(worker.pid)
    sources = {"publisher": Path("/proc") / str(pub.pid), "service": service}
    for f in d.glob("tid-*"):
        sources[f.name[4:]] = service / "task" / f.read_text().strip()
    if len(sources) != 6:
        return
    for name, path in sorted(sources.items()):
        for field, value in zip(
            ("ticks", "voluntary", "involuntary", "rss_kib"), proc(path)
        ):
            row[name + "_" + field] = value
    io = dict(line.split(":") for line in (service / "io").read_text().splitlines())
    row["write_bytes"] = int(io["write_bytes"])
    dev = d.stat().st_dev
    disk = Path(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}/stat")
    row["device_bytes"] = (
        int(disk.read_text().split()[6]) * 512 if disk.exists() else -1
    )
    ticks = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
    row["steal"], row["total"] = ticks[7], sum(ticks)
    return row


def run(d, plan, rate, mode, *, observer=None, child_env=None):
    d.mkdir()
    shutil.copyfile(PRODUCTION, d / "production.yaml")
    args = [
        str(rate),
        str(plan["warm"]),
        str(plan["seconds"]),
        str(plan["guard"]),
        mode,
    ]
    meta = dict(
        rate=rate,
        warm=plan["warm"],
        seconds=plan["seconds"],
        guard=plan["guard"],
        mode=mode,
        args=args,
        status="RUNNING",
    )
    procs = []

    def launch(role):
        with (d / (role + ".log")).open("xb") as log:
            env = child_env(role) if child_env else None
            p = subprocess.Popen([BIN, role, *args], cwd=d, stdout=log, stderr=log, env=env)
        procs.append(p)
        return p

    def save():
        (d / "trial.json").write_text(json.dumps(meta, indent=2))

    save()
    try:
        start = time.monotonic()
        pub = launch("publish")
        while not (d / "endpoint").exists():
            if pub.poll() is not None or time.monotonic() - start > 15:
                raise RuntimeError("XPUB 启动失败")
            time.sleep(0.01)
        w = launch("receive" if mode == "cal" else "service")
        end = start + sum(int(s) for s in args[1:4]) + 50
        with (d / "resources.csv").open("x") as f:
            next_sample, out = start, None
            next_observation = start
            while any(p.poll() is None for p in procs):
                if time.monotonic() > end:
                    raise TimeoutError("超时")
                if observer is not None and time.monotonic() >= next_observation:
                    observer.sample(d, pub, w)
                    next_observation = time.monotonic() + 0.1
                if (
                    mode == "C" and observer is None
                    and time.monotonic() >= next_sample
                    and not (d / "received").exists()
                ):
                    try:
                        r = sample(d, pub, w)
                    except (ProcessLookupError, FileNotFoundError, KeyError):
                        r = None
                    if r is not None:
                        if out is None:
                            out = csv.DictWriter(f, fieldnames=list(r))
                            out.writeheader()
                        out.writerow(r)
                        next_sample = time.monotonic() + 0.5
                time.sleep(0.02)
        if observer is not None:
            observer.save(d)
        meta["exits"] = [p.returncode for p in procs]
        if any(meta["exits"]):
            raise RuntimeError("运行失败，请查阅对应日志")
        if mode != "cal":
            with (d / "verify.log").open("xb") as f:
                subprocess.run(
                    [BIN, "verify", *args],
                    cwd=d,
                    stdout=f,
                    stderr=f,
                    check=True,
                    timeout=900,
                )
        meta["status"] = "CHECKED"
        meta["parquet_bytes"] = sum(f.stat().st_size for f in d.rglob("*.parquet"))
        meta["raw_bytes"] = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
    except BaseException as err:
        logs = "".join(x.read_text(errors="replace") for x in d.glob("*.log"))
        meta.update(
            status="DATA_LOSS" if "DATA_LOSS" in logs else "ERROR", error=str(err)
        )
        raise
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
        save()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase",
        choices=(
            "smoke",
            "calibrate",
            "pilot",
            "overhead",
            "formal",
            "refine",
            "light",
        ),
    )
    parser.add_argument(
        "--compact", action="store_true", help="校验并保存重绘数据后清理正常轮原始文件"
    )
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--rates", nargs="+", type=int, help="仅用于拐点细测")
    opt = parser.parse_args()
    cfg = json.loads(CONFIG.read_text())
    identity = {
        k: cfg[k]
        for k in (
            "workload",
            "seed",
            "symbols",
            "initial",
            "levels_per_side",
            "orders_per_level",
            "hot_symbols",
            "hot_share",
            "mix",
        )
    }
    if list(identity.values()) != [
        "mbo-s42-v1",
        42,
        100,
        100000,
        20,
        25,
        20,
        0.8,
        dict(add=35, modify=20, cancel=35, trade=10),
    ]:
        parser.error("固定 MBO 生成器与配置不一致")
    plan = cfg["formal" if opt.phase == "refine" else opt.phase].copy()
    if opt.phase == "refine" and opt.rates:
        plan["rates"] = sorted(set(opt.rates))
    elif opt.rates or opt.phase == "refine":
        parser.error("细测需单独指定 --rates")
    if not all(isinstance(r, int) and 0 < r <= 2000000 for r in plan["rates"]):
        parser.error("速率超出范围")
    output = opt.output.resolve()
    output.mkdir(parents=True)
    shutil.copyfile(CONFIG, output / CONFIG.name)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT).decode()

    cache = BIN.parent / "CMakeCache.txt"
    if "CMAKE_BUILD_TYPE:STRING=Release" not in cache.read_text().splitlines():
        parser.error("需要 Release")
    files = [
        *sorted((ROOT / "benchmarks/e2e").glob("*")),
        ROOT / "benchmarks/e2e_bench.cpp",
        *sorted((ROOT / "scripts").glob("*e2e*.py")),
        CONFIG,
        PRODUCTION,
        BIN,
        cache,
    ]
    environment = dict(
        phase=opt.phase,
        plan=plan,
        command=sys.argv,
        git=git("rev-parse", "HEAD").strip(),
        changes=git("status", "--short"),
        platform=platform.platform(),
        affinity=sorted(os.sched_getaffinity(0)),
        hz=os.sysconf("SC_CLK_TCK"),
        disk_free=shutil.disk_usage(output).free,
        cpu=next(
            x
            for x in Path("/proc/cpuinfo").read_text().splitlines()
            if "model name" in x
        ),
        sha256={
            str(f.relative_to(ROOT)): hashlib.sha256(f.read_bytes()).hexdigest()
            for f in files
            if f.is_file()
        },
    )
    (output / "environment.json").write_text(json.dumps(environment, indent=2))
    (output / "changes.patch").write_text(git("diff", "HEAD"))
    for rate in plan["rates"]:
        for rep in range(plan["repeat"]):
            modes = {
                "calibrate": "cal",
                "overhead": ("ABC", "BCA", "CAB")[rep % 3],
            }.get(opt.phase, "C")
            for mode in ([modes] if modes == "cal" else modes):
                d = output / f"{rate}-{rep+1}-{mode}"
                print(time.strftime("%T"), d.name, flush=True)
                if (
                    shutil.disk_usage(output).free
                    < 2**30
                    + rate * (plan["warm"] + plan["seconds"] + plan["guard"]) * 96
                ):
                    raise RuntimeError("可用空间低于本轮保守预算，保留全部已有数据")
                run(d, plan, rate, mode)
                if opt.compact:
                    subprocess.run(
                        [sys.executable, ROOT / "scripts/compact-e2e.py", d, "--clean"],
                        check=True,
                    )
    print("完成", output, flush=True)


if __name__ == "__main__":
    main()
