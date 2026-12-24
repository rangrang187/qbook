"""保存运行环境与所有实验目标的指纹。只记录真实可读的机器信息。"""
import hashlib
import json
import os
from pathlib import Path
import subprocess as sp

import next_prepare as prep

root = Path(os.environ['QW_RESULTS'])
build = Path(os.environ['QW_BUILD'])
out = root/'checks'
p = out/'environment.json'
if not p.exists():
    prep.environment()
info = json.loads(p.read_text())
info.update(parquet_disk='除 ram 组外，全部服务测量写入普通文件',
            memfd='ram 组用匿名内存文件，服务退出后复制核对。其余组只用 memfd 保存逐笔计时。',
            units='批次和线程计时为单调时钟。线程 CPU 以一个逻辑 CPU 为 100%。',
            clocks=['CLOCK_MONOTONIC','CLOCK_THREAD_CPUTIME_ID'],
            load=dict(instruments=100,seed=42,events_s=1250000,preload=100000,
                      batch=1024,queues=[16384,16384],network='同机 TCP ZeroMQ'),
            notes='对照在同一主机串行运行。独立采样按 TID 读 procfs，不把未知设备 I/O 或 perf 硬件事件计为 0。')
for name in ['next/study/tail','next/study/deep','next/study/bookdiag','tail-storage/tail','tail_replay','benchmarks/latency/qbook_latency']:
    info['executables'][name] = hashlib.sha256((build/name).read_bytes()).hexdigest()
info['machine']={}
for key in ['proc/sys/kernel/perf_event_paranoid','sys/fs/cgroup/cpu.max','sys/fs/cgroup/memory.max',
            'proc/sys/vm/dirty_ratio','proc/sys/vm/dirty_background_ratio','proc/sys/vm/dirty_writeback_centisecs']:
    path=Path('/')/key
    info['machine'][key]=path.read_text().strip() if os.access(path,os.R_OK) else 'N/A'
info['filesystem']=sp.check_output(['findmnt','-T',os.environ['QW_SCRATCH'],'-o','SOURCE,TARGET,FSTYPE'],text=True).strip()
info['tracepoints_available']=os.access('/sys/kernel/tracing/events/sched/sched_switch/id',os.R_OK)
p.write_text(json.dumps(info,ensure_ascii=False,indent=2))
(out/'binaries.sha256').write_text(''.join(f'{v}  {k}\n' for k,v in info['executables'].items()))
