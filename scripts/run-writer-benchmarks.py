"""从仓库根目录运行。每轮分析在该轮关闭和校验结束后进行，不和采集重叠。"""

import csv, json, sys, time, os, hashlib, shutil, platform, subprocess as sp, argparse
from pathlib import Path
from writer_profile import Profile

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "build/release/benchmarks/writer"
CONFIG = ROOT / "benchmarks/config/Writer-component.yaml"
plan = json.loads(CONFIG.read_text())


def need(ok, msg):
    if not ok:
        raise ValueError(msg)


def read(d, key):
    return int((d / key).read_text())


def signal_file(p, d, key):
    start = time.monotonic()
    while not (d / key).exists():
        need(p.poll() is None and time.monotonic() - start < 30, "启动失败 " + str(d))
        time.sleep(0.005)
    return read(d, key)


def sample(pid, tid):
    t = time.monotonic_ns()
    path = Path("/proc") / str(pid)
    stat = (path / "task" / str(tid) / "stat").read_text().rsplit(")", 1)[1].split()
    io = dict(x.split(":") for x in (path / "io").read_text().splitlines())
    rss = int((path / "statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    dev = os.stat(ROOT).st_dev
    f = Path("/sys/dev/block/%d:%d/stat" % (os.major(dev), os.minor(dev)))
    return (
        t,
        int(stat[11]) + int(stat[12]),
        rss,
        int(io["write_bytes"]),
        int(f.read_text().split()[6]) * 512 if f.exists() else -1,
    )


def supervise(p, d, mode, w, s):
    tid = signal_file(p, d, "tid")
    profile = Profile(d, mode, tid) if mode in ("stat", "cache", "record") else None
    try:
        origin = signal_file(p, d, "origin")
        lo = origin + w * 10**9
        hi = lo + s * 10**9
        actions = [(lo, "enable"), (hi, "disable")] if profile else []
        samples = []
        now = time.monotonic_ns()
        next_sample = lo - 250000000
        while now <= hi or actions:
            need(p.poll() is None, "计时窗口提前结束")
            if actions and now >= actions[0][0]:
                profile.switch(actions.pop(0)[1])
            elif now >= next_sample:
                samples.append(sample(p.pid, tid))
                next_sample += 500000000
            delay = (
                min(next_sample, actions[0][0] if actions else hi + 1)
                - time.monotonic_ns()
            )
            if delay > 0:
                time.sleep(delay / 1e9)
            now = time.monotonic_ns()
        with (d / "resources.csv").open("x") as f:
            out = csv.writer(f)
            out.writerow(("time", "ticks", "rss", "writes", "device"))
            out.writerows(samples)
        p.wait(timeout=360)
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        if profile:
            profile.close()


def run(root, name, mode, rate, w, s, g):
    d = root / name
    print(time.strftime("%T"), d.name, "start", flush=True)
    need(
        shutil.disk_usage(root).free
        > 2**29 + int(rate * (s + w + g) * (42 if mode == "timed" else 25)),
        "本轮磁盘余量不足，已有证据保留",
    )
    d.mkdir()
    shutil.copy(ROOT / "config/config.yaml", d / "production.yaml")
    role = mode if mode in ("burst", "file", "memory", "cal") else "queue"
    binary = BIN / (
        "qbook_writer_observed" if mode == "timed" else "qbook_writer_component"
    )
    args = list(map(str, [rate, w, s, g]))
    meta = dict(
        mode=mode,
        rate=rate,
        warm=w,
        seconds=s,
        guard=g,
        binary=binary.name,
        sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
    )
    (d / "trial.json").write_text(json.dumps(meta))
    with (d / "run.log").open("xb") as f, sp.Popen(
        [binary, role, *args], cwd=d, stdout=f, stderr=f
    ) as p:
        if role in ("queue", "cal"):
            supervise(p, d, mode, w, s)
        need(p.wait(timeout=300) == 0, "运行失败 " + str(d))
    if role != "cal":
        with (d / "verify.log").open("xb") as f:
            sp.run(
                [BIN / "qbook_writer_component", "verify", *args],
                cwd=d,
                stdout=f,
                stderr=f,
                timeout=600,
                check=True,
            )
        need(read(d, "verified") == 100000 + rate * (w + s + g), "计数不一致")
    (d / "checked").write_text("ok")
    print(time.strftime("%T"), name, "checked", flush=True)
    return d


def environment(root):
    files = [
        CONFIG,
        ROOT / "CMakeLists.txt",
        ROOT / "config/config.yaml",
        ROOT / "benchmarks/e2e/MarketGenerator.cpp",
        ROOT / "benchmarks/e2e/MarketGenerator.h",
        ROOT / "src/ParquetWriter.cpp",
        ROOT / "src/Threads/WriterThread.cpp",
        *sorted((ROOT / "benchmarks/writer").glob("*")),
        *sorted((ROOT / "scripts").glob("*writer*.py")),
        *sorted(BIN.glob("qbook_writer_*")),
    ]
    cache = (ROOT / "build/release/CMakeCache.txt").read_text().splitlines()
    need("CMAKE_BUILD_TYPE:STRING=Release" in cache, "需要 Release")
    need(
        [plan[k] for k in ("seed", "symbols", "initial", "mix")]
        == [42, 100, 100000, [35, 20, 35, 10]],
        "不允许改动冻结的 MBO 工作负载",
    )
    manifest = {
        "system": platform.platform(),
        "cpu": next(
            x
            for x in Path("/proc/cpuinfo").read_text().splitlines()
            if "model name" in x
        ),
        "cpu_affinity": sorted(os.sched_getaffinity(0)),
        "clock_ticks": os.sysconf("SC_CLK_TCK"),
        "commit": sp.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "changed": sp.check_output(["git", "status", "--short"], cwd=ROOT, text=True),
        "config": plan,
        "flags": [
            x
            for x in cache
            if x.startswith(("CMAKE_CXX_FLAGS_RELEASE:", "Arrow_DIR", "Parquet_DIR"))
        ],
        "sha256": {
            str(f.relative_to(ROOT)): hashlib.sha256(f.read_bytes()).hexdigest()
            for f in files
            if f.is_file()
        },
    }
    target = root / "environment.json"
    if target.exists():
        old = json.loads(target.read_text())
        for k, v in old["sha256"].items():
            if not k.startswith("scripts/"):
                need(manifest["sha256"][k] == v, "实验身份变化 " + k)
    else:
        target.write_text(json.dumps(manifest, indent=2))


def main():
    from writer_analysis import archive

    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument(
        "phase",
        choices=[
            "calibrate",
            "smoke",
            "check",
            "archive",
            "main",
            "refine",
            "confirm",
            "confirm-base",
            "compare",
            "profile",
            "baseline",
        ],
    )
    parser.add_argument("--rates", nargs="+", type=int)
    parser.add_argument("--compact", action="store_true")
    opt = parser.parse_args()
    r = opt.root.resolve()
    need(r.parent == ROOT / "results/benchmarks/writer", "请选择独立的 Writer 实验目录")
    r.mkdir(exist_ok=True, parents=True)
    environment(r)
    phase = opt.phase
    with (r / "commands.log").open("a") as f:
        print(time.strftime("%FT%T"), *sys.argv, file=f)

    def compact(d):
        m = archive(d, opt.compact)
        print(
            m["trial"],
            m["status"],
            round(m["added"]),
            round(m.get("writer_cpu", 0), 1),
            m.get("reasons", []),
            flush=True,
        )
        return m

    def execute(mode, rate, rep=1, w=5, s=15, g=2):
        name = f"{phase}-{rate}-{rep}-{mode}"
        return compact(run(r, name, mode, rate, w, s, g))

    if phase == "archive":
        for f in sorted(r.glob("*/checked")):
            compact(f.parent)
    elif phase == "calibrate":
        for rate in [2000000, 2500000, 3000000]:
            execute("cal", rate, 1, 1, 5, 1)
    elif phase == "smoke":
        for mode in ["timed", "burst", "file", "memory"]:
            execute(mode, 100000, 1, 1, 2, 1)
    elif phase == "check":
        for rate in plan["instrument_check"]:
            modes = ["base", "timed", "stat", "record"]
            for i in range(2):
                for mode in (modes if not i else modes[::-1]):
                    execute(mode, rate, i + 1, 2, plan["probe_seconds"], 2)
    elif phase == "compare":
        modes = ["burst", "file", "memory"]
        for i in range(3):
            for mode in modes[i:] + modes[:i]:
                execute(mode, 1000000, i + 1, 0, 4, 0)
    elif phase == "profile":
        for rate in opt.rates or [1000000]:
            for mode in ["stat", "cache", "record"]:
                execute(mode, rate)
    else:
        rates = opt.rates or (plan["rates"] if phase == "main" else [])
        need(rates and all(100000 <= x <= 2000000 for x in rates), "需要实际测试档位")
        for rate in rates:
            confirmation = phase in ("confirm", "confirm-base")
            for rep in range(1, (1 if confirmation else plan["repeats"]) + 1):
                execute(
                    "base" if phase in ("baseline", "confirm-base") else "timed",
                    rate,
                    rep,
                    plan["warm"],
                    plan["confirm_seconds"] if confirmation else plan["seconds"],
                    plan["guard"],
                )


if __name__ == "__main__":
    main()
