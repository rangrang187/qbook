"""同机 ZeroMQ 实验。只在独立目录中运行，每轮重启两端进程。"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import time

from transport_cpu import Sampler

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "benchmarks/config/Transport-baseline.yaml"
CFG = json.loads(CONFIG.read_text())
PLANS = json.loads(CONFIG.with_name(CFG["plan"]).read_text())
SPEC = importlib.util.spec_from_file_location("runner", ROOT/"scripts/run-e2e-benchmarks.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


def cases(phase):
    rate = CFG["rate"]
    groups = CFG["groups"]
    if phase == "screen":
        for i, r in enumerate(CFG["pilot_rates"]):
            for g in groups[::(-1 if i%2 else 1)]:
                yield "pilot", g, r, 0, 1
        for g in groups:
            yield "burst", g, rate, CFG["burst"], 1
        for g in reversed(groups):
            yield "control", g, rate, 0, 1
    else:
        plan = PLANS["confirm" if phase == "confirm" else "formal"]
        for rep in range(1, plan["repeat"] + 1):
            order = ["spin"] if phase == "spin" else groups
            for g in order[::(-1 if rep%2 == 0 else 1)]:
                yield ("formal" if phase=="spin" else phase), g, rate, 0, rep


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("phase", choices=["screen","formal","spin","confirm"])
    p.add_argument("--build", type=Path, default=ROOT/"build/release")
    a = p.parse_args()
    build = a.build.resolve()
    runner.BIN = build/"benchmarks/latency/qbook_transport"
    if "CMAKE_BUILD_TYPE:STRING=Release" not in (build/"CMakeCache.txt").read_text().splitlines():
        raise ValueError("需要 Release")
    output = a.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    files = [CONFIG, CONFIG.with_name(CFG["plan"]), CONFIG.with_name(CFG["workload"]),
             ROOT/"config/config.yaml", runner.BIN, *sorted((ROOT/"benchmarks/transport").glob('*.cpp')),
             *sorted((build/"benchmarks/latency").glob("*.cpp"))]
    with (output/(a.phase+"-environment.json")).open("x") as f:
        json.dump(dict(config=CFG, plans=PLANS, workload=json.loads(files[2].read_text()),
                       kernel=platform.release(), cpu=next(x.strip() for x in Path('/proc/cpuinfo').read_text().splitlines() if 'model name' in x),
                       affinity=sorted(os.sched_getaffinity(0)), sha256={x.name:hashlib.sha256(x.read_bytes()).hexdigest() for x in files}), f, indent=2)
    for phase,group,rate,burst,rep in cases(a.phase):
        plan = PLANS.get(phase, PLANS["pilot"])
        folder=output/f"{phase}-{group}-{rate}-{rep}"
        n=rate*sum(plan[k] for k in ["warm","seconds","guard"])
        if n>10_000_000 or shutil.disk_usage(output).free < 2**30+n*100:
            raise RuntimeError("本轮超出轻量实验资源预算")
        os.environ.update(QL_STRIDE="0",QL_BURST=str(burst))
        for key,enabled in [("QL_SPIN",group=="spin"),("QL_RECV_ENTRY",phase!="control")]:
            if enabled:
                os.environ[key]="1"
            else:
                os.environ.pop(key,None)
        print(time.strftime("%T"), folder.name,flush=True)
        runner.run(folder,plan,rate,"C" if group=="full" else "cal",observer=Sampler())
        if int((folder/"verified").read_text()) != n+100000:
            raise ValueError("完整性校验失败")
        print("verified",n+100000,flush=True)


if __name__=="__main__":
    main()
