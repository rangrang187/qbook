"""把长批写逐笔对应到挂起状态、等待点和系统累计计数。仅作同时段线索。"""
from pathlib import Path
import sys
from collections import Counter,defaultdict
from bisect import bisect_left
from tail_tables import read, save, js

def subset(v,a,b):
    return v[bisect_left(v,a,key=lambda x:x[0]):bisect_left(v,b,key=lambda x:x[0])]

def closest(rows,key,begin,end):
    prior=bisect_left(rows,begin,key=lambda v:v[0])-1
    later=bisect_left(rows,end,key=lambda v:v[0])
    if prior<0 or later>=len(rows):return {}
    a,b=rows[prior],rows[later]
    out={key+'_span_ms':(b[0]-a[0])/1e6}
    for k,x in a[1].items():
        y=b[1][k]
        if k in ['dirty_kib','writeback_kib','inflight']:
            out[key+'_'+k+'_before']=x
            out[key+'_'+k+'_after']=y
        elif min(x,y)>=0:
            out[key+'_'+k+'_delta']=y-x
    return out

def analyze(root):
    rows=[]
    for d in sorted((root/'sched').glob('*/sample.json')):
        path=d.parent
        meta=js(d)
        name=path.name
        t=js(root/'trials'/name/'trial.json')
        lo=meta['origin']+t['warm']*10**9
        observed=read(path/'events.csv.gz')
        device=defaultdict(list)
        if (path/'device.csv.gz').is_file():
            for v in read(path/'device.csv.gz'):
                device[v['device']].append((int(v['end_ns']),{k:int(v[k]) for k in ('writes','sectors_written','write_ms','inflight','io_ms','weighted_ms')}))
        wc=[]
        if (path/'kernel_wait.csv.gz').is_file():
            wc=[(int(x['wchan_begin']),x['symbol']) for x in read(path/'kernel_wait.csv.gz') if x['role']=='bg']
        sysvals=[(int(x['end_ns']),{k:int(x[k]) for k in ('dirty_kib','writeback_kib','io_some_us','cpu_some_us')})
                    for x in read(path/'system.csv.gz')]
        snapshots=[(int(v['end_ns']),v['state']) for v in read(path/'bg.csv.gz')]
        events={int(x['batch0']):x for x in observed if x['kind']=='write'}
        info={int(x['batch0']):x for x in read(root/'tables/matched.csv') if x['name']==name}
        idx={int(x['batch']):x for x in read(root/'trials'/name/'tail.csv.gz') if int(x['batch']) in events}
        for i,match in info.items():
            ev=events[i]
            a=int(ev['begin_ns'])+lo
            b=int(ev['end_ns'])+lo
            j=int(idx[i]['io_start'])
            k=j+int(idx[i]['io_max'])
            assert a<=j<=k<=b and b-a==round(float(match['wall_us'])*1000)
            area=subset(snapshots,j,k)
            counts=Counter(v for _,v in subset(wc,j,k))
            row=dict(name=name,batch0=i,file=match['file'],time_ms=(a-lo)/1e6,
                     wall_ms=(b-a)/1e6,cpu_ms=int(ev['probe_cpu_ns'])/1e6,
                     io_call_start_ms=(j-lo)/1e6,io_call_ms=(k-j)/1e6,
                     sample_write_d=ev['state_D'],sample_write_n=ev['samples'],
                     runq_touching_ms=int(ev['runq_touching_ns'])/1e6,
                     sample_call_d=sum(v=='D' for _,v in area),sample_call_n=len(area),
                     wchan=', '.join(f'{s} × {n}' for s,n in counts.most_common()) if counts else 'N/A')
            if k-j>=1_000_000:
                row.update(closest(sysvals,'host',j,k))
                for tag,dev in device.items():
                    row.update(closest(dev,tag,j,k))
            rows.append(row)
    if rows:
        save(root/'tables/kernel.csv',sorted(rows,key=lambda x:-x['wall_ms']))

if __name__=='__main__':
    analyze(Path(sys.argv[1]))
