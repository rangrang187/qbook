"""合并审计结果。区组给原值和各次中位数，不混合复写、主比较、实际分支和附加诊断。"""
import csv
import gzip
import hashlib
import json
import math
import os
import statistics as st
from collections import defaultdict
from pathlib import Path
import numpy as np
from tail_probe_audit import load, TAIL, GROUPS, overlap_clock

ARM = dict(A='仅订单编码，原单批', B='扩展编码，原单批',
           C='扩展编码，新单批', D='扩展编码，双批', E='扩展编码，四批',
           F='扩展编码，四批加 10 ms')
PHASES = dict(perfstat='Perf 线程计数',perfrecord='Perf 后台采样',bookdiag='Book 线程诊断',bookpilot='Book 试跑',repair='速率复核', long='主比较', repeat='主比较', ram='内存文件', disk='普通文件',
              bare='无额外探针', sample='分项试跑', probe1='交接探针', probe2='分项探针',
              probe3='分项 CPU', smoke='功能试跑', deep='深度诊断')
KEYS=('write_mean_us write_p99_us write_p999_us write_max_us drain_pct drain_p99_us '
      'writer_p50_us writer_p99_us writer_p999_us market_mean_us market_p50_us market_p99_us '
      'market_p999_us market_p9999_us market_max_us send_book_p999_us batch_p999_us '
      'over_1ms over_ms_pct record_block_ms feed_block_ms writer_total_cpu service_cpu '
      'bytes_event added_s written_s book_s close_ms').split()

def read(p):
    with (gzip.open if p.suffix=='.gz' else open)(p,'rt',encoding='utf-8-sig',newline='') as f:
        return list(csv.DictReader(f))

def js(p): return json.loads(p.read_text())
def index(p): return {v['name']:v for v in read(p)}

def save(p, rows, keys=None):
    cols = keys or list(dict.fromkeys(k for row in rows for k in row))
    assert cols, p
    with p.open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    assert len(read(p))==len(rows)

def require(b, why):
    if not b: raise ValueError(why)

def kind(x):
    if x<1000: return '0–1'
    if x<5000: return '1–5'
    if x<20000: return '5–20'
    if x<100000: return '20–100'
    return '100+'

def start_stats(d, meta, row):
    # 旧 row.json 还纳入了在预热开始写、正式窗内才写完的那一批。保留旧统计，并用开写时刻重建。
    a=int(read(d/'publisher.csv')[0]['origin'])+meta['warm']*10**9
    b=a+meta['seconds']*10**9
    g=load(d/'groups.csv.gz',GROUPS)
    x=(g.end-g.write)[(g.write>=a)&(g.write<b)]
    samples=np.sort(x)
    y=dict(min=int(x.min()), max=int(x.max()), mean=float(x.mean()))
    for key,k in [('p50',5000),('p90',9000),('p95',9500),('p99',9900),('p999',9990),('p9999',9999)]:
        y[key]=int(samples[(len(x)*k+9999)//10000-1]) if len(x)*(10000-k)>=10000 else None
    for key,z in y.items():
        name=f'write_{key}_us'
        row['overlap_'+name]=row.get(name)
        row[name]=None if z is None else z/1000
    return len(x)

def examine(d, meta, audited, probe, found):
    """为每个慢写保留最接近的同文件、同触发、同行数正常批。分项按实际边界求交。"""
    name=d.name
    w=meta['warm']
    a=int(read(d/'publisher.csv')[0]['origin'])+w*10**9
    b=a+meta['seconds']*10**9
    g,t=load(d/'groups.csv.gz',GROUPS),load(d/'tail.csv.gz',TAIL)
    measured=(g.write>=a)&(g.write<b)
    write=g.end-g.write
    wait=g.grant-g.request
    charge=t['compress']
    rest=write-charge-t.io
    assert len(t)==len(g) and np.all(rest>=0)
    assert measured.sum()==int(probe['batches'])==int(audited['batches'])
    flagged=np.flatnonzero(measured & (write>=10**6))
    assert len(flagged)==int(probe['write_ge_1ms'])==int(audited['write_ge_1ms'])
    # 左右越界只影响精确入选边界，不丢失跨界的异常证据。
    tag=((g.write<b)&(g.end>a)&(write>=10**6)) | ((g.request<b)&(g.grant>a)&(wait>=10**6))
    if meta['seconds']>=60:
        retained=d.parents[1]/'retained'/name
        ids=read(retained/'index.csv')
        kept={int(x['batch0']) for x in ids if x['reason']!='neighbor'}
        assert set(np.flatnonzero(tag))==kept, name
        assert {int(x['batch0']) for x in ids}=={i+j for i in kept for j in (-1,0,1) if 0<=i+j<len(g)}
        for x in ids:
            i=int(x['batch0'])
            assert x['file']==g.file[i] and int(x['rows'])==g.rows[i]
            assert (retained/(x['file']+'.parquet')).is_file()
    extra=dict(retained_hits=int(tag.sum()),io_max_us=float(t.io_max[measured].max())/1000,
               cpu_mean_us=float(t.write_cpu[measured].mean())/1000,io_mean_us=float(t.io[measured].mean())/1000,
               zstd_mean_us=float(charge[measured].mean())/1000,rest_mean_us=float(rest[measured].mean())/1000)
    matches=[]
    for i in flagged:
        v=found[int(i)+1]
        assert v['selected']=='True' and abs(float(v['write_ms'])*1e6-write[i])<0.01
        x=dict(name=name,arm=meta['arm'],phase=meta['phase'],idx=meta['index'],batch0=i,file=g.file[i],
               rows=g.rows[i],trigger=g.trigger[i],at_ms=(g.write[i]-a)/1e6,band_ms=kind(write[i]/1000))
        def parts(j):
            return dict(wall_us=write[j]/1000,cpu_us=t.write_cpu[j]/1000,io_us=t.io[j]/1000,
                        zstd_us=charge[j]/1000,other_us=rest[j]/1000,io_max_us=t.io_max[j]/1000,
                        zstd_max_us=t.z_max[j]/1000,bytes=t.bytes[j])
        x.update(parts(i))
        x['io_ge_half']=int(t.io[i]*2>=write[i])
        x['cpu_lt_half']=int(t.write_cpu[i]*2<write[i])
        if v['control_batch']:
            j=int(v['control_batch'])-1
            assert g.file[i]==g.file[j] and g.trigger[i]==g.trigger[j] and g.rows[i]==g.rows[j]
            assert measured[j] and write[j]<10**6 and abs(float(v['control_write_ms'])*1e6-write[j])<.01
            x.update(control_batch0=j,control_gap_ms=(g.write[j]-g.write[i])/1e6)
            x.update({'control_'+k:v for k,v in parts(j).items()})
        matches.append(x)
    # 取最慢的真实 write 调用及完整起止，不能把每批多次调用合成一次调用。
    j=int(np.flatnonzero(measured)[t.io_max[measured].argmax()])
    extra.update(io_max_batch0=j,io_max_begin_ms=(t.io_start[j]-a)/1e6,io_max_end_ms=(t.io_start[j]+t.io_max[j]-a)/1e6)
    # 以阻止当前交批的那个旧批次为准。同一时刻只记一次，不能把另一个正在写的批次误算进去。
    full,intersect=overlap_clock(d,a,b,js(d/'row.json'))
    k=max(1,int(meta['QN_K']))
    x=g.request[k:]
    y=g.grant[k:]
    waited=intersect(np.maximum(x,g.write[:-k]),np.minimum(y,g.end[:-k]))
    hit=intersect(np.maximum(x,t.io_start[:-k]),np.minimum(y,(t.io_start+t.io_max)[:-k]))
    assert np.all(hit<=waited) and int(waited.sum())==round(float(probe['block_dep_write_us'])*1000)
    # 每批只记最长的一个系统调用。其他 write 即使也阻塞，仍包括在剩余时间里。
    acquired=round(float(probe['block_acquire_us'])*1000)
    notified=round(float(probe['block_notify_wait_us'])*1000)
    parts=dict(longest_write_ms=int(hit.sum()),remaining_write_ms=int((waited-hit).sum()),
               notified_ms=notified,other_wait_ms=acquired-int(waited.sum())-notified,
               outside_wait_ms=full-acquired)
    assert min(parts.values())>=0 and sum(parts.values())==full
    extra.update({key:value/1e6 for key,value in parts.items()})
    return extra,matches

def aggregate(r):
    out=r/'tables'
    out.mkdir(exist_ok=True)
    current=index(r/'current/runs.csv')
    pa=index(r/'probe_audit/runs.csv')
    ev=index(r/'event_audit/runs.csv')
    matches=defaultdict(dict)
    for m in read(r/'current/batches.csv'):
        if float(m['write_ms'])>=1: matches[m['name']][int(m['batch'])]=m
    all_rows=[]; pairs=[]; byarm=defaultdict(list)
    reference=js(r/'checks/environment.json')['executables']
    file_rows=[]
    for p in sorted((r/'trials').glob('*/trial.json')):
        d=p.parent
        meta=js(p); row=js(d/'row.json')
        name=meta['name']
        if name=='bare-1250000-1-E_4_OCT_10' and 'arm' not in meta:
            # 最初的 4 秒空白组用已有 next_run 直接运行，无新增探针。
            assert meta['binary_sha']==reference['next/study/study'] and meta['label']=='E_4_OCT_10'
            meta.update(arm='F',tail_level=0)
        require(name==d.name and name==row['name'] and meta['status']=='CHECKED' and meta['exits']==[0,0],name)
        assert row['binary_sha']==meta['binary_sha'] and meta['binary_sha'] in reference.values()
        assert row['verified']==100000+1250000*(meta['seconds']+meta['warm']+meta['guard'])
        assert int(current[name]['verified'])==row['verified'] and meta['arm'] in ARM
        require(row['n']==1250000*meta['seconds'] and meta['receive']=='low_latency',name)
        counted=start_stats(d,meta,row)
        require(counted==int(current[name]['batches']), name+'正式开写批次相差')
        assert abs(row['write_max_us']/1000-float(current[name]['max_write_ms'])) < 1e-6
        phase=meta['phase']
        rec=dict(arm=meta['arm'],description=ARM[meta['arm']],scope=PHASES[phase],
                 level=meta['tail_level'],**row)
        rec['strict_each_second']=bool(row['all_ok'] and not any(row[k] for k in
                                     ('windows_off','off_sent','off_received','off_book','off_added')))
        pre=current[name]
        for k in ('batches','write_ge_1ms','write_ge_5ms','write_ge_20ms','write_ge_100ms'):
            rec[k]=int(pre[k])
        if meta['tail_level']>=2:
            extra, cases = examine(d,meta,pre,pa[name],matches[name])
            rec.update(extra)
            pairs.extend(cases)
            for k in ('block_dep_write_us','block_notify_wait_us','block_ready_gap_us','block_acquire_us',
                      'notify_wait_ge_1ms','acquire_ge_1ms','ready_gap_ge_1ms'):
                rec[k]=float(pa[name][k])
            for k in ('no_overlap','record','feed','apply','snapshot','record_ge_half','own_slow_apply'):
                rec['slow_'+k]=int(ev[name][k])
        if phase in ('disk','ram'):
            rec['copy_ms']=meta['copy_ns']/1e6
            assert len(meta['storage_bytes'])==5 and meta['QN_STORAGE']==phase
        if phase in ('long','repeat'):
            assert meta['tail_level']==2 and (row['warm'],row['seconds'],row['guard'])==(5,60,2)
            byarm[meta['arm']].append(rec)
        all_rows.append(rec)
        file_rows.extend(read(d/'files.csv'))
    all_rows.sort(key=lambda x:x['epoch'])
    save(out/'trials.csv',all_rows)
    save(out/'files.csv',file_rows)
    save(out/'matched.csv',pairs)
    # 按轮取中位数，保留最小/最大，避免极端少数轮被合并结果掩盖。
    ag=[]
    for letter, cohort in sorted(byarm.items()):
        assert len(set(x['index'] for x in cohort))==len(cohort)
        a=dict(arm=letter,description=ARM[letter],rounds=len(cohort),
               rate_pass=sum(x['all_ok'] for x in cohort))
        for k in KEYS + ['batches','write_ge_1ms','write_ge_5ms','write_ge_20ms','write_ge_100ms',
                         'cpu_mean_us','zstd_mean_us','io_mean_us','io_max_us','rest_mean_us','notify_wait_ge_1ms']:
            values=[x[k] for x in cohort]
            a[k]=st.median(values)
            a[k+'_min']=min(values)
            a[k+'_max']=max(values)
        for k in ('batches','write_ge_1ms','write_ge_20ms','write_ge_100ms','record_block_ms','over_1ms','n',
                  'slow_no_overlap','slow_record','slow_record_ge_half','slow_own_slow_apply'):
            a[k+'_total']=sum(x[k] for x in cohort)
        ag.append(a)
    save(out/'arms.csv',ag)
    combined=[]
    for base,target in zip('ABCDE','BCDEF'):
        for a in byarm[base]:
            b=next((x for x in byarm[target] if x['index']==a['index']),None)
            if not b: continue
            item=dict(change=base+'→'+target,idx=a['index'],a=a['name'],b=b['name'],
                      both_ok=bool(a['all_ok'] and b['all_ok']))
            if item['both_ok']:
                for k in KEYS:
                    item[k+'_after_minus_before']=b[k]-a[k]
                    if a[k]: item[k+'_pct']=100*(b[k]/a[k]-1)
            combined.append(item)
    save(out/'comparisons.csv',combined,None if combined else ['change','idx','a','b','both_ok'])
    # 按所有原定轮次和速率达标两种口径并列。补测不覆盖失败轮，另列已有轮次的敏感性。
    qualified=[]
    for scope in ('原定速率合格','含独立补测','逐秒全达标'):
        for arm,runs in sorted(byarm.items()):
            active=list(runs)
            if scope!='原定速率合格':
                active += [x for x in all_rows if x['phase']=='repair' and x['arm']==arm]
            key='strict_each_second' if scope=='逐秒全达标' else 'all_ok'
            ok=[x for x in active if x[key]]
            z=dict(scope=scope,arm=arm,eligible=len(ok),attempts=len(active),
                   names=' | '.join(x['name'] for x in ok))
            for j in KEYS+['cpu_mean_us','zstd_mean_us','io_mean_us','rest_mean_us','io_max_us']:
                z[j]=st.median(x[j] for x in ok) if ok else None
            qualified.append(z)
    save(out/'qualified.csv',qualified)
    groups=defaultdict(list)
    for m in pairs:
        if m['phase'] in ('long','repeat'):
            groups[m['band_ms']].append(m)
    bands=[]
    for tag, cases in sorted(groups.items(),key=lambda x:int(x[0].split('–')[0].strip('+'))):
        matched=[x for x in cases if 'control_batch0' in x]
        z=dict(band_ms=tag,slow=len(cases),matched=len(matched),io_ge_half=sum(x['io_ge_half'] for x in cases),
               cpu_lt_half=sum(x['cpu_lt_half'] for x in cases))
        for k in ('wall_us','cpu_us','io_us','zstd_us','other_us'):
            z[k]=st.mean(x[k] for x in cases)
            if matched:
                z['paired_'+k]=st.mean(x[k] for x in matched)
                z['control_'+k]=st.mean(x['control_'+k] for x in matched)
        bands.append(z)
    save(out/'bands.csv',bands)
    io=[]
    for x in all_rows:
        if x['phase'] not in ('ram','disk'):continue
        d=r/'sched'/x['name']
        a=js(d/'alignment.json')
        meta=js(d/'sample.json')
        waits=read(d/'kernel_wait.csv.gz') if (d/'kernel_wait.csv.gz').exists() else []
        episodes=[v for v in read(d/'events.csv.gz') if v['kind']=='write']
        maxima=max(episodes,key=lambda v:int(v['wall_ns']),default=None)
        events=[v for v in pairs if v['name']==x['name']]
        z=dict(name=x['name'],medium=x['phase'],i=x['index'],rate_pass=x['all_ok'],
               scheduled_s=x['rate'],actual_s=x['sent_s'],cpu=x['service_cpu'],write_us=x['write_mean_us'],
               worst_ms=x['write_max_us']/1e3,worst_call_ms=x['io_max_us']/1e3,
               wait_queue_ms=x['record_block_ms'],blocked=x['record_blocks'],market_p999_us=x['market_p999_us'],
               slow=x['over_1ms'],copy_ms=x['copy_ms'],samples=meta['sweeps'],sampler_cpu=a['sampler_cpu_pct'],
               missed=a['missed'],over20=sum(v['wall_us']>=20000 for v in events),
               state_d_all=sum(int(v['state_D']) for v in episodes),wchan_sampled=meta.get('wchan_d',False))
        if maxima:
            e=maxima
            slow=next(v for v in events if int(e['batch0'])==v['batch0'])
            z.update(batch0=e['batch0'],file=slow['file'],write_cpu_ms=slow['cpu_us']/1000,
                     io_ms=slow['io_us']/1000,io_one_ms=slow['io_max_us']/1000,
                     state_D=int(e['state_D']),event_samples=int(e['samples']),
                     rq_ms=int(e['runq_touching_ns'])/1e6)
            times=[int(e[j])+int(meta['origin'])+5*10**9 for j in ('begin_ns','end_ns')]
            from collections import Counter
            causes=Counter(v['symbol'] for v in waits if v['role']=='bg' and
                            times[0]<=int(v['wchan_begin'])<times[1])
            z['wchan_counts']=', '.join(f'{s} × {c}' for s,c in causes.most_common()) if causes else 'N/A'
        io.append(z)
    if io:save(out/'storage.csv',io)
    print(len(all_rows),'service rounds',len(pairs),'matched or unmatched slow writes')

def decision_tables(out,branches):
    checks=[('writer_p50_us','更新到 Add 中位数（μs）'),('writer_p99_us','更新到 Add P99（μs）'),
            ('writer_p999_us','更新到 Add P99.9（μs）'),('market_mean_us','接收到更新均值（μs）'),
            ('market_p50_us','接收到更新中位数（μs）'),('market_p99_us','接收到更新 P99（μs）'),
            ('market_p999_us','接收到更新 P99.9（μs）'),('batch_p999_us','更新到批写完成 P99.9（μs）'),
            ('send_book_p999_us','发送到更新 P99.9（μs）'),('scheduled_book_p999_us','计划到更新 P99.9（μs）'),
            ('bytes_event','完整文件字节/条'),('service_cpu','进程 CPU（%）'),('close_ms','关闭（ms）'),
            ('over_1ms','超过 1ms（条）'),('book_s','更新（条/秒）'),('written_s','批写（条/秒）')]
    runs={(x['arm'],x['index']):x for x in branches if x['rate']==800000 and x['seconds']==15 and x['all_ok']}
    pairs=sorted({i for v,i in runs if ('base',i) in runs and ('candidate',i) in runs})
    if pairs:
        contrasts=[]
        for key,desc in checks:
            a=[runs['base',i][key] for i in pairs]
            b=[runs['candidate',i][key] for i in pairs]
            x=st.median(a)
            y=st.median(b)
            contrasts.append(dict(metric=desc,base=x,candidate=y,diff=y-x,pct_change=(y/x-1)*100 if x else None,
                                  rounds=len(pairs),base_min=min(a),base_max=max(a),candidate_min=min(b),
                                  candidate_max=max(b),key=key,indices=' '.join(str(i) for i in pairs)))
        save(out/'branch_effect.csv',contrasts)
    checks=read(out/'trials.csv')
    items=[]
    for group in ('原定全部','原定达标','含补测达标'):
        a=[v for v in checks if (v['phase'] in ('long','repeat') or
                     (v['phase']=='repair' and group=='含补测达标')) and
                      (group=='原定全部' or v['all_ok']=='True')]
        for key in ('合计',*ARM):
            rows=[v for v in a if key=='合计' or v['arm']==key]
            if not rows:continue
            d=dict(scope=group,arm=key,rounds=len(rows),pass_count=sum(x['all_ok']=='True' for x in rows))
            for col in ['record_block_ms','longest_write_ms','remaining_write_ms','notified_ms','other_wait_ms','outside_wait_ms']:
                d[col]=sum(float(z[col]) for z in rows)
            t=d['record_block_ms']
            d['longest_write_pct']=100*d['longest_write_ms']/t if t else None
            d['notified_pct']=100*d['notified_ms']/t if t else None
            items.append(d)
    save(out/'backpressure.csv',items)


def branch_prefix(out,branches,seconds,timelines):
    """事后交叉检查。四轮首个发送秒窗越界之前，慢行情是否已出现？"""
    selected=[q for q in branches if q['rate']==1250000 and q['seconds']==60
              and q['index']<=2 and q['arm'] in ('base','candidate')]
    if len(selected)!=4:return
    jobs={q['name'] for q in selected}
    prefix=min((int(t['second'])-1 for t in seconds if t['name'] in jobs
                and abs(int(t['sent'])-t['rate'])>t['rate']*.01), default=60)
    data=[]
    for trial in selected:
        name=trial['name']
        seq=[t for t in seconds if t['name']==name]
        assert len(seq)==60
        for period,n in [('原定全窗',60),('事后共同起始段',prefix)]:
            if not n:continue
            slow=sum(int(w['over_1ms']) for w in timelines if w['name']==name and int(w['ms'])<n*1000)
            sent_off=sum(abs(int(t['sent'])-t['rate'])>t['rate']*.01 for t in seq[:n])
            written_off=sum(abs(int(t['written'])-t['rate'])>t['rate']*.01 for t in seq[:n])
            if period=='原定全窗':
                assert slow==trial['over_1ms'] and sent_off==trial['off_sent'] and written_off==trial['windows_off']
            else:assert not sent_off
            records=trial['rate']*n
            data.append(dict(name=name,scope=period,seconds=n,n=records,over_1ms=slow,
                             over_ms_pct=100*slow/records,off_sent=sent_off,windows_off=written_off))
    save(out/'branch_prefix.csv',data)


def summarize_other(r):
    out=r/'tables'
    out.mkdir(exist_ok=True)
    summaries=[]; branches=[]; timelines=[]; seconds=[]
    for p in sorted((r/'branch').glob('*/row.json')):
        d=p.parent
        q=js(p); m=js(d/'trial.json')
        assert m['status']=='CHECKED' and m['exits']==[0,0] and q['verified']==100000+(q['seconds']+7)*q['rate']
        assert q['binary_sha']==js(r/'checks/environment.json')['executables']['benchmarks/latency/qbook_latency']
        windows=read(d/'windows.csv')
        assert len(windows)==q['seconds']*10 and [int(x['ms']) for x in windows]==list(range(0,q['seconds']*1000,100))
        assert q['over_1ms']==sum(int(w['over_1ms']) for w in windows)
        assert all(0<=int(w['over_1ms'])<=q['rate']//10 for w in windows)
        # 100 毫秒分组按计划发送的序号，逐秒计数按真实完成时刻，不能把两者当成同一批。
        q['window_1pct']=sum(int(w['over_1ms'])*100>=q['rate']//10 for w in windows)
        q['window_50pct']=sum(int(w['over_1ms'])*2>=q['rate']//10 for w in windows)
        q['window_count']=len(windows)
        q['over_ms_pct']=100*q['over_1ms']/q['n']
        if (d/'counts.csv').exists():
            values=read(d/'counts.csv')
            assert [int(w['second']) for w in values]==list(range(1,q['seconds']+1))
            seconds.extend(dict(name=d.name,rate=q['rate'],**w) for w in values)
        branches.append(q)
        timelines.extend(dict(name=d.name,over_ms_pct=1000*int(x['over_1ms'])/q['rate'],**x) for x in windows)
    if branches:
        save(out/'branch.csv',branches)
        decision_tables(out,branches)
        save(out/'branch_windows.csv',timelines)
        if seconds:save(out/'branch_seconds.csv',seconds)
        branch_prefix(out,branches,seconds,timelines)
    for p in sorted((r/'replay').glob('*/replay_summary.csv')):
        q=read(p)
        pairs=read(p.parent/'pairs.csv')
        raw=read(p.parent/'replay_raw.csv')
        assert len(raw)==400*len(pairs) and len(q)==2*len(pairs)
        assert len({(x['pair'],x['medium'],x['role'],x['repeat']) for x in raw})==len(raw)
        assert all(int(x['rounds'])==100 and x['name']==p.parent.name for x in q)
        blocks=defaultdict(list)
        for x in raw:
            blocks[x['pair'],x['medium'],x['role']].append(x)
        for x in q:
            for role in ('normal','case'):
                data=blocks[x['pair'],x['medium'],role]
                assert len(data)==100
                for tag in ('cpu_ns','wall_ns','bytes'):
                    assert st.median(int(z[tag]) for z in data)==float(x[role+'_'+tag])
                x[role+'_max_ns']=max(int(z['wall_ns']) for z in data)
                x[role+'_ge_1ms']=sum(int(z['wall_ns'])>=10**6 for z in data)
            x['initial_slow']=int(x['case_original_ns'])>=10**6
            x['phase']=p.parent.name.split('-')[0]
            summaries.append(x)
    if summaries:
        save(out/'replay.csv',summaries)
        summary=[]
        for scope,phases in [('全部',set(x['phase'] for x in summaries)),('主比较',{'long','repeat'})]:
            for medium in ('memory','file'):
                rows=[x for x in summaries if x['initial_slow'] and x['medium']==medium and x['phase'] in phases]
                if not rows: continue
                z=dict(scope=scope,medium=medium,n=len(rows),
                       ge_1ms_median=sum(float(x['case_wall_ns'])>=10**6 for x in rows),
                       ge_20ms_any=sum(x['case_max_ns']>=20*10**6 for x in rows),
                       case_ge_1ms=sum(x['case_ge_1ms'] for x in rows),
                       normal_ge_1ms=sum(x['normal_ge_1ms'] for x in rows))
                for k in ('case_wall_ns','normal_wall_ns','paired_wall_ratio','case_original_ns','normal_original_ns'):
                    z[k]=st.median(float(x[k]) for x in rows)
                summary.append(z)
        save(out/'replay_scope.csv',summary)
    sched=[]; events=[]; extrema=[]
    for d in sorted((r/'sched').glob('*/alignment.json')):
        a=js(d); src=d.parent
        study=js(r/'trials'/src.name/'trial.json')
        base=int(a['window_ms'])
        w=read(src/'windows10.csv.gz')
        assert len(w)==study['seconds']*1000//base
        groups=defaultdict(list)
        for x in w:
            # 对照只要窗内没有 Record 满重试，当场是否有慢行情分组；不推断是否仍在消化前面积压。
            flag=(int(x['blocked_ns'])>0,int(x['over_1ms_by_recv'])>0)
            groups[flag].append(x)
        for (full,slow),win in sorted(groups.items()):
            z=dict(name=src.name,storage=study['phase'],record_full=full,has_slow=slow,windows=len(win),
                   slow=sum(int(x['over_1ms_by_recv']) for x in win),observer_cpu=a['sampler_cpu_pct'],missed=a['missed'])
            for role in ('book','feed','writer','bg'):
                counts=[int(x[role+'_runq_booked_ns']) for x in win if int(x[role+'_samples'])>0]
                z[role+'_valid']=len(counts)
                z[role+'_runq_ge_1ms']=sum(v>=10**6 for v in counts)
                z[role+'_runq_pct']=100*z[role+'_runq_ge_1ms']/len(counts) if counts else None
                z[role+'_max_ms']=max(counts,default=0)/1e6 if counts else None
            sched.append(z)
        for x in read(src/'events.csv.gz'):
            events.append(dict(name=src.name,**x))
        for x in sorted(w,key=lambda z:-int(z['over_1ms_by_recv']))[:12]:
            extrema.append(dict(name=src.name,**x))
    if sched:
        save(out/'scheduling.csv',sched)
        save(out/'thread_events.csv',events)
        save(out/'slow_windows.csv',extrema)

if __name__=='__main__':
    import sys
    root=Path(sys.argv[1])
    aggregate(root)
    summarize_other(root)
