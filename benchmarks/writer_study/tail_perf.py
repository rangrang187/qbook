"""只在单独的诊断轮上统计线程硬件开销，按 TID 和控制 FIFO 标记边界。"""
import argparse
import csv
import gzip
import json
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
import time

from tail_sched import start_info
from tail_tables import read, save, js, require
import writer_profile as profile

WARM = 5
SECONDS = 15
NS = 10**9
TIDS = ['book', 'writer', 'bg']
ROLES = dict(book='订单簿',writer='Writer 前台',bg='后台批写')
AUX = 'cpu-migrations,page-faults,mem_load_retired.l1_miss:u,mem_load_retired.l2_miss:u'
profile.EVENTS['stat']+=','+AUX

def wait_for(t):
    while True:
        to_go=t-time.monotonic_ns()
        if to_go<=0:return
        time.sleep(to_go/NS)

def compress(path):
    dest=path.with_name(path.name+'.gz')
    with gzip.open(dest,'xb',compresslevel=2) as f, path.open('rb') as stream:
        shutil.copyfileobj(stream,f)
    with gzip.open(dest,'rb') as f, path.open('rb') as raw:
        while True:
            b=f.read(262144)
            if b!=raw.read(262144):raise ValueError('压缩校验失败')
            if not b:break
    path.unlink()

def observe(mode,d,p):
    origin,tids=start_info(d,65)
    ids=TIDS if mode=='stat' else ['bg']
    ctr={}
    start=origin+WARM*NS
    stop=start+SECONDS*NS
    (p/'targets.json').write_text(json.dumps(dict(name=d.name,mode=mode,tids=tids,origin=origin,
                                                  start=start,end=stop),indent=2))
    try:
        for role in ids:
            sub=p/role
            sub.mkdir()
            ctr[role]=profile.Profile(sub,mode,tids[role])
        for when,cmd in ((start,'enable'),(stop,'disable')):
            wait_for(when)
            for obj in ctr.values():obj.switch(cmd)
        for obj in ctr.values():
            obj.close()
            if mode=='record':
                info=profile.collapse(obj.d)
                if not info['samples']:raise ValueError('没有有效栈样本')
                for fn in ['perf.report','perf.script','perf.ip']:
                    compress(obj.d/fn)
                # 已得逐个 IP、折叠栈和报告，二进制采样仅用于转换。
                (obj.d/'perf.data').unlink()
    finally:
        for obj in ctr.values():
            if obj.p.poll() is None:
                obj.p.terminate()
                try:obj.p.wait(timeout=5)
                except sp.TimeoutExpired:
                    obj.p.kill()
                    obj.p.wait()

def trial(r,mode,arm,idx):
    from tail_run import ARMS
    phase='perf'+mode
    name=f'{phase}-1250000-{idx}-{ARMS[arm]}'
    source=Path(os.environ['QW_SCRATCH'])/'runs'/name
    target=r/'perf'/name
    if source.exists() or (r/'trials'/name).exists():
        raise FileExistsError(name)
    target.mkdir(parents=True)
    print('perf start',time.strftime('%T',time.gmtime()),name,flush=True)
    process=sp.Popen([sys.executable,'-B',str(Path(__file__).resolve()),'observe',mode,str(source),str(target)])
    try:
        sp.run([sys.executable,'-B',str(Path(__file__).with_name('tail_run.py')),
                f'{phase}:{arm}:{idx}:{SECONDS}:2'],check=True)
        if process.wait(timeout=180):
            raise RuntimeError(f'{name} Perf 采集进程异常，完整服务原始证据保留')
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait()

def analyze(r):
    rows=[]
    symbols=[]
    for config in sorted((r/'perf').glob('*/targets.json')):
        p=config.parent
        m=js(config)
        name=m['name']
        t=r/'trials'/name
        entry=js(t/'trial.json')
        row=js(t/'row.json')
        assert m['origin']==int(read(t/'publisher.csv')[0]['origin']) and name==p.name
        assert entry['seconds']==SECONDS and entry['warm']==WARM and entry['exits']==[0,0]
        counts=read(t/'counts.csv')
        for part in sorted(p.glob('*/perf-window.json')):
            role=part.parent.name
            boundary=js(part)
            a,b=boundary['enable']
            c,d=boundary['disable']
            assert m['start']<=a<=b<c<=d and c>=m['end']
            cmd=js(part.parent/'perf-command.json')
            assert cmd[cmd.index('-t')+1]==str(m['tids'][role])
            report=dict(name=name,arm=entry['arm'],mode=m['mode'],idx=entry['index'],
                        role=role,thread=ROLES[role],tid=m['tids'][role],all_ok=row['all_ok'],
                        enable_min_us=(a-m['start'])/1000,enable_max_us=(b-m['start'])/1000,
                        disable_min_us=(c-m['end'])/1000,disable_max_us=(d-m['end'])/1000,
                        within_5ms=max(b-m['start'],d-m['end'])<=5000000)
            if m['mode']=='stat':
                fields={}
                with (part.parent/'perf.csv').open() as f:
                    for line in csv.reader(f,delimiter=';'):
                        if len(line)<5 or line[0].startswith('#'):continue
                        v=line[0].strip()
                        event=line[2].strip().split(':')[0]
                        fields[event]=(None if v.startswith('<') else float(v),float(line[4]))
                for k in ('cycles','instructions','task-clock','context-switches'):
                    require(k in fields and fields[k][0] is not None,'计数器不可读 '+k)
                key=dict(book='book',writer='added',bg='written')[role]
                # 采用原正式墙钟窗口的真实完成条数。计数器的启停误差另列，不承诺是相同一批序号。
                n=sum(int(x[key]) for x in counts)
                def value(key):return fields.get(key,(None,None))[0]
                report.update(completed=n,denominator=key,
                              counter_pct=min(x[1] for x in fields.values() if x[0] is not None),
                              cycles=int(value('cycles')),instructions=int(value('instructions')),
                              IPC=value('instructions')/value('cycles'),cycles_each=value('cycles')/n,
                              instructions_each=value('instructions')/n,cpu_ns_each=value('task-clock')*1e6/n,
                              branch_miss_pct=value('branch-misses')/value('branches')*100 if
                              value('branch-misses') is not None and value('branches') else None)
                report.update({k:v[0] if v[0]!=None else 'N/A' for k,v in fields.items() if k not in ('cycles','instructions')})
            else:
                v=js(part.parent/'hotspots.json')
                report.update(samples=v['samples'],lost=v['lost'],ip_only=v['ip_only'])
                for kind in ['leaf_modules','leaf_symbols','inclusive_and_leaf']:
                    for symbol,count in sorted(v[kind].items(),key=lambda pair:-pair[1]):
                        symbols.append(dict(name=name,arm=entry['arm'],thread=ROLES[role],category=kind,
                                            symbol=symbol,samples=count,pct=count*100/v['samples']))
            rows.append(report)
    if rows:save(r/'tables/perf.csv',rows)
    if symbols:save(r/'tables/perf_hotspots.csv',symbols)

if __name__=='__main__':
    cmd,*args=sys.argv[1:]
    if cmd=='observe':observe(args[0],Path(args[1]),Path(args[2]))
    elif cmd=='analyze':analyze(Path(args[0]))
    elif cmd=='run':
        r=Path(os.environ['QW_RESULTS'])
        for spec in args:
            mode,arm,idx=spec.split(':')
            assert mode in ('stat','record') and arm in ('A','B')
            trial(r,mode,arm,int(idx))
    else:raise ValueError(cmd)
