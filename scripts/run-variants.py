"""通信路径对照。临时目录存整轮文件，完成后仅导出图表和数据表。"""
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

from transport_analysis import analyze, check, write
from variant_cpu import Observer, placement, summarize_variant

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "benchmarks/config/Transport-variants.yaml"
CFG = json.loads(CONFIG.read_text())
SPEC = importlib.util.spec_from_file_location("runner", ROOT/"scripts/run-e2e-benchmarks.py")
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


def cases(phase, selected):
    variants = CFG["variants"]
    if phase == "screen":
        check(not selected, "筛查按完整矩阵运行")
        pairs = [(v, g) for v in variants for g in ("iso", "full")
                 if g == "iso" or v not in ("native", "shm")]
    else:
        check(selected and len(set(selected)) == len(selected), "需要不重复的完整服务组名")
        pairs = [(v, "full") for v in selected if v in variants and v not in ("native", "shm")]
        check(len(pairs) == len(selected), "仅 ZeroMQ 可运行完整服务")
    for rep in range(1, CFG[phase]["repeat"] + 1):
        order = pairs.copy()
        random.Random(42 + rep).shuffle(order)
        for variant, group in order:
            yield variant, group, rep


def measure(folder, variant, group, phase):
    path, wait, affinity = CFG["variants"][variant]
    plan = CFG[phase]
    rate = CFG["rate"]
    check(shutil.disk_usage(folder.parent).free > 2**30, "剩余空间不足 1 GiB")
    os.environ.update(QL_STRIDE="0", QL_BURST="0", QV_PATH=path, QV_WAIT=wait)
    for var in ("QL_SPIN", "QL_RECV_ENTRY", "QV_IPC"):
        os.environ.pop(var, None)
    mode = "C" if group == "full" else "cal"
    observer = Observer(affinity)
    if phase == "profile":
        from variant_perf import diagnostic
        diagnostic(runner, folder, plan, rate, observer)
    else:
        runner.run(folder, plan, rate, mode, observer=observer)
    result = analyze(folder, CFG, record_entry=False)
    row = result["row"]
    lo = int((folder/"origin").read_text()) + plan["warm"] * 10**9
    row.update(summarize_variant(folder, lo, lo + plan["seconds"]*10**9, affinity))
    name = variant + "/" + folder.name
    row.update(variant=variant, trial=name, path=path, wait=wait, affinity=affinity)
    if not row["affinity_ok"]:
        row["status"] = "AFFINITY"
    if any(row[k+"_cpu"] == "" for k in ("pub", "feed")):
        row["status"] = "NO_CPU"
    # 自旋接收不应像阻塞接收一样每秒主动切出数万次。防止旧目标文件误入对照。
    if wait == "spin":
        check(row["feed_voluntary_s"] != "" and row["feed_voluntary_s"] < 1000,
              "自旋轮出现大量主动切换，检查接收策略和构建版本")
    if path in ("tcp","ipc"):
        check((folder/"endpoint").read_text().startswith(path+"://"), "端点协议与方案不一致")
        if any(row[k+"_cpu"] == "" for k in ("pub_io", "sub_io")):
            row["status"] = "NO_IO"
    with (folder/"publisher.csv").open() as f:
        row["empty_polls"] = int(next(csv.DictReader(f))["empty_polls"])
    for metric in ("scheduled","market","send_book","late","call"):
        for pct in ("mean","p50","p99","p999","max"):
            row[metric+"_"+pct+"_us"] = result["stats"].get(metric,{}).get(pct)
    for window in result["windows"]:
        window["trial"] = name
    (folder/"result.json").write_text(json.dumps(result, allow_nan=False))
    return result


def export(work, output):
    results = [json.loads(p.read_text()) for p in sorted(work.glob("*/*/result.json"))]
    check(results, "没有已完成轮次")
    write(output/"trials.csv", [x["row"] for x in results])
    write(output/"windows.csv", [w for x in results for w in x["windows"]])
    write(output/"rates.csv", [dict(trial=x["row"]["trial"], second=i, sent=s, received=r)
          for x in results for i,(s,r) in enumerate(zip(x["counts"]["sent"],x["counts"]["received"]))])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("phase", choices=("screen","confirm","profile"))
    parser.add_argument("selected", nargs="*")
    parser.add_argument("--build", required=True, type=Path)
    a = parser.parse_args()
    build = a.build.resolve()
    runner.BIN = build/"benchmarks/latency/qbook_transport"
    check("CMAKE_BUILD_TYPE:STRING=Release" in (build/"CMakeCache.txt").read_text().splitlines(),
          "需要 Release")
    output = a.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    work = build/"variant-data"/output.name
    work.mkdir(parents=True, exist_ok=True)
    manifest = work/"identity.json"
    identity = dict(binary=hashlib.sha256(runner.BIN.read_bytes()).hexdigest(),
                    production=hashlib.sha256((ROOT/"config/config.yaml").read_bytes()).hexdigest(),
                    kernel=platform.release(), config=CFG, cpus=sorted(os.sched_getaffinity(0)),
                    split=placement("split"), sibling=placement("sibling"))
    if manifest.exists():
        check(json.loads(manifest.read_text()) == identity, "环境与前一阶段不同")
    else:
        check(not (output/"trials.csv").exists(), "拒绝覆盖已有结果")
        manifest.write_text(json.dumps(identity))
        write(output/"environment.csv", [dict(key=k, value=json.dumps(v)) for k,v in identity.items()])
    for v, g, rep in cases(a.phase, a.selected):
        d = work/v/f"{a.phase}-{g}-{CFG['rate']}-{rep}"
        d.parent.mkdir(exist_ok=True)
        if (d/"result.json").exists():
            continue
        print(time.strftime("%T"), v, d.name, flush=True)
        row = measure(d, v, g, a.phase)["row"]
        export(work, output)
        print(row["status"], row["p50_us"], row["p99_us"], row["p999_us"],
              row["send_book999_us"], round(row["feed_cpu"], 2) if row["feed_cpu"] != "" else "N/A",
              flush=True)


if __name__ == "__main__":
    main()
