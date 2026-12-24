"""用 TID 实际调出与再次运行的时间核对 Book 异常和 Writer 的已通知等待。
没有唤醒事件，不区分阻塞和就绪后排队。只分析单独的 Book 诊断组。
"""
from pathlib import Path
from bisect import bisect_left,bisect_right
import csv
import gzip
import re
import sys
from collections import Counter,defaultdict
from tail_tables import read,save,js,require

MS=1000000
SEC=MS*1000
# perf script --ns 输出 TID、CPU 及 CLOCK_MONOTONIC 的秒和纳秒。
SW=re.compile(r'(\d+)\s+\[(\d+)\]\s+(\d+)\.(\d{9}):\s+PERF_RECORD_SWITCH\s+(IN|OUT)\s*(.*)$')

def trace(p,conf):
    names={int(v):k for k,v in conf['tids'].items()}
    seen=defaultdict(list)
    loss=[]
    with gzip.open(p/'switch.txt.gz','rt') as data:
        for line in data:
            if 'LOST' in line or 'lost' in line:
                loss.append(line[:140])
            if 'PERF_RECORD_SWITCH' not in line:continue
            m=SW.search(line)
            require(m is not None,'未识别的调度行 '+line)
            tid,cpu,sec,ns,mode,reason=m.groups()
            seen[names[int(tid)]].append((int(sec)*SEC+int(ns),mode,int(cpu),reason.strip()))
    if loss:raise ValueError(str(loss[:2]))
    result={}
    for role,items in seen.items():
        open_event=None
        closed=[]
        for n,(t,mode,cpu,flag) in enumerate(items):
            if n:require(t>=items[n-1][0],role+' 时刻逆序')
            if mode=='OUT':
                require(open_event is None,'没有再次运行记录 '+role)
                open_event=(t,cpu,flag)
            elif open_event is not None:
                a,start,why=open_event
                require(a<=t,'调度时间倒退')
                closed.append((a,t,start,cpu,why))
                open_event=None
            else:require(n==0,'没有调出记录 '+role)
        result[role]=closed
    return result

def union(pairs):
    out=[]
    for a,b in sorted(pairs):
        if out and a<=out[-1][1]: out[-1]=(out[-1][0],max(b,out[-1][1]))
        else:out.append((a,b))
    return out

def complement(a,b,spans):
    start=a
    for x,y in spans:
        if x>=b:break
        if y<=start:continue
        if start<x:yield start,min(x,b)
        start=max(start,y)
    if start<b:yield start,b

class Calendar:
    def __init__(self,rows):
        self.rows=rows
        self.stops=[x[1] for x in rows]
    def during(self,a,b):
        i=bisect_right(self.stops,a)
        while i<len(self.rows):
            x,y,c1,c2,why=self.rows[i]
            if x>=b:break
            if max(x,a)<min(y,b):yield max(x,a),min(y,b),c1,c2,why
            i+=1

def totals(cal,parts):
    w=[e for a,b in parts for e in cal.during(a,b)]
    return dict(off_us=sum(y-x for x,y,*_ in w)/1000,intervals=len(w),
                max_off_us=max((y-x for x,y,*_ in w),default=0)/1000,
                preempt_us=sum(y-x for x,y,u,v,flag in w if 'preempt' in flag)/1000,
                changed_cpu=sum(int(c1!=c2) for x,y,c1,c2,why in w))

def one(root,p,observations,dst):
    conf=js(p/'targets.json')
    name=p.name
    folder=root/'trials'/name
    trial=js(folder/'trial.json')
    assert trial['status']=='CHECKED' and trial['name']==name==conf['name']
    assert int(read(folder/'publisher.csv')[0]['origin'])==conf['origin']
    start=conf['origin']+trial['warm']*SEC
    end=start+trial['seconds']*SEC
    require(conf['start_ns']<start and conf['end_ns']>end and not conf['code'],f'{name} 采集窗口无效')
    spans=trace(p,conf)
    mask=union([(int(z['begin']),int(z['end'])) for z in read(folder/'record_blocks.csv')]
             +[(int(z['begin']),int(z['end'])) for z in read(folder/'book_work.csv') if z['kind']=='2'])
    meta=dict(name=name,arm=trial['arm'])
    calendars={role:Calendar(events) for role,events in spans.items()}
    for role,tid in conf['tids'].items():
        require(role in calendars,role+' 无调度数据')
        cal=calendars[role]
        parts=list(cal.during(start,end))
        total=totals(cal,[(start,end)])
        dst['roles'].append(dict(**meta,role=role,tid=tid,**total,
            elapsed_ms=(end-start)/MS,over_1ms=sum(int(b-a>=MS) for a,b,*_ in parts),
            switched_pct=100*total['off_us']*1000/(end-start)))
        for a,b,s,t,why in parts:
            if b-a>=MS:
                dst['intervals'].append(dict(**meta,role=role,tid=tid,begin_ms=(a-start)/MS,end_ms=(b-start)/MS,
                                        off_us=(b-a)/1000,from_cpu=s,to_cpu=t,preempt=int('preempt' in why)))
    book=calendars['book']
    for obs in observations:
        if name!=obs['name']:continue
        a=start+round(float(obs['at_ms'])*MS)
        b=a+round(float(obs['active_us'])*1000)
        parts=list(complement(a,b,mask))
        useful=sum(y-x for x,y in parts)
        require(useful==round(float(obs['clean_us'])*1000),'不含队满及快照的区间复核不符')
        if useful<50000: continue
        total=totals(book,parts)
        assert 0<=total['off_us']<=useful/1000
        dst['events'].append(dict(**meta,seq=obs['seq'],begin_ms=obs['at_ms'],end_ms=(b-start)/MS,
                     clean_us=useful/1000,off_lower_us=obs['off_lower_us'],market_us=obs['market_us'],**total,
                     off_pct=100*total['off_us']*1000/useful,anchor_ivcsw=obs['anchor_ivcsw']))
    writer=calendars['writer']
    bg=calendars['bg']
    batches=read(folder/'groups.csv.gz')
    stats=read(folder/'tail.csv.gz')
    k=max(1,int(trial['QN_K']))
    for i,(g,t) in enumerate(zip(batches,stats,strict=True)):
        if i>=k and int(t['wait_calls']):
            # 通知结束至 wait 返回的墙钟间隔，与调度的交集不等于就绪队列等待。
            a=max(start,int(t['wait_begin']),int(stats[i-k]['release_notify']))
            b=min(end,int(t['wait_return']))
            if b-a>=MS:
                dst['calls'].append(dict(**meta,batch0=i,kind='notified',begin_ms=(a-start)/MS,
                      wall_us=(b-a)/1000,**totals(writer,[(a,b)])))
        if start<=int(g['write'])<end and int(g['end'])-int(g['write'])>=MS:
            a=int(g['write'])
            b=int(g['end'])
            dst['calls'].append(dict(**meta,batch0=i,kind='WriteTable',begin_ms=(a-start)/MS,
                          wall_us=(b-a)/1000,**totals(bg,[(a,b)])))

def analyze(root):
    obs=read(root/'bookdiag/events.csv')
    dst=defaultdict(list)
    for p in sorted((root/'switch').glob('*/targets.json')):
        one(root,p.parent,obs,dst)
    for kind,items in dst.items():
        save(root/'tables'/('switch_'+kind+'.csv'),items)
    print('perf switch evidence',{k:len(v) for k,v in dst.items()})

if __name__=='__main__':
    analyze(Path(sys.argv[1]).resolve())
