"""服务校验后、清理前抽取真实批次。单独离线复写，禁止把回放计入服务结果。"""
import argparse
import csv
import gzip
import hashlib
import json
import os
import statistics
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
KINDS = ("orders", "cancels", "trades", "books", "levels")
MS = 10**6


def binary():
    return Path(os.environ["QW_BUILD"]).resolve() / "tail_replay"


def build():
    prefix = ROOT / ".deps/arrow-26.0.0/usr"
    lib = prefix / "lib/x86_64-linux-gnu"
    extra = ["-isystem", prefix / "include", f"-L{lib}", f"-Wl,-rpath,{lib}"] if lib.exists() else []
    binary().parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["g++", "-std=c++23", "-O3", "-DNDEBUG", "-Wall", "-Wextra", "-Isrc",
                    *extra, HERE / "tail_replay.cpp", "src/detail/OutputStreams.cpp",
                    "-lparquet", "-larrow", "-o", binary()], cwd=ROOT, check=True)


def env(meta):
    return {**os.environ, "QW_VARIANT": meta.get("QW_VARIANT", "V9"),
            "QW_CODEC": meta.get("QW_CODEC", "fast"), "QN_CODEC": meta["QN_CODEC"]}


@dataclass(slots=True)
class Batch:
    number: int
    offset: int
    rows: int
    trigger: str
    begin: int
    elapsed: int
    waiting: int


def save(path, keys, rows):
    with path.open("x", newline="") as f:
        out = csv.writer(f)
        out.writerow(keys.split())
        out.writerows(rows)


def extract(d, target):
    """target 为独立目录，例如 QW_RESULTS / 'replay' / 本轮名。"""
    d, target = Path(d), Path(target)
    meta = json.loads((d / "trial.json").read_text())
    if (d / "origin").exists():
        t0 = int((d / "origin").read_text())
    else:
        with (d / "publisher.csv").open() as f:
            t0 = int(next(csv.DictReader(f))["origin"])
    t0 += meta["warm"] * 10**9
    duration = meta["seconds"] * 10**9
    groups = {k: [] for k in KINDS}
    totals = defaultdict(int)
    # 不遗漏建簿和预热行。下游文件各有独立行号，number 是全局批号，从零起。
    with gzip.open(d / "groups.csv.gz", "rt", encoding="utf-8-sig") as f:
        for n, x in enumerate(csv.DictReader(f)):
            k = x["file"].removesuffix(".parquet")
            rows, begin = int(x["rows"]), int(x["write"])
            groups[k].append(Batch(n, totals[k], rows, x["trigger"], begin - t0,
                                   int(x["end"]) - begin, int(x["grant"]) - int(x["request"])))
            totals[k] += rows
    target.mkdir(parents=True, exist_ok=False)
    samples, pairs, inventory = [], [], []
    for k, g in groups.items():
        (source,) = (d / "parquet").rglob(k + ".parquet")
        # 以 WriteTable 起点入窗。跨左界批次在明细中另记，不当正式样本。
        formal = [i for i, x in enumerate(g) if 0 <= x.begin < duration]
        cohort = defaultdict(list)
        for i in formal:
            x = g[i]
            cohort[x.trigger, x.rows].append(i)
        selected = set()
        controls = {}
        for key, ids in cohort.items():
            # 保留每个文件最慢批和各档最慢代表，原表则保留所有异常的行组定位。
            ranked = sorted(ids, key=lambda i: g[i].elapsed, reverse=True)
            for i in ranked[:8]:
                if g[i].elapsed >= MS:
                    selected.add(i)
            for lo, hi in ((1, 5), (5, 20), (20, 100), (100, float("inf"))):
                first = next((i for i in ranked if lo*MS <= g[i].elapsed < hi*MS), None)
                if first is not None:
                    selected.add(first)
        if formal:
            peak = max(formal, key=lambda i: g[i].elapsed)
            selected.add(peak)
            selected = set(sorted(selected, key=lambda i: g[i].elapsed, reverse=True)[:16])
        for i in sorted(selected, key=lambda i: -g[i].elapsed):
            x = g[i]
            ids = cohort[x.trigger, x.rows]
            typical = statistics.median(g[j].elapsed for j in ids)
            # 匹配同文件、同触发方式、同行数、接近该组中位数的最近批，找不到则明确留空。
            pool = [j for j in ids if j not in selected and j not in controls.values()
                    and g[j].elapsed < MS and 0.8*typical <= g[j].elapsed <= 1.2*typical]
            if pool:
                controls[i] = min(pool, key=lambda j: abs(x.begin - g[j].begin))
        kept = selected.union(controls.values())
        target_file = target / (k + ".parquet")
        src = "".join(f"{x.offset} {x.rows} {int(i in kept)}\n" for i, x in enumerate(g))
        subprocess.run([binary(), "extract", source, k, target_file], input=src, text=True,
                       check=True, env=env(meta))
        index = {i: j for j, i in enumerate(sorted(kept))}
        for i, x in enumerate(g):
            if i not in kept and not (x.elapsed >= MS and x.begin < duration and x.begin+x.elapsed > 0):
                continue
            role = "case" if i in selected else "normal" if i in kept else "index_only"
            samples.append((k, i, x.number, x.offset, x.rows, x.trigger, x.begin, x.elapsed,
                            x.waiting, role, index.get(i, ""), i in controls, x.begin >= 0))
        for i, j in controls.items():
            pairs.append((len(pairs), k, index[i], index[j], g[i].number, g[j].number,
                          g[i].elapsed, g[j].elapsed))
        inventory.append((k, len(g), totals[k], len(formal), sum(g[i].elapsed >= MS for i in formal),
                          len(selected), len(controls), len(kept),
                          hashlib.sha256(target_file.read_bytes()).hexdigest() if kept else ""))
    save(target / "samples.csv", "file source_group batch offset rows trigger start_ns write_ns "
         "slot_wait_ns role sample_group matched in_window", samples)
    save(target / "pairs.csv", "pair file case_group normal_group case_batch normal_batch "
         "case_original_ns normal_original_ns", pairs)
    save(target / "inventory.csv", "file groups rows timed slow selected pairs retained sha256", inventory)
    (target / "trial.json").write_text(json.dumps(meta, indent=1))
    print("tail_replay extracted", target, len(pairs), "pairs", flush=True)


def read(path):
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def mirrored_jobs(pairs, rounds):
    """C++ 以任务号的奇偶决定介质先后与首个样本。两块镜像，块长可为奇数。"""
    if rounds < 2 or rounds % 2 or rounds > 256:
        raise ValueError("每对需 2～256 次偶数重复，平衡交错次序")
    commands = []
    mapping = {}
    for p in pairs:
        pid = int(p["pair"])
        for block in (0, 1):
            job = 2 * pid + ((pid & 1) ^ block)
            mapping[str(job)] = (p["pair"], block)
            commands.append(f"{p['case_group']} {p['normal_group']} {job} {rounds//2}\n")
    return "".join(commands), mapping


def replay(target, rounds=100):
    """每对样本分两个镜像块，每块每种介质预热两遍。仅计时 WriteTable。"""
    target = Path(target)
    if any((target / f).exists() for f in ("replay_raw.csv", "replay_summary.csv")):
        raise FileExistsError(f"{target} 已有回放记录")
    meta = json.loads((target / "trial.json").read_text())
    pairs = read(target / "pairs.csv")
    inventory = read(target / "inventory.csv")
    raw, summary = [], []
    for rec in inventory:
        if not int(rec["retained"]):
            continue
        k = rec["file"]
        source = target / (k + ".parquet")
        if hashlib.sha256(source.read_bytes()).hexdigest() != rec["sha256"]:
            raise ValueError(f"{source} 保存样本校验失败")
        wanted = [p for p in pairs if p["file"] == k]
        if not wanted:
            continue
        jobs, mapping = mirrored_jobs(wanted, rounds)
        res = subprocess.run([binary(), "replay", source, k, target], input=jobs,
                             text=True, stdout=subprocess.PIPE, env=env(meta), check=True)
        results = {}
        for row, line in enumerate(csv.reader(res.stdout.splitlines())):
            job, rep, pos, sink, role, wall, cpu, size = line
            pid, block = mapping[job]
            medium_order = (row // rounds) % 2
            if (sink != ("memory", "file")[(medium_order + int(job)) % 2]
                    or not 0 <= int(rep) < rounds//2 or int(pos) != row % 2
                    or role != ("normal", "case")[(int(rep) + int(pos) + int(job)) % 2]):
                raise ValueError("镜像顺序与计划不符")
            repeat = block * (rounds//2) + int(rep)
            key = (pid, sink, role, repeat)
            if key in results or min(int(wall), int(cpu), int(size)) <= 0:
                raise ValueError("重复或非法回放计时")
            results[key] = (int(wall), int(cpu), int(size), int(pos))
            raw.append([k, pid, repeat, *line[2:], block, medium_order])
        if len(results) != 4 * rounds * len(wanted):
            raise ValueError("回放样本数量不符")
        for p in wanted:
            for sink in ("memory", "file"):
                a, b = ([results[p["pair"], sink, role, i] for i in range(rounds)]
                        for role in ("case", "normal"))
                if (any(m[3] + n[3] != 1 for m, n in zip(a, b))
                        or sum(m[3] for m in a) != rounds//2):
                    raise ValueError("未交错")
                if any(len({x[2] for x in sample}) != 1 for sample in (a, b)):
                    raise ValueError("固定批次的复写字节数改变")
                summary.append([meta["name"], k, p["pair"], p["case_batch"], p["normal_batch"],
                                p["case_original_ns"], p["normal_original_ns"], sink, rounds,
                                *[statistics.median(v[j] for v in sample)
                                  for j in (0, 1, 2) for sample in (a, b)],
                                *[statistics.median(m[j] / n[j] for m, n in zip(a, b))
                                  for j in (0, 1)]])
    save(target / "replay_raw.csv", "file pair repeat position medium role wall_ns cpu_ns bytes "
         "block medium_order", raw)
    save(target / "replay_summary.csv", "name file pair case_batch normal_batch case_original_ns "
         "normal_original_ns medium rounds case_wall_ns normal_wall_ns case_cpu_ns normal_cpu_ns "
         "case_bytes normal_bytes paired_wall_ratio paired_cpu_ratio", summary)
    print("tail_replay verified", target, len(raw), "timed writes", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="action", required=True)
    cmds.add_parser("build")
    ex = cmds.add_parser("extract")
    ex.add_argument("source", type=Path)
    ex.add_argument("target", type=Path)
    rep = cmds.add_parser("replay")
    rep.add_argument("target", type=Path)
    rep.add_argument("--rounds", type=int, default=100)
    args = parser.parse_args()
    if args.action == "build":
        build()
    elif args.action == "extract":
        extract(args.source, args.target)
    else:
        replay(args.target, args.rounds)
