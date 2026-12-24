"""把按计划序号划分的100 ms窗和按实际接收归类的1ms窗分别统计。"""
import numpy as np
import csv, gzip, os
from pathlib import Path

def report(main,root,out,write):
    summary,windows=[],[]
    for x in main:
        d=root/'trials'/x['name']
        with (d/'series.csv').open() as f:
            groups=list(csv.DictReader(f))
        assert [int(y['start_ms']) for y in groups]==list(range(0,60000,100))
        keys=dict(name=d.name,arm=x['arm'],index=x['index'])
        v=np.array([float(y['market_p999_us']) for y in groups])
        n=np.array([int(y['over_1ms']) for y in groups])
        assert n.sum()==x['over_1ms']
        for i,y in enumerate(groups):
            windows.append(dict(**keys,planned_ms=i*100,market_p999_us=v[i],over_1ms=n[i]))
        row=dict(**keys,market_p999_us=x['market_p999_us'],typical_window_us=np.median(v),
                window_p90_us=np.sort(v)[539],window_p99_us=np.sort(v)[593],
                worst_window_us=max(v),windows_gt1ms=sum(v>1000),
                slow_worst6_pct=100*np.sort(n)[-6:].sum()/n.sum() if n.sum() else '')
        # 实收节奏的描述性分层，分母是窗口内实际接收到的条数。剔除首、尾1秒避免跨界。
        with gzip.open(d/'pace_ms.csv.gz','rt') as f:
            a=dict(zip(f.readline().strip().split(','),np.loadtxt(f,delimiter=',',dtype='i8').T,strict=True))
        block=np.convolve((a['record_ns']>0).astype(int),np.ones(11,int),'same')>0
        dense=a['recv']>=2500
        middle=(a['ms']>=1000)&(a['ms']<59000)
        for k,mask in [('near_full',block),('burst_clear',~block&dense),('other',~block&~dense)]:
            take=middle&mask
            row[k+'_ms']=int(take.sum())
            r=int(a['recv'][take].sum())
            row[k+'_recv']=r
            for key in ['over1ms','ge100']:
                slow=int(a[key][take].sum())
                row[k+'_'+key]=slow
                row[k+'_'+key+'_ppm']=slow*1e6/r if r else ''
        summary.append(row)
    write('windows.csv',windows)
    write('time_summary.csv',summary)
    return summary
