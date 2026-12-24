"""复核候选分支的实际 ParquetWriter 与 WriterThread 配置。不启用 study 交接替代或尾部探针。"""
import csv
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time

import numpy as np
from latency_analysis import old, stats
from next_reduce import completion
from next_run import ROOT, TEMP
import run

TARGET = 1_250_000
EXE = Path(os.environ['QW_BUILD'])/'benchmarks/latency/qbook_latency'
OPTIONS = dict(base=[], codec=['writer_column_encoding'],
               async1=['writer_column_encoding','writer_async'],
               candidate=['writer_column_encoding','writer_async','writer_spin'],
               timed=['writer_column_encoding','writer_async','writer_spin','trade_flush_ms'])

def digest(d, arm, idx, rate):
    m = json.loads((d/'trial.json').read_text())
    n = sum(m[k] for k in ('warm','seconds','guard'))*rate
    r = int((d/'verified').read_text())
    assert r == n+100000 and m['status']=='CHECKED' and m['exits']==[0,0]
    assert m['parquet_bytes']==sum(e['bytes'] for e in old.rows(d/'compression.csv'))
    start = int((d/'origin').read_text())
    sec = m['seconds']
    a = start + 10**9*m['warm']
    b = a + 10**9*sec
    edges=a + np.arange(sec+1)*10**9
    cut=slice(m['warm']*rate,(m['warm']+sec)*rate)
    sent = np.memmap(d/'send.bin',dtype='i8',mode='r').reshape(-1,2)
    t2, t10 = [np.memmap(d/(k+'.bin'),dtype='i8',mode='r') for k in ('t2','t10')]
    raw=np.memmap(d/'add.bin',dtype='u8',mode='r')
    added=(raw & ((1<<62)-1)).view('i8')
    groups=old.rows(d/'batches.csv')
    done=completion(raw>>62,groups)
    assert np.all(sent[:,0]<=sent[:,1]) and np.all(sent[:,0]<=t2) and np.all(t2<=t10)
    assert np.all(t10<=done) and np.all(t10<=added)
    service=old.rows(d/'service.csv')[0]
    assert service['feed_join']<=service['book_join']<=service['writer_join']<=service['metrics_join']
    assert (done<=service['close_end']).all()
    checks=old.rows(d/'metrics.csv')[-1]
    assert checks['dropped']==0 and all(checks[k]==r for k in ('feed','decoded','book','added'))
    row=dict(name=d.name,arm=arm,index=idx,n=sec*rate,verified=r,seconds=sec,rate=rate,
             bytes_event=m['parquet_bytes']/r,close_ms=(service['close_end']-service['close_start'])/1e6)
    per_sec={}
    for key, stamps in [('sent',sent[:,1]),('recv',t2),('book',t10),('added',added)]:
        assert len(stamps)==n and np.all(stamps[1:]>=stamps[:-1])
        per_sec[key]=np.diff(np.searchsorted(stamps,edges))
        row[key+'_s']=float(per_sec[key].mean())
    row['written_s']=int(np.count_nonzero((done>=a)&(done<b)))/sec
    stride,rem=divmod(10**9,rate)
    assert rem==0
    late=sent[cut,0]-(start+np.arange(cut.start,cut.stop)*stride)
    assert late.min()>=0
    row['send_ok']=bool(np.max(np.abs(per_sec['sent']-rate))<=rate*.01 and
                        np.median(late[-rate:])-np.median(late[:rate])<=10**6)
    ticks,_=np.histogram(done,bins=edges)
    ticks[-1]-=np.count_nonzero(done==edges[-1])
    assert sum(ticks)==round(row['written_s']*sec)
    with (d/'counts.csv').open('x',newline='') as target:
        writer=csv.writer(target)
        writer.writerow(['second',*per_sec,'written'])
        for i in range(sec):
            writer.writerow([i+1,*[x[i] for x in per_sec.values()],ticks[i]])
    row['windows_off']=int(sum(abs(v-rate)>rate*.01 for v in ticks))
    row['off_sent']=int(sum(abs(v-rate)>rate*.01 for v in per_sec['sent']))
    row['all_ok']=row['send_ok'] and all(abs(row[k+'_s']-rate)<=rate*.01 for k in ('recv','book','added','written'))
    row['over_1ms']=int(np.count_nonzero(t10[cut]-t2[cut]>10**6))
    row['post_cut']=int((t10[cut]>=b).sum())
    for key, delta in [('late',late),('scheduled_book',t10[cut]-sent[cut,0]+late)]:
        for k,v in stats(delta).items():
            if k!='n': row[key+'_'+k+'_us']=v
    for key, x, y in [('market',t2,t10),('writer',t10,added),('batch',t10,done),('send_book',sent[:,0],t10)]:
        for k,v in stats(y[cut]-x[cut]).items():
            if k!='n':row[key+'_'+k+'_us']=v
    with (d/'windows.csv').open('x') as f:
        w=csv.writer(f)
        w.writerow(['ms','market_p99_us','market_p999_us','over_1ms','writer_p99_us','writer_p999_us'])
        for i in range(sec*10):
            j=cut.start+i*rate//10
            z=slice(j,j+rate//10)
            l=t10[z]-t2[z]
            x=stats(l)
            y=stats(added[z]-t10[z])
            w.writerow([i*100,x['p99'],x['p999'],int((l>10**6).sum()),y['p99'],y['p999']])
    with (d/'windows.csv').open() as check:
        assert sum(int(e['over_1ms']) for e in csv.DictReader(check))==row['over_1ms']
    h=old.resources(d,a,b,os.sysconf('SC_CLK_TCK'))
    for key in ('book_cpu','feed_cpu','writer_cpu','service_cpu','service_write_mib_s'):
        row[key]=float(np.mean([x[key] for x in h]))
    row['peak_mib']=max(x['service_mib'] for x in h)
    row['binary_sha']=hashlib.sha256(EXE.read_bytes()).hexdigest()
    (d/'row.json').write_text(json.dumps(row,allow_nan=False,indent=1))
    assert json.loads((d/'row.json').read_text())==row
    with gzip.open(d/'batches.csv.gz','wb',compresslevel=1) as dst:
        dst.write((d/'batches.csv').read_bytes())
    with gzip.open(d/'batches.csv.gz','rb') as z:
        assert z.read()==(d/'batches.csv').read_bytes()
    print(d.name, row['verified'], 'rate',row['all_ok'], 'market P99.9',row['market_p999_us'],
          'writer P99',row['writer_p99_us'], 'CPU',row['service_cpu'],flush=True)

def one(arm,idx,seconds,rate):
    name=f'{arm}-{idx}-{seconds}'
    assert not (10**9%rate) and rate%10==0
    if rate!=TARGET: name+=f'-{rate}'
    print(time.strftime('%T',time.gmtime()),name,'started',flush=True)
    out=ROOT/'branch'/name
    d=TEMP/'branch'/name
    d.parent.mkdir(exist_ok=True)
    assert not d.exists() and not out.exists()
    assert shutil.disk_usage(d.parent).free > 320*2**20+(seconds+7)*rate*22
    fds=[]
    def env(role):
        if role=='publish':
            path=d/'production.yaml'
            txt=path.read_text().replace("receive_mode: standard","receive_mode: low_latency")
            for key in OPTIONS[arm]:
                txt+=key+(': 10\n' if key.endswith('_ms') else ': true\n')
            path.write_text(txt)
            for key in ('send','add','t2','t10'):
                fd=os.memfd_create(key)
                fds.append(fd)
                (d/(key+'.bin')).symlink_to(f'/proc/{os.getpid()}/fd/{fd}')
        return dict(os.environ,QL_BURST='0',QL_STRIDE='0')
    try:
        run.e.BIN=EXE
        run.e.run(d,dict(warm=5,seconds=seconds,guard=2),rate,'C',child_env=env)
        log=(d/'service.log').read_text()
        assert "receive_mode=low_latency" in log
        for k in OPTIONS['candidate']:
            assert k+'='+str(k in OPTIONS[arm]).lower() in log
        assert 'trade_flush_ms='+('10' if arm=='timed' else '0') in log
        digest(d,arm,idx,rate)
        dest=ROOT/'branch'
        dest.mkdir(exist_ok=True)
        out.mkdir()
        for p in d.iterdir():
            if p.suffix in ('.csv','.gz','.yaml','.json','.log') and p.name!='batches.csv':
                shutil.copyfile(p,out/p.name)
        assert (out/'row.json').read_bytes()==(d/'row.json').read_bytes()
        shutil.rmtree(d)
    except BaseException:
        if d.is_dir():
            for p in d.glob('*.bin'):
                if p.is_symlink() and p.is_file() and p.stat().st_size<shutil.disk_usage(d).free-400*2**20:
                    temp=p.with_suffix('.partial')
                    shutil.copyfile(p,temp)
                    temp.replace(p)
        raise
    finally:
        for fd in fds: os.close(fd)

if __name__=='__main__':
    with (ROOT/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        for j in sys.argv[1:]:
            a,i,s,*offered=j.split(':')
            one(a,int(i),int(s),int(offered[0]) if offered else TARGET)
