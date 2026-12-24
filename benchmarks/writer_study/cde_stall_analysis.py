"""按实际注入时钟分析，固定 250 ms 观察窗。pre_* 为阶段未完成数，并非精确队列长度。
恢复为从停顿结束起到连续五个完整毫秒采样点两侧未完成数均小于 128、
且这五毫秒内两侧没有队满重试。确认本身占五毫秒。未恢复的事件单列，不补零。
"""
import csv
import gzip
import json
import os
from collections import defaultdict
from statistics import median
import numpy as np
import tail_memory
import tail_run
import tail_probe_audit as audit
from tail_memory import check
from next_run import trial
import next_run
import reduce

MS = 1000000
WINDOW = 250


def rows(path):
    with (gzip.open if path.suffix == '.gz' else open)(path,'rt',encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def save(path, items):
    with (gzip.open if path.suffix=='.gz' else open)(path,'wt',newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(items[0]))
        w.writeheader()
        w.writerows(items)


def p999(dt):
    if len(dt)<1000:
        return None
    pos = len(dt) - len(dt)//1000 - 1
    return np.partition(dt,pos)[pos]/1000


def spans(d, kind):
    data = rows(d/(kind+'_blocks.csv'))
    return tuple(np.array([int(x[k]) for x in data],dtype='i8') for k in ('begin','end'))


def overlap(a,b,x,y):
    return np.maximum(0,np.minimum(b,y)-np.maximum(a,x)).sum()/MS


def analyze(d):
    m = json.loads((d/'trial.json').read_text())
    r = json.loads((d/'row.json').read_text())
    arm = next(k for k,v in tail_run.ARMS.items() if v==m['label'])
    check(m['status']=='CHECKED' and m['exits']==[0,0] and r['verified'], '服务或校验异常')
    storage = rows(d/'storage.csv')
    sizes = {x['file']:int(x['bytes']) for x in rows(d/'compression.csv')}
    ret = int(rows(d/'service.csv')[0]['returned'])
    check(len(storage)==5 and {x['file'] for x in storage}==set(sizes)==tail_memory.FILES and
          all(x['mode']=='ram' and int(x['returned_ns'])==ret<=int(x['copy_begin_ns'])<=int(x['copy_end_ns'])
              and int(x['source_bytes'])==int(x['output_bytes'])==sizes[x['file']]>0 for x in storage)
          and sum(sizes.values())==m['parquet_bytes'], 'memfd 导出或回读大小异常')
    settings = dict(arm=arm, QN_STORAGE='ram', physical=4, tail_level=1, stall_window_ms=WINDOW)
    for filename in ['trial.json','summary.json']:
        meta = json.loads((d/filename).read_text())
        meta.update(settings)
        (d/filename).write_text(json.dumps(meta,indent=1))
    (d/'cde.json').write_text(json.dumps(dict(mode='free',profile='stall',stride=0,**settings),indent=1))
    origin = int((d/'origin').read_text())+m['warm']*10**9
    recv = np.memmap(d/'t2.bin',mode='r',dtype='i8')
    sent = np.memmap(d/'send.bin',mode='r',dtype='i8').reshape(-1,2)[:,1]
    book = np.memmap(d/'t10.bin',mode='r',dtype='i8')
    add = (np.memmap(d/'add.bin',mode='r',dtype='u8')&((1<<62)-1)).view('i8')
    g = audit.load(d/'groups.csv.gz',audit.GROUPS)
    t = audit.load(d/'tail.csv',audit.TAIL)
    idx = np.flatnonzero(g.file=='orders')
    check(len(g)==len(t) and np.all(t.batch==np.arange(len(g))), '交接探针计数')
    record,feed = spans(d,'record'),spans(d,'feed')
    injections = [{k:int(v) for k,v in x.items()} for x in rows(d/'injection.csv')]
    check(len(injections)==25, '停顿数量')
    events,series = [],[]
    previous = True
    for i,x in enumerate(injections):
        j,a,b,dose = x['batch'],x['begin'],x['end'],x['target_ms']
        expected = (0,14,2,50,16)[(i+2*(i//5))%5]
        check(x['order']==3760+394*i and idx[x['order']-1]==j and g.rows[j]==1024
              and g.trigger[j]=='full' and x['first_seq']<x['last_seq'] and dose==expected and
              t.pick[j]<=a<=b<=g.write[j] and b-a>=dose*MS, '注入点或时钟不符')
        limit = injections[i+1]['begin'] if i+1<len(injections) else origin+m['seconds']*10**9
        stop = min(a+WINDOW*MS,limit)
        check(origin<a<limit<=origin+m['seconds']*10**9,'停顿超出正式窗口')
        grid = np.arange(-10,(limit-a)//MS+1,dtype='i8')
        edges = a+grid*MS
        ns,nr,nb,na = [np.searchsorted(v,edges) for v in (sent,recv,book,add)]
        pb,pa = nr-nb,nb-na
        check(np.min(pb)>=0 and np.min(pa)>=0,'阶段计数不守恒')
        busy = np.zeros(len(grid)-1,dtype=bool)
        row = dict(name=m['name'],arm=arm,index=m['index'],event=i+1,**x,
                   at_ms=(a-origin)/MS,actual_ms=(b-a)/MS,write_ms=(g.end[j]-g.write[j])/MS,
                   pre_book=pb[10],pre_add=pa[10],rate_ok=r['all_ok'],
                   pre_network=ns[10]-nr[10], sent=int(np.searchsorted(sent,stop)-ns[10]))
        for kind,(left,right) in [('record',record),('feed',feed)]:
            busy |= np.searchsorted(left,edges[1:])>np.searchsorted(right,edges[:-1],'right')
            hits = np.flatnonzero((left<stop)&(right>a))
            row[kind+'_first_ms'] = (left[hits[0]]-a)/MS if len(hits) else None
            row[kind+'_retry_spans'] = len(hits)
            row[kind+'_block_ms'] = overlap(a,stop,left,right)
        low = (pb[1:]<128)&(pa[1:]<128)&~busy
        pre_clear = bool(np.all(low[5:10]))
        start = 10+(b-a+MS-1)//MS
        confirms = np.flatnonzero(np.convolve(low[start:].astype('i4'),np.ones(5,dtype='i4'),'valid')==5) if len(low)-start>=5 else []
        recovered = bool(len(confirms))
        release = (edges[start+confirms[0]+5]-b)/MS if recovered else None
        u,v = np.searchsorted(recv,[a,stop])
        delay = book[u:v]-recv[u:v]
        writer = add[u:v]-book[u:v]
        front_delay = np.maximum(0,np.minimum(g.grant,b)-np.maximum(g.request,a))
        row.update(pre_clear=pre_clear,previous_recovered=previous,recovered_before_next=recovered,
                   recovery_ms=release,window_ms=(stop-a)/MS,received=v-u,
                   slow=int((delay>MS).sum()),market_p999_us=p999(delay),writer_p999_us=p999(writer),
                   writer_wait_during_ms=front_delay.sum()/MS,posts_during=int(((t.publish_store>=a)&(t.publish_store<b)).sum()),
                   network_peak=int((ns-nr)[(grid>=0)&(grid<=WINDOW)].max()),
                   peak_book=int(pb[(grid>=0)&(grid<=WINDOW)].max()),peak_add=int(pa[(grid>=0)&(grid<=WINDOW)].max()),
                   overshoot_ms=(b-a)/MS-dose)
        flags=[]
        if not pre_clear: flags.append('pre_busy')
        if not previous: flags.append('prior_unrecovered')
        if not recovered: flags.append('censored')
        if stop<a+WINDOW*MS: flags.append('truncated')
        if row['overshoot_ms']>0.5: flags.append('oversleep')
        if not r['all_ok']: flags.append('rate')
        row['quality'] = '|'.join(flags) or 'ok'
        events.append(row)
        previous = recovered
        for z in range(min(len(edges)-1,WINDOW+10)):
            part = slice(nr[z],nr[z+1])
            series.append(dict(name=m['name'],arm=arm,event=i+1,target_ms=dose,start_ms=grid[z],
                               sent=ns[z+1]-ns[z],received=nr[z+1]-nr[z],updated=nb[z+1]-nb[z],added=na[z+1]-na[z],
                               pre_book=pb[z+1],pre_add=pa[z+1],full_retry=int(busy[z]),
                               slow=int(np.count_nonzero(book[part]-recv[part]>MS))))
    save(d/'stall_events.csv',events)
    save(d/'stall_ms.csv.gz',series)
    with (d/'tail.csv').open('rb') as src,gzip.open(d/'tail.csv.gz','wb',compresslevel=1) as dest:
        dest.write(src.read())
    (d/'tail.csv').unlink()
    print('stall audit',m['name'],sum(x['quality']=='ok' for x in events),'clean /',len(events), flush=True)
    tail_run.ORIGINAL(d)


def execute(exe, arms, index):
    check(index>=1 and exe.is_file(), '请先编译受控停顿副本')
    os.environ.update(QN_STORAGE='ram',QN_TAIL='1')
    old, original_exe = reduce.compact,next_run.EXE
    reduce.compact = analyze
    next_run.EXE = exe
    try:
        for arm in arms:
            trial('stall',tail_run.ARMS[arm],1250000,index,(5,15,2))
            summarize(tail_run.ROOT)
    finally:
        reduce.compact,next_run.EXE=old,original_exe


def groups(events):
    """同一订单批按三版本配对。只对照起点与施加的停顿，不按恢复结果剔除事件。"""
    by_pair = defaultdict(dict)
    by_group = defaultdict(list)
    for x in events:
        key = (int(x['index']),int(x['event']))
        check(x['arm'] not in by_pair[key], '同一轮同一事件出现多个同版结果')
        by_pair[key][x['arm']] = x
    pairs = []
    for (index,event), data in sorted(by_pair.items()):
        rep = next(iter(data.values()))
        sig = ('order','first_seq','last_seq','target_ms')
        check(len({tuple(x[k] for k in sig) for x in data.values()})==1, '不同版本的干预对象不一致')
        complete = set(data)==set('CDE')
        clean = complete and all(x['start_ok'] and x['timing_ok'] for x in data.values())
        eligible = clean and all(x['rate_ok']=='True' and x['window_send_ok'] for x in data.values())
        p = dict(index=index,event=event,**{k:rep[k] for k in sig},arms=''.join(sorted(data)),
                 paired=complete,paired_pre_timing_ok=clean,paired_with_rate_ok=eligible)
        for arm in 'CDE':
            for field in ('actual_ms','quality','window_send_ok','record_first_ms','record_block_ms',
                          'slow','recovery_ms','recovered_before_next'):
                p[arm+'_'+field] = data.get(arm,{}).get(field)
        pairs.append(p)
        for x in data.values():
            x.update(paired=complete,paired_pre_timing_ok=clean,paired_with_rate_ok=eligible)
            for scope,selected in [('all',True), ('paired_pre_timing',clean), ('paired_with_rate',eligible)]:
                key = (int(x['target_ms']),x['arm'],scope)
                part = by_group[key]
                if selected:
                    part.append(x)
    stats = []
    for (dose,arm,scope), part in sorted(by_group.items()):
        row = dict(target_ms=dose,arm=arm,scope=scope,n=len(part),
                   record_full_events=sum(float(v['record_block_ms'])>0 for v in part),
                   feed_full_events=sum(float(v['feed_block_ms'])>0 for v in part),
                   record_retry_spans=sum(int(v['record_retry_spans']) for v in part),
                   feed_retry_spans=sum(int(v['feed_retry_spans']) for v in part),
                   pre_busy=sum(not v['start_ok'] for v in part),
                   prior_unrecovered=sum(v['previous_recovered']=='False' for v in part),
                   truncated=sum(float(v['window_ms'])<WINDOW for v in part),
                   censored=sum(v['recovered_before_next']=='False' for v in part),
                   run_rate_fail=sum(v['rate_ok']=='False' for v in part),
                   window_send_fail=sum(not v['window_send_ok'] for v in part),
                   slow_sum=sum(int(v['slow']) for v in part))
        for field in ('actual_ms','writer_wait_during_ms','posts_during','record_first_ms','record_block_ms',
                      'feed_block_ms','slow','market_p999_us','writer_p999_us','recovery_ms','received','sent'):
            # 首次满只在发生过该事件的窗口取中位数。未恢复不填零。
            values = [float(v[field]) for v in part if v.get(field,'')!='']
            row[field+'_median'] = median(values) if values else None
        stats.append(row)
    return pairs,stats


def summarize(root):
    out=root/'stall'
    out.mkdir(exist_ok=True)
    events, windows, keys, runs = [],[],{},[]
    for f in sorted((root/'trials').glob('stall-*/stall_events.csv')):
        r = json.loads((f.parent/'row.json').read_text())
        fields = ('name','index','binary_sha','n','verified','send_ok','rate_ok','written_ok','all_ok',
                  'sent_s','received_s','book_s','added_s','written_s','windows_off')
        run = {k:r[k] for k in fields}
        run.update({k:v for k,v in r.items() if k.startswith('off_')})
        run['expected_readback'] = (r['warm']+r['seconds']+r['guard'])*r['rate']+100000
        check(run['verified']==run['expected_readback'],'完整读回数不一致')
        trial_events=rows(f)
        run['arm']=trial_events[0]['arm']
        counts=rows(f.parent/'counts.csv')
        runs.append(run)
        for x in trial_events:
            sig=tuple(x[k] for k in ['order','first_seq','last_seq','target_ms'])
            check(keys.setdefault(x['event'],sig)==sig,'不同版本注入的订单批次不一致')
            start,end = float(x['at_ms']),float(x['at_ms'])+float(x['window_ms'])
            coverage = [v for j,v in enumerate(counts) if j*1000<end and (j+1)*1000>start]
            check(bool(coverage), '实际事件与正式吞吐量窗口不相交')
            x['overlap_off_rate_seconds']=sum(any(abs(int(v[k])-r['rate'])>r['rate']*0.01
                                              for k in ('sent','received','book','added','written')) for v in coverage)
            x['start_ok'] = x['pre_clear']=='True' and x['previous_recovered']=='True'
            x['timing_ok'] = float(x['overshoot_ms'])<=0.5 and float(x['window_ms'])==WINDOW
            x['window_send_ok'] = ('sent' in x and
                abs(int(x['sent'])-r['rate']*WINDOW/1000)<=r['rate']*WINDOW/1000*0.01)
        events.extend(trial_events)
        windows.extend(rows(f.parent/'stall_ms.csv.gz'))
    check(events and len(keys)==25,'未找到完整事件')
    pairs,stats = groups(events)
    save(out/'pairs.csv',pairs)
    save(out/'summary.csv',stats)
    save(out/'runs.csv',runs)
    save(out/'events.csv',events)
    save(out/'ms.csv.gz',windows)
    print('stall events',len(events),out,flush=True)
