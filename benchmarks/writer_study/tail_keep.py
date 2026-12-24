"""服务退出、读回阶段单独留存长测内所有≥1ms写批、相邻交批和交接等位异常，不修改试验运行。"""
import csv
import os
import json
import subprocess
import time
import sys
from collections import defaultdict
from pathlib import Path
from tail_replay import binary, env
from next_run import settings, TEMP, ROOT

def read(p):
    with p.open() as f:
        return list(csv.DictReader(f))

def extract(d):
    t=json.loads((d/'trial.json').read_text())
    label=d.name.split('-')[-1]
    dest=ROOT/'retained'/d.name
    dest.mkdir(parents=True,exist_ok=False)
    base=int((d/'origin').read_text())+t['warm']*10**9
    end=base+t['seconds']*10**9
    groups=read(d/'batches.csv')
    writes=read(d/'write.csv')
    slots=read(d/'drain.csv')
    assert len(groups)==len(slots)==len(writes)
    selected=set()
    reasons={}
    for i, (w,s) in enumerate(zip(writes,slots)):
        flag=[]
        for row,key in [(w,'write'),(s,'acquire')]:
            a,b=map(int,row.values())
            if b-a>=1000000 and b>base and a<end:
                flag.append(key)
        if flag:
            selected.update((i-1,i,i+1))
            reasons[i]='+'.join(flag)
    byfile=defaultdict(list)
    counts=defaultdict(int)
    source=defaultdict(int)
    saved=defaultdict(int)
    with (dest/'index.csv').open('x',newline='') as f:
        z=csv.writer(f)
        z.writerow(['batch0','file','file_group0','saved_group0','offset','rows','reason'])
        for i,r in enumerate(groups):
            k=r['file'].split('.')[0]
            n=int(r['rows'])
            byfile[k].append(f"{counts[k]} {n} {int(i in selected)}\n")
            if i in selected:
                z.writerow([i,k,source[k],saved[k],counts[k],n,reasons.get(i,'neighbor')])
                saved[k]+=1
            source[k]+=1
            counts[k]+=n
    for k in byfile:
        if not saved[k]:continue
        p,=(d/'parquet').rglob(k+'.parquet')
        subprocess.run([binary(),'extract',p,k,dest/p.name],input=''.join(byfile[k]),env=env(settings(label)),text=True,check=True)
    print(d.name,'slow',len(reasons),'retained',dict(saved),flush=True)

if __name__=='__main__':
    for n in sys.argv[1:]:
        d=TEMP/'runs'/n
        while not (d/'verify.log').is_file():
            if (ROOT/'trials'/n).exists():raise RuntimeError('已错过保留窗口 '+n)
            if (d/'trial.json').exists() and 'ERROR' in (d/'trial.json').read_text():raise RuntimeError(n)
            time.sleep(1)
        extract(d)
