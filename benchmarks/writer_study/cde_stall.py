"""受控停顿诊断，依赖 next/study/tail。仅替换独立构建副本，保留真实回读。
python3 -B benchmarks/writer_study/cde_stall.py --build
python3 -B benchmarks/writer_study/cde_stall.py --run C D E
python3 -B benchmarks/writer_study/cde_stall.py --summarize
"""
import argparse
import concurrent.futures
import csv
import gzip
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import numpy as np
from parallel import _once
import tail_memory

HERE = Path(__file__).resolve().parent
B = Path(os.environ['QW_BUILD']).resolve()
ROOT = Path(os.environ['QW_RESULTS']).resolve()
EXE = B/'cde-stall'/'study'
MS = 1000000


def require(cond, msg):
    if not cond:
        raise ValueError(msg)


def parquet(src):
    src = _once(src, '#include "tail_probe.inc"', '#include "tail_probe.inc"\n#include "cde_stall.inc"')
    src = _once(src, 'queue_(capacity_)', 'queue_(4)')
    src = _once(src, '  qtail::Save(span_count);', '  qtail::Save(span_count);\n  qstall::Save();')
    anchor = '    ParquetWriter::WriteBatch(sink, table, rows);'
    return _once(src, anchor, '    qstall::BeforeWrite(sink.file, *table, span_count);\n'+anchor)


def build():
    base = B/'next/study'
    require((base/'tail').is_file(), '先完成 tail_build.py')
    require('CMAKE_BUILD_TYPE:STRING=Release' in (B/'CMakeCache.txt').read_text().splitlines(), '需要 Release')
    EXE.parent.mkdir(parents=True, exist_ok=True)
    line = subprocess.check_output(['ninja','-t','commands','qbook_latency'], cwd=B, text=True).splitlines()[-1]
    link = shlex.split(line.split('&&')[1])
    link[link.index('-o')+1] = str(EXE)
    jobs = []
    stages = {'ServiceTrial','Service','Validate','WriterThread','FeedThread','BookThread','ParquetWriter'}
    for item in json.loads((B/'compile_commands.json').read_text()):
        src = Path(item['file'])
        if 'qbook_latency.dir/' not in item['command'] or src.stem not in stages:
            continue
        stages.remove(src.stem)
        cc = shlex.split(item['command'])
        idx = cc.index('-o') + 1
        old = cc[idx]
        obj = base/(src.name+'.o')
        if src.stem == 'FeedThread':
            obj = B/'study'/(src.name+'.o')
        if src.stem == 'BookThread':
            obj = base/'tail_BookThread.o'
        if src.stem in ('ServiceTrial','ParquetWriter'):
            target = EXE.parent/src.name
            code = (parquet((base/'tail_ParquetWriter.cpp').read_text()) if src.stem=='ParquetWriter'
                    else tail_memory.generate((base/src.name).read_text()))
            target.write_text(code)
            obj = target.with_suffix('.o')
            cc[idx] = str(obj)
            cc[cc.index(str(src))] = str(target)
            cc[1:1] = ['-I'+str(base), '-I'+str(HERE)]
            jobs.append(cc)
        else:
            require(obj.is_file(), f'缺少 {obj}')
        link[link.index(old)] = str(obj)
    require(not stages and len(jobs)==2, '编译目标不全')
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda cmd: subprocess.run(cmd, cwd=B, check=True), jobs))
    subprocess.run(link+['-Wl,--export-dynamic','-ldl'], cwd=B, check=True)
    print('stall binary', EXE, hashlib.sha256(EXE.read_bytes()).hexdigest(), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--build', action='store_true')
    action.add_argument('--run', nargs='+', choices=list('CDE'))
    action.add_argument('--summarize', action='store_true')
    parser.add_argument('--index', type=int, default=1)
    args = parser.parse_args()
    if args.build:
        build()
    else:
        from cde_stall_analysis import execute, summarize
        if args.run:
            execute(EXE, args.run, args.index)
        summarize(ROOT)
