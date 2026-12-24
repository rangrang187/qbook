"""C/D/E 交错对照，复用 Writer 全量读回与速率检查。一次只运行一个服务。"""
from contextlib import nullcontext
import os, sys, json, time
from pathlib import Path
import next_run, reduce, cde_pace
from tail_run import ARMS

ROOT = next_run.ROOT
RATE = 1_250_000
ORDERS = ['CDE','DEC','ECD','EDC','CED','DCE']
BASE = next_run.EXE
compact = reduce.compact
launch = next_run.run.e.run

def collect(d):
    cde_pace.analyze(d)
    if (d/'index.bin').exists():
        import cde_stages
        cde_stages.analyze(d)
    compact(d)

def trial(phase, arm, index, secs, mode='free', profile='none', stride=0, burst=0):
    label = ARMS[arm]
    name = f'{phase}-{RATE}-{index}-{label}'
    if (ROOT/'trials'/name/'row.json').is_file():
        return
    warm, guard = (5,2) if secs >= 10 else (1,1)
    next_run.EXE = BASE
    reduce.compact = collect
    def override(*args, **kwargs):
        env = kwargs['child_env']
        kwargs['child_env'] = lambda role: dict(env(role),QL_STRIDE=str(stride))
        return launch(*args, **kwargs)
    next_run.run.e.run = override
    ctx = nullcontext()
    if profile != 'none' or mode != 'free':
        import cde_cpu
        ctx = cde_cpu.run(name,mode,profile,warm=warm,seconds=secs)
    with ctx:
        x = next_run.trial(phase,label,RATE,index,(warm,secs,guard),burst=burst)
    d = ROOT/'trials'/name
    (d/'cde.json').write_text(json.dumps(dict(arm=arm,mode=mode,profile=profile,stride=stride)))
    print(time.strftime('%T',time.gmtime()),name,'done',x['all_ok'],flush=True)

if __name__=='__main__':
    for arg in sys.argv[1:]:
        if arg=='pilot': trial('cdetest','C',1,2)
        elif arg=='main':
            for i,order in enumerate(ORDERS,1):
                for arm in order: trial('main',arm,i,60)
        elif arg=='stages':
            for a in 'DEC': trial('stages',a,1,15,stride=32)
        elif arg=='switch':
            for a in 'ECD': trial('switch',a,1,15,profile='switch',stride=32)
        elif arg=='stat':
            for a in 'CDE': trial('stat',a,1,15,profile='stat')
        elif arg=='pin':
            for i,order in enumerate(('CDE','EDC'),1):
                for j,a in enumerate(order):
                    for m in (('pin','avoid') if (i+j)%2 else ('avoid','pin')):
                        trial(m,a,i,15,m)
        elif arg=='burst':
            for a in 'DCE': trial('burst',a,1,15,burst=100)
        else: raise ValueError(arg)
