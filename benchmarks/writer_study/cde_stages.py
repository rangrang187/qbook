"""短诊断轮用 latency 原有探针，每 32 条采一条。只对同一批样本求分段均值。"""
import csv, gzip, json
import numpy as np
from latency_analysis import stats

def analyze(d):
    row = json.loads((d/'row.json').read_text())
    n, rate = row['n'], row['rate']
    start = row['warm'] * rate
    def vec(k):
        file = k if isinstance(k,str) else 't'+str(k)
        return np.memmap(d/(file+'.bin'), dtype='i8', mode='r')
    indices = vec('index')
    cut = (indices>=start) & (indices<start+n)
    i = indices[cut]
    recv,book = vec(2)[i],vec(10)[i]
    de0,de1,lo,hi,pop,apply = (vec(k)[cut] for k in [3,4,15,5,6,7])
    for x,y in [(recv,de0),(de0,de1),(de1,lo),(lo,hi),(lo,pop),(pop,apply),(apply,book)]:
        assert np.all(y>=x), '探针时间倒序'
    # 入队对消费者的可见时刻只能界定在成功 try_push 开始和结束之间。
    total=book-recv
    wait=np.maximum(0,pop-hi)
    stages = dict(decode=de1-de0,feed_other=de0-recv+lo-de1,send_handoff=np.minimum(pop,hi)-lo,
                  queue_lower=wait,book_dispatch=apply-pop,apply=book-apply)
    assert np.array_equal(sum(stages.values()),total)
    stages.update(total=total,queue_upper=pop-lo)
    # 分位点并列的样本按原始序号选择，与 cde_pace 同口径。
    boundary=round(row['market_p999_us']*1000)
    all_delay=vec(10)[start:start+n]-vec(2)[start:start+n]
    need=n//1000-np.count_nonzero(all_delay>boundary)
    top=total>boundary
    if need:
        last=np.flatnonzero(all_delay==boundary)[need-1]+start
        top |= (total==boundary)&(i<=last)
    mask=(total>=100000)|top
    fields=dict(seq=i+100001,recv=recv,enq0=lo,enq1=hi,pop=pop,before=apply,book=book,top=top.astype(int))
    with gzip.open(d/'stage_tail.csv.gz','wt') as f:
        w=csv.writer(f)
        w.writerow(fields)
        w.writerows(zip(*(x[mask] for x in fields.values()),strict=True))
    rows=[]
    for group,sel in [('all',slice(None)),('top',top),('ge100us',total>=100000)]:
        if total[sel].size:
            for key,x in stages.items():
                rows.append(dict(name=d.name,group=group,stage=key,**stats(x[sel])))
    with (d/'sampled.csv').open('w') as f:
        w=csv.DictWriter(f,fieldnames=rows[0])
        w.writeheader()
        w.writerows(rows)
    with (d/'waits.csv').open() as f, (d/'snapshots.csv').open('w') as out:
        w=csv.writer(out)
        w.writerow(['begin','end'])
        for x in csv.DictReader(f):
            if x['kind']=='snapshot': w.writerow((x['begin'],x['end']))
