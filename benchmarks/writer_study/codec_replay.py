"""固定输入回放。先 build，再 smoke；run main 执行首轮矩阵，audit 从原始批时间复核。"""

import argparse
import csv
import fcntl
import hashlib
import json
import os
import re
import resource
import shutil
import statistics
import subprocess
import sys
from pathlib import Path

STUDY = Path(__file__).resolve().parent
MAIN = [f"V{i}:default" for i in range(3, 9)] + ["V3:fast", "V3:snappy", "V3:none"]
SHAPES = {"captured": (128, 2048), "stress": (64, 512)}
SINKS = ("file", "memory")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def build(scratch, source=None, extra=()):
    b = Path(os.environ["QW_BUILD"])
    source = STUDY / "codec_replay.cpp" if source is None else Path(source).resolve()
    # 复用 qbook_latency 的正式文件打开方法和 Release 配置。
    obj, = b.glob("benchmarks/latency/CMakeFiles/qbook_latency.dir/**/OutputStreams.cpp.o")
    lib = Path(os.environ.get("lib", STUDY.parents[1] / ".deps/arrow-26.0.0/usr/lib/x86_64-linux-gnu"))
    flags = []
    if (lib / "cmake/Arrow/ArrowConfig.cmake").is_file():
        flags = ["-isystem", str(lib.parents[1] / "include"), f"-L{lib}", f"-Wl,-rpath,{lib}"]
    cmd = ["c++", "-std=c++23", "-Wall", "-Wextra", "-Wpedantic", "-O3", "-DNDEBUG",
           "-I" + str(STUDY.parents[1] / "src"), *flags, str(source), str(obj),
           "-lparquet", "-larrow", *extra, "-o", str(scratch / "codec_replay")]
    subprocess.run(cmd, cwd=scratch, check=True)
    print(" ".join(cmd))


def schedule(arms, reps, sinks):
    require(len(arms) == len(set(arms)) and all(
        re.fullmatch(r"V([3-9]|10):(default|fast|snappy|none)", name) for name in arms
    ), "策略名称无效或重复")
    require(len(sinks) == len(set(sinks)) and set(sinks) <= set(SINKS), "输出方式错误")
    # 第二遍完全逆序，第三遍将中间策略转到最前。文件、内存的先后逐对交替。
    jobs = []
    for rep in range(1, reps + 1):
        mid = len(arms) // 2
        order = [arms, arms[::-1], arms[mid:] + arms[:mid]][rep - 1]
        for i, arm in enumerate(order):
            variant, codec = arm.split(":")
            reverse = i % 2 if rep != 2 else (len(arms) - i) % 2
            for sink in sinks[::-1] if reverse else sinks:
                jobs.append(dict(trial=len(jobs) + 1, sink=sink, variant=variant, codec=codec, rep=rep))
    return jobs


def execute(root, scratch, args):
    smoke = args.action == "smoke"
    name = f"smoke-{args.input}" if smoke else args.phase
    require(re.fullmatch(r"[a-zA-Z0-9_-]+", name), "阶段名无效")
    d = (scratch if smoke else root) / "replay" / name
    capture = root / "capture"
    source = capture / "orders.parquet"
    selected = json.loads((capture / "selection.json").read_text())
    first = int((capture / "from.txt").read_text())
    require(first == selected["start_group_zero_based"] and sha(source) == selected["sha256"]
            and selected["batch_rows"] == 1024 and selected["audit"]["send_ok"], "采集文件校验失败")
    warmup, batches = (2, 4) if smoke else SHAPES[args.input]
    require(warmup + batches <= selected["warm_groups"] + selected["groups"], "采集行组不足")
    require(shutil.disk_usage(root).free > 512 * 2**20, "可用空间不足 512 MiB")
    jobs = schedule(args.arms, 1 if smoke else 3, args.sinks)
    d.mkdir(parents=True)
    exe = scratch / "codec_replay"
    plan = dict(phase=name, smoke=smoke, input=args.input, first=first, warmup=warmup,
                batches=batches, arms=args.arms, sinks=args.sinks, jobs=jobs,
                capture_sha256=selected["sha256"], executable_sha256=sha(exe),
                cpus=sorted(os.sched_getaffinity(0)), args=sys.argv[1:],
                clocks=["CLOCK_MONOTONIC_RAW", "CLOCK_THREAD_CPUTIME_ID"])
    (d / "plan.json").write_text(json.dumps(plan, indent=2))
    cmd = [exe, source, str(first), str(warmup), str(batches), args.input]
    lines = "".join("{trial} {sink} {variant} {codec}\n".format(**j) for j in jobs)
    with (d / "run.log").open("wb") as log, subprocess.Popen(
        cmd, cwd=d, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log
    ) as proc:
        proc.stdin.write(lines.encode())
        proc.stdin.close()
        digest, size = hashlib.sha256(), 0
        while chunk := proc.stdout.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
        require(proc.wait() == 0, f"回放失败，查看 {d / 'run.log'}")
    # 每行 7 个 int64、1 个 uint32、3 个 uint8，不计对齐或位图。
    require(size == (warmup + batches) * 1024 * 63, "输入字节数不符")
    manifest = dict(values_sha256=digest.hexdigest(), values_bytes=size,
                    process_peak_rss_kib=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss, files={
        str(p.relative_to(d)): sha(p) for p in [d / "plan.json", d / "batches.csv",
                                                d / "closes.csv", *sorted(d.glob("pages/*.csv"))]})
    (d / "manifest.json").write_text(json.dumps(manifest, indent=2))
    audit(d, write=True)


def measures(rows):
    result = {}
    for clock in ("wall", "cpu"):
        ns = sorted(row[f"{clock}_ns"] for row in rows)
        result[f"{clock}_mean_ns"] = statistics.mean(ns)
        for p in (50, 95, 99):
            result[f"{clock}_p{p}_ns"] = ns[(p * len(ns) - 1) // 100]
        result[f"{clock}_max_ns"] = ns[-1]
    return result


def trial(d, plan, job, close, raw):
    n, w = plan["batches"], plan["warmup"]
    require(all(str(job[k]) == close[k] for k in ("trial", "sink", "variant", "codec")), "轮次不符")
    samples = []
    for i in range(w + n):
        row = {k: int(v) for k, v in next(raw).items()}
        require((row["trial"], row["batch"], row["group"], row["warmup"]) ==
                (job["trial"], i, plan["first"] + i, int(i < w)), "批次或输入行组不符")
        require(min(row["wall_ns"], row["cpu_ns"], row["bytes"]) > 0, "批时间或字节数错误")
        samples.append(row)
    meta = {k: int(v) for k, v in close.items() if k not in job}
    warm_bytes = sum(r["bytes"] for r in samples[:w])
    written = sum(r["bytes"] for r in samples[w:])
    require(meta["open_bytes"] == 4 and meta["verified"] == 1 and min(meta.values()) > 0
            and 4 + warm_bytes + written + meta["close_bytes"] == meta["total_bytes"], "文件长度不符")
    with (d / "pages" / f"{job['trial']}.csv").open() as f:
        pages = list(csv.DictReader(f))
    require(len(pages) == 11 and all(int(p["rows"]) == 1024 * (w + n)
            and int(p["chunks"]) == int(p["data_pages"]) == w + n for p in pages)
            and sum(int(p["chunk_bytes"]) for p in pages) == warm_bytes + written,
            "列页数量或字节数与 WriteTable 不符")
    return dict(trial=job["trial"], input=plan["input"], **{k: v for k, v in job.items() if k != "trial"},
                warmup=w, batches=n, rows_per_batch=1024, **measures(samples[w:]),
                close_wall_ns=meta["close_wall_ns"], close_cpu_ns=meta["close_cpu_ns"],
                open_bytes=4, warmup_bytes=warm_bytes, write_bytes=written,
                close_bytes=meta["close_bytes"], total_bytes=meta["total_bytes"], verified=1)


def save_or_compare(path, rows, write):
    if write:
        with path.open("x", newline="") as f:
            out = csv.DictWriter(f, fieldnames=rows[0].keys())
            out.writeheader()
            out.writerows(rows)
    with path.open() as f:
        require(list(csv.DictReader(f)) == [{k: str(v) for k, v in row.items()} for row in rows],
                f"{path} 与逐批复算不符")


def audit(d, write=False):
    meta = json.loads((d / "manifest.json").read_text())
    for path, digest in meta["files"].items():
        require(sha(d / path) == digest, f"{path} 内容变化")
    plan = json.loads((d / "plan.json").read_text())
    reps = 1 if plan["smoke"] else 3
    require(plan["jobs"] == schedule(plan["arms"], reps, plan["sinks"]), "计划不符")
    trials, by_arm = [], {}
    with (d / "closes.csv").open() as c, (d / "batches.csv").open() as b:
        raw = csv.DictReader(b)
        for job, close in zip(plan["jobs"], csv.DictReader(c), strict=True):
            row = trial(d, plan, job, close, raw)
            trials.append(row)
            by_arm.setdefault((row["variant"], row["codec"]), []).append(row)
        require(next(raw, None) is None, "存在多余批次")
    summary = []
    for arm, group in by_arm.items():
        for key in ("warmup_bytes", "write_bytes", "close_bytes", "total_bytes"):
            require(len({r[key] for r in group}) == 1, f"{arm} 输出字节数不可复现")
        for sink in plan["sinks"]:
            rows = [r for r in group if r["sink"] == sink]
            require(len(rows) == reps, "重复次数错误")
            stats = {key: statistics.median(r[key] for r in rows) for key in rows[0]
                     if key not in ("trial", "input", "sink", "variant", "codec", "rep")}
            summary.append(dict(input=plan["input"], sink=sink, variant=arm[0], codec=arm[1],
                                reps=reps, **stats))
    save_or_compare(d / "trials.csv", trials, write)
    save_or_compare(d / "summary.csv", summary, write)
    print(d.name, len(trials), "verified", meta["values_sha256"])


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest="action", required=True)
    actions.add_parser("build")
    actions.add_parser("audit").add_argument("phase", nargs="*")
    for kind in ("smoke", "run"):
        parser = actions.add_parser(kind)
        if kind == "run":
            parser.add_argument("phase")
        parser.add_argument("--input", choices=SHAPES, default="captured")
        parser.add_argument("--sinks", nargs="+", choices=SINKS, default=SINKS)
        parser.add_argument("--arms", nargs="+", default=MAIN)
    args = cli.parse_args()
    if args.action == "build":
        build(Path(os.environ["QW_SCRATCH"]).resolve())
        return
    root = Path(os.environ["QW_RESULTS"]).resolve()
    if args.action == "audit":
        phases = args.phase or sorted(p.name for p in (root / "replay").iterdir() if p.is_dir())
        require(phases, "缺少回放数据")
        for phase in phases:
            audit(root / "replay" / phase)
    else:
        # 与 codec_service.py 共用同一实验根目录锁，避免误把两个正式试验同时计时。
        with (root / ".lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            execute(root, Path(os.environ["QW_SCRATCH"]).resolve(), args)


if __name__ == "__main__":
    main()
