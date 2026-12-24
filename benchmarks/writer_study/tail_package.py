"""交付前重新从计数、五类 Parquet 读回摘要、采样文件和 Excel 核验。"""
import csv
import hashlib
import os
import json
from pathlib import Path
import statistics as st
import sys
from zipfile import ZipFile, ZIP_DEFLATED
from collections import Counter
from PIL import Image
from tail_tables import read, save, js, require

def digest(p):
    with p.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()

def validate(r):
    require(__debug__, '不支持 Python -O')
    require(js(r/'checks/sender/summary.json')['send_ok'],'校准未通过')
    trial=read(r/'tables/trials.csv')
    baseline=read(r/'tables/branch.csv')
    rows=[]
    for cat,items in [('trials',trial),('branch',baseline)]:
        paths={p.parent.name for p in (r/cat).glob('*/trial.json')}
        require(paths=={x['name'] for x in items} and len(paths)==len(items), cat)
        for item in items:
            name=item['name']
            d=r/cat/name
            m=js(d/'trial.json')
            row=js(d/'row.json')
            target=m['rate']
            expected=100000+target*(m['warm']+m['seconds']+m['guard'])
            require(m['status']=='CHECKED' and m['exits']==[0,0] and row['verified']==expected,name)
            metrics=read(d/'metrics.csv')[-1]
            assert int(metrics['dropped'])==0 and all(int(metrics[k])==expected for k in ('feed','decoded','book','added')),name
            files=read(d/'compression.csv')
            assert len(files)==5 and {x['file'] for x in files}=={x+'.parquet' for x in ('orders','trades','cancels','levels','books')}
            assert sum(int(x['bytes']) for x in files)==m['parquet_bytes']
            assert sum(int(x['rows']) for x in files if x['file']!='books.parquet')==expected
            assert sum(int(x['rows']) for x in files if x['file']=='levels.parquet')==0
            assert int(item['n'])==m['seconds']*target
            counts=d/'counts.csv'
            if counts.is_file():
                hz=read(counts)
                assert len(hz)==m['seconds']
                fields=['sent','received' if 'received' in hz[0] else 'recv','book','added','written']
                for field in fields:
                    vals=[int(x[field]) for x in hz]
                    assert min(vals)>=0 and abs(st.mean(vals)-row[field+'_s'])<1e-6,(name,field)
                    offset='off_'+field if field!='written' else 'windows_off'
                    if offset in row:
                        assert sum(abs(n-target)>target*.01 for n in vals)==row[offset]
                ok=row['send_ok'] and all(abs(row[f+'_s']-target)<=.01*target for f in fields[1:])
                assert ok==row['all_ok'],name
            else:
                assert cat=='branch' and m['seconds']==15 and target==1250000
            rows.append(dict(name=name,group=cat,timed=int(item['n']),verified=expected,files=5,
                             replayed_metrics='OK',per_second='OK' if counts.exists() else 'N/A',
                             rate_pass=item['all_ok'],over_1ms=int(item['over_1ms'])))
    group=[x for x in trial if x['phase'] in ('long','repeat')]
    jobs=Counter((x['arm'],int(x['index'])) for x in group)
    assert jobs==Counter((x,i) for x in 'ABCDEF' for i in range(1,4)),jobs
    for i,plan in enumerate(('AFBECD','DCEBFA','BEADFC'),1):
        assert ''.join(x['arm'] for x in group if int(x['index'])==i)==plan
    assert sum(int(x['slow']) for x in read(r/'tables/bands.csv'))==sum(int(x['write_ge_1ms']) for x in group)
    assert len(read(r/'tables/matched.csv'))==sum(int(x['write_ge_1ms']) for x in trial if int(x['level'])>=2)
    assert len(read(r/'wait/summary.csv')) == 6
    recover=read(r/'recovery/runs.csv')
    assert {x['name'] for x in recover}=={x['name'] for x in trial if int(x['seconds'])>=60}
    assert all(int(x['masks_checked'])==1 for x in recover)
    for medium in ('ram','disk'):
        assert len([x for x in trial if x['phase']==medium])==3
    assert all(any(x['arm']==key and int(x['rate'])==rate and int(x['seconds'])==duration and int(x['index'])==i
                   for x in baseline) for key in ('base','candidate')
               for rate,duration,num in [(800000,15,3),(1250000,60,2)] for i in range(1,num+1))
    if (r/'switch').is_dir():
        roles=read(r/'tables/switch_roles.csv')
        assert len(roles)==8 and Counter(x['role'] for x in roles)==Counter({'book':2,'writer':2,'feed':2,'bg':2})
        for row in roles:
            cfg=js(r/'switch'/row['name']/'targets.json')
            assert int(row['tid'])==cfg['tids'][row['role']]
            assert 0<=float(row['switched_pct'])<=100
        for filename,wall in [('switch_events','clean_us'),('switch_calls','wall_us')]:
            src=r/'tables'/(filename+'.csv')
            if src.exists():
                for z in read(src):
                    assert 0<=float(z['preempt_us'])<=float(z['off_us'])<=float(z[wall])
    wall_windows=read(r/'tables/branch_windows.csv')
    for row in baseline:
        groups=[x for x in wall_windows if x['name']==row['name']]
        assert len(groups)==int(row['window_count'])==int(row['seconds'])*10
        assert sum(int(g['over_1ms']) for g in groups)==int(row['over_1ms'])
        for bound in (1,50):
            assert sum(float(g['over_ms_pct'])>=bound for g in groups)==int(row[f'window_{bound}pct'])
    perfjobs=[t for t in trial if t['phase'] in ('perfstat','perfrecord')]
    if perfjobs:
        counters=read(r/'tables/perf.csv')
        hotspots=read(r/'tables/perf_hotspots.csv')
        assert {x['name'] for x in counters}=={x['name'] for x in perfjobs}
        assert len(perfjobs)==6 and len(counters)==14
        assert Counter((q['mode'],q['arm'],q['role'],int(q['idx'])) for q in counters)==Counter(
            [(m,a,t,i) for a in ('A','B') for m,tids,indices in [
                ('stat',['book','writer','bg'],[1,2]),('record',['bg'],[1])]
                for i in indices for t in tids])
        for item in counters:
            key=item['name']
            path=r/'perf'/key
            assert int(item['tid'])==js(path/'targets.json')['tids'][item['role']]
            assert 0<=float(item['enable_min_us'])<=float(item['enable_max_us'])
            assert 0<=float(item['disable_min_us'])<=float(item['disable_max_us'])
            if item['mode']=='stat':
                assert int(item['cycles'])>0 and int(item['completed'])>0
                assert abs(int(item['cycles'])/int(item['completed'])-float(item['cycles_each']))<.000001
            else:
                folder=path/item['role']
                assert (folder/'stacks.folded').is_file()
                assert int(item['samples'])>0
                for category in ('leaf_modules','leaf_symbols'):
                    assert sum(int(h['samples']) for h in hotspots if h['name']==key and h['category']==category)==int(item['samples'])
        print('Perf',len(counters),'records,',sum(v['within_5ms']!='True' for v in counters),'outside timing tolerance')
    replays=read(r/'tables/replay.csv')
    attempts=0
    for d in sorted((r/'replay').glob('*/pairs.csv')):
        inv=read(d.parent/'inventory.csv')
        for rec in inv:
            if int(rec['retained']):
                assert digest(d.parent/(rec['file']+'.parquet'))==rec['sha256']
        attempts+=len(read(d))*400
    assert attempts==len(replays)*200 and attempts>0
    save(r/'checks/readback.csv',rows)
    result=[]
    for name,chosen in [('本次全部',rows),('主比较',[x for x in rows if x['name'].startswith(('long-','repeat-'))]),
                        ('现有分支',[x for x in rows if x['group']=='branch'])]:
        result.append(dict(scope=name,trials=len(chosen),rate_pass=sum(x['rate_pass']=='True' for x in chosen),
                      verified=sum(x['verified'] for x in chosen),measured=sum(x['timed'] for x in chosen),
                      over_1ms=sum(x['over_1ms'] for x in chosen)))
    save(r/'checks/coverage.csv',result)
    print(result,attempts,'timed replay calls')
    expected={1,2,3,4,5,6,8,9,10,11,12,15}
    if (r/'tables/branch_effect.csv').is_file():expected.add(7)
    if (r/'tables/switch_events.csv').exists() and any(float(z['clean_us'])>=1000 for z in read(r/'tables/switch_events.csv')):
        expected.add(14)
    if perfjobs and all(z['within_5ms']=='True' and z['all_ok']=='True' for z in counters):expected.add(13)
    paths=sorted((r/'figures').glob('*.png'))
    assert expected.issubset({int(path.name[:2]) for path in paths}), '缺少应生成的图'
    for path in paths:
        with Image.open(path) as image:
            assert image.width>=1800 and image.height>=1050
            image.verify()
    assert (r/'checks/workbook.csv').is_file()
    with ZipFile(r/'Qbook-Writer.xlsx') as book:
        assert book.testzip() is None
        assert len([p for p in book.namelist() if p.startswith('xl/media/') and p.endswith('.png')])==len(paths)

def pack(r):
    validate(r)
    # 记录离线重绘工具指纹。运行时二进制与 Git 版本另见环境文件。
    study=Path(__file__).resolve().parent
    (r/'checks/analysis.sha256').write_text(''.join(
        f'{digest(p)}  benchmarks/writer_study/{p.name}\n'
        for p in sorted(study.glob('tail_*')) if p.is_file()))
    (r/'checks/tool_status.json').write_text(json.dumps({
        'rechecked_from_archived_results':True,
        'TID_switch_events':(r/'tables/switch_roles.csv').is_file(),
        'sched_switch_tracepoint':js(r/'checks/environment.json')['tracepoints_available'],
        'TID_perf_stat':(r/'tables/perf.csv').is_file(),
        'TID_perf_record':(r/'tables/perf_hotspots.csv').is_file(),
        'command_note':'实验中的 Perf 由 sudo -n perf 调用。没有完整唤醒跟踪。未采集的硬件计数不可按零解释。'
    },ensure_ascii=False,indent=2))
    # 包含重读统计结果用的表格，完整原始时序、复写样本和异常批次另存于原目录。
    support={'tables','current','history','probe_audit','event_audit','cases','deep','bookdiag','recovery','wait'}
    files=[p for d in support for p in (r/d).glob('*.csv')]
    files+=list((r/'figures').glob('*.png'))+[r/'Qbook-Writer.xlsx']
    files+=[p for p in (r/'checks').glob('*') if p.suffix in ('.csv','.sha256','.json') and p.name!='artifact.sha256']
    files.extend((r/'checks/incomplete').glob('*.csv'))
    files.extend((r/'switch').glob('*/targets.json'))
    files.append(r/'checks/sender/summary.json')
    if (r/'checks/perf-check.log').exists(): files.append(r/'checks/perf-check.log')
    for pattern in ('*/targets.json','*/*/stacks.folded','*/*/perf-command.json','*/*/perf-window.json','*/*/perf.csv','*/*/hotspots.json'):
        files+=list((r/'perf').glob(pattern))
    files=sorted(files)
    out=r/'Qbook-Writer.zip'
    package=r/'.Qbook-Writer.partial'
    with ZipFile(package,'w',compression=ZIP_DEFLATED,compresslevel=5) as z:
        for p in files:
            z.write(p,p.relative_to(r))
        z.writestr('SHA256SUMS',''.join(digest(p)+'  '+str(p.relative_to(r))+'\n' for p in files))
    with ZipFile(package) as z:
        assert z.testzip() is None and len(z.namelist())==len(files)+1
        for p in files:
            assert hashlib.sha256(z.read(str(p.relative_to(r)))).hexdigest()==digest(p)
    package.replace(out)
    manifests=r/'checks/artifact.sha256'
    with manifests.open('w') as stream:
        for file in sorted(r.rglob('*')):
            if not file.is_file() or file==manifests or file.name=='.lock': continue
            stream.write(digest(file)+'  '+str(file.relative_to(r))+'\n')
    print('saved',out,out.stat().st_size,'bytes',len(files),'files')

if __name__=='__main__':
    pack(Path(sys.argv[1]).resolve())
