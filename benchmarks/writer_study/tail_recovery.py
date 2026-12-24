"""按实际接收时刻区分慢行情与 Record 队满、恢复期的时间关系，仅离线读归档。

python3 -B benchmarks/writer_study/tail_recovery.py results/benchmarks/writer-tail

n 是正式计划的全部行情。slow 是其中接收至 Book 更新 >1 ms 的条数。
mask0 是 [接收, 更新) 与 Record/Feed 满重试、快照、≥50µs Apply 均不相交的子集。
按接收时刻（不是整段延迟）互斥分类，全部区间左闭右开，时间相对正式窗口起点。
full 只指正在 Record 满重试。recovery 为触发后、恢复确认前且不在 full 内，
含重试间的空隙和用于确认的连续低水位样本，不能认定这些行情都曾积压。
other 仅指未进入上述时段，不排除调度、下游争用或早先积压仍有影响。
left_unknown 为预热时已结束的队满在正式窗首次确认恢复或再次队满前的部分；
outside 为接收时刻落在正式墙钟窗口之外的正式序号，仍保留完整重合校验。
若到关窗没有恢复，episode 的 end_ms 只是观察截止，保留 right_censored 标记。
"""
import argparse
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
import csv
import gzip
from pathlib import Path

from tail_event_audit import MS, check, load, read, work

POLICIES = ((128, 5), (64, 5), (256, 5), (128, 1), (128, 10))
CLASSES = ('full', 'recovery', 'other', 'left_unknown', 'outside')
EPISODE_FIELDS = ('name episode begin_ms end_ms observed_ms left_censored right_censored '
                  'last_full_end_ms full_ms recovery_ms record_blocks slow_full '
                  'slow_recovery mask0_recovery').split()


def count(times, a, b):
    return bisect_left(times, b) - bisect_left(times, a)


def samples(folder, trial, row, spans, reference):
    """独立按二分查找交集并与事件审查脚本的逐类前缀和结果交叉核验。"""
    first = 100001 + trial['warm'] * trial['rate']
    stop = first + row['n']
    recvs, unmarked, marked = array('q'), array('q'), array('q')
    counts = Counter()
    prev = (0, 0, 0, 0)
    with gzip.open(folder/'slow.csv.gz', 'rt', newline='') as f:
        stream = csv.reader(f)
        check(next(stream) == ['seq','recv_ns','book_ns','add_ns'], f'{folder} 慢行情列错误')
        for line in stream:
            seq, recv, book, add = map(int, line)
            check(first <= seq < stop and seq > prev[0] and book-recv > MS and add >= book and
                  recv >= prev[1] and book >= prev[2] and add >= prev[3], f'{folder} seq {seq} 倒序')
            prev = seq, recv, book, add
            mask = 0
            for bit, axis in enumerate(spans.values()):
                i = bisect_right(axis.end, recv)
                if i < len(axis.begin) and axis.begin[i] < book:
                    mask |= 1 << bit
            counts[mask] += 1
            recvs.append(recv)
            if not mask:
                unmarked.append(recv)
            if mask & 1:
                marked.append(recv)
    check(len(recvs) == row['over_1ms'] <= row['n'], f'{folder} 慢行情总数不符')
    if reference is not None:
        check(all(reference[m] == counts[m] for m in range(16)), f'{folder} 与事件掩码核验不符')
    return {'slow':recvs, 'mask0':unmarked, 'record_overlap':marked}


def clipped(axis, lo, hi):
    return [(max(a, lo), min(b, hi)) for a,b in zip(axis.begin,axis.end) if b>lo and a<hi]


def windows(folder, lo, hi, spans, recvs):
    """只用完整毫秒。排除两种队满跨过本毫秒、但在采样点前刚结束的假恢复。"""
    millis = (hi-lo)//MS
    busy = bytearray(millis)
    for kind in ('record','feed'):
        for a,b in clipped(spans[kind],lo,hi):
            i,j = (a-lo)//MS, (b-lo+MS-1)//MS
            busy[i:j] = b'\x01' * (j-i)
    levels = []
    last = None
    with gzip.open(folder/'actual_ms.csv.gz','rt') as stream:
        check(next(stream).strip() == 'ms,received,updated,added,pre_book,pre_add,over_1ms_by_recv',
              f'{folder} 毫秒列错误')
        for line in stream:
            j, received, updated, added, pb, pa, slow = map(int,line.split(','))
            a = lo + j*MS
            check(j == len(levels) and j < millis and min(received,updated,added,pb,pa)>=0 and
                  slow == count(recvs,a,a+MS) <= received, f'{folder} 毫秒 {j} 接收计数异常')
            if last:
                check((last[0]+received-updated,last[1]+updated-added) == (pb,pa),
                      f'{folder} 毫秒 {j} 未完成数不守恒')
            last = pb,pa
            levels.append(max(pb,pa) if not busy[j] else None)
    check(len(levels)==millis, f'{folder} 毫秒记录不全')
    return levels


def classify(base, lo, hi, record, levels, streams, threshold, width):
    good = 0
    stops = []
    for i, level in enumerate(levels):
        good = good+1 if level is not None and level < threshold else 0
        if good >= width:
            stops.append(lo+(i+1)*MS)
    # 每次新的重试会重置计数。因此首次确认前的所有 Record 重试归在同一段。
    blocks = clipped(record,lo,hi)
    prior = bisect_right(record.end,lo)
    first_full = blocks[0][0] if blocks else hi
    left_end = min(first_full, stops[0] if stops else hi) if prior else lo
    episodes = []
    i = 0
    while i<len(blocks):
        a = blocks[i][0]
        pos = bisect_left(stops, blocks[i][1]+width*MS)
        end = stops[pos] if pos<len(stops) else hi
        j = i+1
        while j<len(blocks) and blocks[j][0]<end:
            j+=1
        part = blocks[i:j]
        full = sum(y-x for x,y in part)
        check(part[-1][1]<=end and full<=end-a, '恢复期间重试越界')
        in_full = sum(count(streams['slow'], x,y) for x,y in part)
        episodes.append(dict(name=base['name'], episode=len(episodes)+1, begin_ms=(a-lo)/MS,
            end_ms=(end-lo)/MS, observed_ms=(end-a)/MS,
            left_censored=int(a==lo and record.begin[prior]<lo),
            right_censored=int(pos==len(stops)), last_full_end_ms=(part[-1][1]-lo)/MS,
            full_ms=full/MS, recovery_ms=(end-a-full)/MS, record_blocks=j-i,
            slow_full=in_full, slow_recovery=count(streams['slow'],a,end)-in_full,
            mask0_recovery=count(streams['mask0'],a,end)))
        i = j
    summary = dict(**base, threshold=threshold, consecutive_ms=width,
                   record_blocks=len(blocks), episodes=len(episodes),
                   right_censored=sum(x['right_censored'] for x in episodes),
                   left_unknown_ms=(left_end-lo)/MS,
                   full_ms=sum(y-x for x,y in blocks)/MS,
                   recovery_ms=round(sum(x['recovery_ms'] for x in episodes),6))
    for key, times in streams.items():
        full = sum(count(times,a,b) for a,b in blocks)
        inside = count(times,lo,hi)
        left = count(times,lo,left_end)
        covered = sum(count(times,lo+round(x['begin_ms']*MS),lo+round(x['end_ms']*MS))
                      for x in episodes)
        values = (full,covered-full,inside-left-covered,left,len(times)-inside)
        check(min(values)>=0 and sum(values)==len(times), f"{base['name']} {key} 分类错误")
        summary.update({key+'_'+k:v for k,v in zip(CLASSES, values)})
    for k in CLASSES:
        check(summary['mask0_'+k]+summary['record_overlap_'+k]<=summary['slow_'+k],
              f"{base['name']} {k} 交集错误")
    check(not summary['mask0_full'] and summary['record_overlap_full']==summary['slow_full']
          and summary['mask0_recovery']==sum(x['mask0_recovery'] for x in episodes)
          and summary['slow_recovery']==sum(x['slow_recovery'] for x in episodes),
          f"{base['name']} 事件分组异常")
    return summary,episodes


def inspect(folder, trial, reference=None):
    row=load(folder/'row.json')
    check(folder.name==trial['name']==row['name'] and trial['exits']==[0,0] and
          row['n']==trial['rate']*trial['seconds'], f'{folder} 试验身份或分母不符')
    lo=int(next(read(folder/'publisher.csv'))['origin']) + trial['warm']*1000*MS
    hi=lo + trial['seconds']*1000*MS
    spans,_=work(folder)
    streams=samples(folder,trial,row,spans,reference)
    levels=windows(folder,lo,hi,spans,streams['slow'])
    base=dict(name=folder.name, phase=trial['phase'], arm=trial.get('arm',''),
              all_ok=row['all_ok'], n=row['n'], slow=len(streams['slow']),
              record_overlap=len(streams['record_overlap']),no_overlap=len(streams['mask0']),
              masks_checked=int(reference is not None))
    results=[classify(base,lo,hi,spans['record'],levels,streams,*p) for p in POLICIES]
    run,episodes=results[0]
    check(run['record_blocks']==row['record_blocks'] and
          round(run['full_ms']*MS)==round(row['record_block_ms']*MS),
          f'{folder} 重试核验不符')
    return run,episodes,[r for r,_ in results]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path)
    args=parser.parse_args()
    audits={}
    path=args.root/'event_audit/masks.csv'
    if path.exists():
        for r in read(path):
            cells=audits.setdefault(r['name'],{})
            mask=int(r['mask'])
            check(0<=mask<16 and mask not in cells, f'{path} 掩码重复或无效')
            cells[mask]=int(r['slow'])
    runs,episodes,policies=[],[],[]
    for path in sorted((args.root/'trials').glob('*/trial.json')):
        trial=load(path)
        if trial['status']!='CHECKED' or trial['seconds']<60 or not (path.parent/'actual_ms.csv.gz').exists():
            continue
        ref=audits.get(path.parent.name)
        check(not audits or ref is not None and len(ref)==16, f'{path} 缺少对应的掩码审查')
        run,items,options=inspect(path.parent,trial,ref)
        runs.append(run)
        episodes.extend(items)
        policies.extend(options)
    check(runs,'未找到 ≥60 秒且保留毫秒时序的有效轮次')
    out=args.root/'recovery'
    out.mkdir(exist_ok=False)
    for key,rows in [('runs',runs),('episodes',episodes),('sensitivity',policies)]:
        with (out/(key+'.csv')).open('x',newline='',encoding='utf-8-sig') as f:
            writer=csv.DictWriter(f,fieldnames=EPISODE_FIELDS if key=='episodes' else list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    print(f"{len(runs)} runs, {len(episodes)} episodes, {sum(x['no_overlap'] for x in runs)} mask0")


if __name__=='__main__':
    main()
