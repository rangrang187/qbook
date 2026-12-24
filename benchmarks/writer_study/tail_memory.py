"""同一二进制的 F 组文件与 memfd 对照。须先构建 tail 和 tail_replay。

python3 -B benchmarks/writer_study/tail_memory.py --build
python3 -B benchmarks/writer_study/tail_memory.py --run disk:1 ram:1 ram:2 disk:2

沿用 QW_BUILD、QW_RESULTS、QW_SCRATCH 和实验的 PYTHONPATH。只在临时构建目录
替换 ServiceTrial.cpp 副本。复制到校验目录只发生于 RunServiceImpl 成功返回后。
"""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import time

HERE = Path(__file__).resolve().parent
B = Path(os.environ["QW_BUILD"]).resolve()
EXE = B / "tail-storage" / "tail"
FILES = {"orders.parquet","trades.parquet","cancels.parquet","books.parquet","levels.parquet"}


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def generate(text):
    from parallel import _once
    text = '#include "tail_memory.h"\n' + text
    text = _once(text,"  detail::WriterHooks writer;", """  detail::WriterHooks writer;
  Require(t.Timed(), "存储对照仅接受计时轮");
  tail_memory::Storage storage;
  writer.output_factory = [&](const auto& path) { return storage.Open(path); };""")
    anchor = '          "DATA_LOSS: 阶段计数不一致");'
    return _once(text, anchor, anchor + "\n  storage.Export(returned);")


def build():
    base = B / "next/study"
    check((base/"tail").is_file(), "先构建 tail 诊断程序")
    check("CMAKE_BUILD_TYPE:STRING=Release" in (B/"CMakeCache.txt").read_text().splitlines(),
          "需要 Release")
    EXE.parent.mkdir(parents=True, exist_ok=True)
    link = subprocess.check_output(["ninja","-t","commands","qbook_latency"],cwd=B,
                                   text=True).splitlines()[-1]
    link = shlex.split(link.split("&&")[1])
    link[link.index("-o")+1] = str(EXE)
    stages = {"ServiceTrial", "Service", "Validate", "WriterThread",
              "FeedThread", "BookThread", "ParquetWriter"}
    for entry in json.loads((B/"compile_commands.json").read_text()):
        src = Path(entry["file"])
        if "qbook_latency.dir/" not in entry["command"] or src.stem not in stages:
            continue
        stages.remove(src.stem)
        cc = shlex.split(entry["command"])
        index = cc.index("-o")+1
        old = cc[index]
        obj = base / (src.name+".o")
        if src.stem == "FeedThread":
            obj = B / "study" / (src.name+".o")
        if src.stem in ("ParquetWriter","BookThread"):
            obj = base / ("tail_"+src.stem+".o")
        if src.stem == "ServiceTrial":
            target = EXE.parent / src.name
            target.write_text(generate((base/src.name).read_text()))
            obj = target.with_suffix(".o")
            cc[index] = str(obj)
            cc[cc.index(str(src))] = str(target)
            cc[1:1] = ["-I"+str(base), "-I"+str(HERE)]
            subprocess.run(cc, cwd=B, check=True)
        check(obj.is_file(), f"缺少 {obj}")
        link[link.index(old)] = str(obj)
    check(not stages, f"缺少实验对象 {stages}")
    subprocess.run(link+["-Wl,--export-dynamic","-ldl"],cwd=B,check=True)
    print("storage binary",EXE,hashlib.sha256(EXE.read_bytes()).hexdigest(),flush=True)


def read(path):
    with path.open() as f:
        return list(csv.DictReader(f))


def audit(d):
    meta = json.loads((d/"trial.json").read_text())
    mode = os.environ["QN_STORAGE"]
    check(meta["phase"] == mode and meta["status"] == "CHECKED"
          and meta["exits"] == [0,0], "存储模式或进程退出状态异常")
    svc, = read(d/"service.csv")
    returned = int(svc["returned"])
    check(int(svc["close_end"]) <= int(svc["writer_join"]) <= returned,
          "关闭顺序异常")
    info = read(d/"storage.csv")
    sizes = {x["file"]:int(x["bytes"]) for x in read(d/"compression.csv")}
    check(len(info) == 5 and {x["file"] for x in info} == FILES == set(sizes), "文件清单异常")
    elapsed = 0
    previous = returned
    for x in info:
        file = x["file"]
        check(x["mode"] == mode and int(x["returned_ns"]) == returned, "模式或服务时间不符")
        check(int(x["source_bytes"]) == int(x["output_bytes"]) == sizes[file] > 0,
              f"{file} 原始、复制、独立读回长度不一致")
        begin, end = int(x["copy_begin_ns"]), int(x["copy_end_ns"])
        if mode == "ram":
            check(previous <= begin <= end, "导出早于测量结束")
            elapsed += end-begin
            previous = end
        else:
            check(begin == end == 0, "对照组不应复制文件")
    check(sum(sizes.values()) == meta["parquet_bytes"], "五类文件合计大小异常")
    meta.update(QN_STORAGE=mode,copy_ns=elapsed,storage_bytes=sizes)
    (d/"trial.json").write_text(json.dumps(meta,indent=1))
    print("storage checked",d.name,sum(sizes.values()),"copy_ms",round(elapsed/1e6,3),flush=True)


def resources():
    with Path("/proc/meminfo").open() as f:
        return {x.split(":")[0]:int(x.split()[1]) for x in f
                if x.split(":")[0] in ("MemAvailable","Dirty","Writeback","Shmem")}


def run(jobs,seconds,level):
    import tail_run
    check(EXE.is_file(),"请先运行 --build")
    tail_run.BASE = EXE.with_name("study")
    old = tail_run.compact
    def checked(d):
        audit(d)
        old(d)
    tail_run.compact = checked
    fingerprint = hashlib.sha256(EXE.read_bytes()).hexdigest()
    for spec in jobs:
        mode, index = spec.split(":")
        check(mode in ("disk","ram") and int(index)>0,"指定 disk:编号 或 ram:编号")
        phase = f"{mode}-1250000-{int(index)}-{tail_run.ARMS['F']}"
        check(not (tail_run.ROOT/"trials"/phase).exists(), f"结果已经存在 {phase}")
        os.environ["QN_STORAGE"] = mode
        print("storage start",phase,"level",level,"KiB",resources(),flush=True)
        tail_run.trial(mode, "F", int(index), seconds, level)
        m = json.loads((tail_run.ROOT/"trials"/phase/"trial.json").read_text())
        check(m["QN_STORAGE"]==mode and m["binary_sha"]==fingerprint,
              "程序或输出介质与计划不符")
        print("storage finish",phase,"KiB",resources(),flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--build",action="store_true")
    action.add_argument("--run",nargs="+")
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--level", type=int, choices=(1,2,3), default=2)
    args = parser.parse_args()
    if args.build:
        build()
    else:
        run(args.run,args.seconds,args.level)
