"""独立 Book 诊断组，按 TID 观察 PERF_RECORD_SWITCH。时钟与实际收取时间同源。"""
from pathlib import Path
import json
import os
import sys
import subprocess as sp
import time
import gzip
from tail_sched import start_info

def capture(arm,idx):
    from tail_run import ARMS
    name=f'bookdiag-1250000-{idx}-{ARMS[arm]}'
    root=Path(os.environ['QW_RESULTS'])
    d=Path(os.environ['QW_SCRATCH'])/'runs'/name
    p=root/'switch'/name
    p.mkdir(parents=True,exist_ok=False)
    origin,tids=start_info(d,70)
    roles=('book','writer','bg','feed')
    procs=','.join(str(tids[k]) for k in roles)
    cmd=['sudo','-n','perf','record','-e','dummy','-k','mono','--no-buildid','--switch-events',
         '--sample-cpu','-T','-t',procs,'-o','-']
    with os.fdopen(os.memfd_create('switch'), 'w+b') as f, (p/'capture.log').open('xb') as log:
        start=time.monotonic_ns()
        detail=dict(origin=origin,tids=tids,start_ns=start,name=name,cmd=cmd)
        (p/'targets.json').write_text(json.dumps(detail,indent=1))
        rec=sp.run(cmd,stdout=f,stderr=log,timeout=140)
        detail.update(end_ns=time.monotonic_ns(),code=rec.returncode,bytes=f.tell())
        (p/'targets.json').write_text(json.dumps(detail,indent=1))
        rec.check_returncode()
        f.seek(0)
        with gzip.open(p/'switch.txt.gz','xb',compresslevel=2) as dst:
            proc=sp.Popen(['sudo','-n','perf','script','-i','-','--show-switch-events',
                           '--ns','--show-lost-events'],stdin=f,stderr=log,stdout=sp.PIPE)
            while chunk:=proc.stdout.read(1<<18):
                dst.write(chunk)
            if proc.wait():raise RuntimeError('未能解码调度记录')
    print(name,'switch trace',detail['bytes'],'bytes')

def book(arm,idx):
    watcher=sp.Popen([sys.executable,'-B',__file__,'observe',arm,idx])
    try:
        sp.run([sys.executable,'-B',str(Path(__file__).with_name('tail_book.py')),
                '--run',arm,idx,'--seconds','60'],check=True)
        if watcher.wait(timeout=30):print('未取得完整的独立调度记录，需查看采集日志',flush=True)
    finally:
        if watcher.poll() is None:
            watcher.terminate()
            watcher.wait()

if __name__=='__main__':
    if sys.argv[1]=='observe':capture(*sys.argv[2:])
    elif sys.argv[1]=='run':book(*sys.argv[2:])
