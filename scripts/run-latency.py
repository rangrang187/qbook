"""复用 E2E 的隔离进程、原始数据核对和资源采集。按阶段运行，拒绝覆盖。"""

import argparse, importlib.util, os, shutil, subprocess as sp, sys, json, time, hashlib
from pathlib import Path
from latency_perf import run_profile

root = Path(__file__).resolve().parents[1]
config = root / "benchmarks/config/Latency-baseline.yaml"
cfg = json.loads(config.read_text())
spec = importlib.util.spec_from_file_location(
    "runner", root / "scripts/run-e2e-benchmarks.py"
)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
build = root / "build/release"
binary = build / "benchmarks/latency/qbook_latency"
p = argparse.ArgumentParser()
p.add_argument("output", type=Path)
p.add_argument(
    "phase",
    choices=[
        "micro",
        "pilot",
        "formal",
        "confirm",
        "diagnose",
        "refine",
        "check",
        "explore",
        "narrow",
        "repeat",
    ],
)
p.add_argument("--rates", type=int, nargs="+")
a = p.parse_args()
out = a.output.resolve()
out.mkdir(exist_ok=True, parents=True)
if (
    "CMAKE_BUILD_TYPE:STRING=Release"
    not in (build / "CMakeCache.txt").read_text().splitlines()
):
    raise ValueError("需要 Release")


def run(tag, rate, plan, stride=0, burst=0, mode="C", perf=None):
    folder = out / tag
    size = rate * (plan["warm"] + plan["seconds"] + plan["guard"])
    if size > 100000000 or shutil.disk_usage(out).free < 2**30 + size * (
        78 + (96 / stride if stride else 0)
    ):
        raise RuntimeError("数据量超过本轮资源预算")
    print(time.strftime("%T"), tag, flush=True)
    os.environ.update(QL_STRIDE=str(stride), QL_BURST=str(burst))
    runner.BIN = build / "qbook_e2e_bench" if mode == "A" else binary
    if perf:
        run_profile(runner, folder, plan, rate, perf)
    else:
        runner.run(folder, plan, rate, mode)
    from latency_archive import compact

    compact(folder)
    print("checked", tag, flush=True)


def bench():
    if a.phase == "micro":
        for name in ["timing", "component"]:
            for rep in [1, 2, 3]:
                with (out / f"{name}-{rep}.csv").open("x") as log, (
                    out / f"{name}-{rep}.log"
                ).open("x") as err:
                    sp.run(
                        [str(binary) + "_" + name],
                        stdout=log,
                        stderr=err,
                        check=True,
                        timeout=45,
                    )
        return
    if a.phase == "repeat":
        for rate in a.rates or [1250000, 1350000]:
            run(f"uniform-{rate}-2", rate, cfg["pilot"])
        return
    if a.phase == "narrow":
        for rate in a.rates or [1250000, 1300000, 1350000]:
            run(f"uniform-{rate}-1", rate, cfg["pilot"])
        return
    if a.phase == "explore":
        for rate in a.rates or [1400000, 1500000, 1600000]:
            run("cal-" + str(rate), rate, cfg["pilot"], mode="cal")
            run(f"uniform-{rate}-1", rate, cfg["pilot"])
        return
    if a.phase == "check":
        run("base-100000-repeat", 100000, cfg["pilot"], mode="A")
        for rate in [1000, 500000]:
            run("detail-" + str(rate), rate, cfg["pilot"], 1)
        return
    if a.phase == "diagnose":
        for perf in ["stat", "record", "cache"]:
            run("profile-" + perf, 500000, dict(warm=1, seconds=3, guard=1), perf=perf)
        return
    plan = cfg["formal" if a.phase == "refine" else a.phase]
    if a.phase in ["pilot", "formal"]:
        short = cfg["pilot"]
        run("cal-1200000", 1200000, short, mode="cal")
        run("base-100000", 100000, short, mode="A")
        run("detail-100000", 100000, short, 1)
        run("sampled-100000", 100000, short, 16)
        for n in cfg["burst_sizes"]:
            run("burst-" + str(n), 100000, short, 1, n)
    elif not a.rates:
        p.error("指定 --rates")
    for rate in a.rates or cfg["rates"]:
        for rep in range(1, plan["repeat"] + 1):
            run(f"uniform-{rate}-{rep}", rate, plan)


if __name__ == "__main__":
    files = [
        config,
        config.with_name(cfg["e2e"]),
        binary,
        build / "qbook_e2e_bench",
        *binary.parent.glob("qbook_latency_*"),
        *config.parents[1].glob("latency/*"),
        root / "config/config.yaml",
    ]
    with (out / (a.phase + "-environment.json")).open("x") as f:
        json.dump(
            dict(
                command=sys.argv,
                config=cfg,
                uname=list(os.uname()),
                cpus=sorted(os.sched_getaffinity(0)),
                cpu=next(
                    x
                    for x in Path("/proc/cpuinfo").read_text().splitlines()
                    if "model name" in x
                ),
                git=sp.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=root, text=True
                ).strip(),
                hash={
                    str(x.relative_to(root)): hashlib.sha256(x.read_bytes()).hexdigest()
                    for x in files
                    if x.is_file()
                },
            ),
            f,
            indent=2,
        )
    bench()
