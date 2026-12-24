"""按区组交错执行长测。对照服务串行运行，后台线程取样仅用于单独的诊断区组。"""
import argparse
import json
import os
from pathlib import Path
import subprocess as sp
import sys

HERE = Path(__file__).resolve().parent
# 六组都用 125 万/s，5 s 预热，60 s 正式，2 s 保护期。每组都在不同时段复现。
ORDERS = ('AFBECD', 'DCEBFA', 'BEADFC')


def call(script, *args):
    cmd = [sys.executable, '-B', str(HERE / ('tail_'+script+'.py')), *map(str, args)]
    print(' '.join(cmd), flush=True)
    sp.run(cmd, check=True)


def paired(jobs=None):
    for phase, idx in jobs or [('disk',1),('ram',1),('ram',2),('disk',2)]:
        root = Path(os.environ['QW_RESULTS'])
        src = Path(os.environ['QW_SCRATCH'])
        name = f'{phase}-1250000-{idx}-E_4_OCT_10'
        path = root/'sched'/name
        if (root/'trials'/name).exists() or path.exists():
            raise FileExistsError(name)
        observer=sp.Popen([sys.executable,'-B',str(HERE/'tail_sched.py'),str(src/'runs'/name),str(path)])
        try:
            call('memory','--run',f'{phase}:{idx}')
            if observer.wait(timeout=60):
                raise RuntimeError('调度采样异常 '+name)
        finally:
            if observer.poll() is None:
                observer.terminate()
                observer.wait()
        call('sched','--analyze',root/'trials'/name,path)


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('blocks',nargs='+',choices=['warmup','first','reverse','third','deep','files','branchpilot','branch','repair','replay'])
    for block in cli.parse_args().blocks:
        if block=='warmup':
            import next_prepare
            next_prepare.calibration()
            call('run','bare:F:1:4:0','sample:F:1:4:2','probe3:F:1:4:3','probe1:F:1:4:1','smoke:A:1:4:2',
                 'probe2:F:2:15:2','bare:F:2:15:0')
        elif block in ('first','reverse','third'):
            i=('first','reverse','third').index(block)
            phase='long' if not i else 'repeat'
            call('run',*(f'{phase}:{arm}:{i+1}:60:2' for arm in ORDERS[i]))
        elif block=='deep':
            call('deep','--run','F',1,'A',1)
        elif block=='files':
            paired()
        elif block=='branchpilot':
            call('branch','candidate:1:15','base:1:15')
        elif block=='branch':
            call('branch','base:1:60','candidate:1:60','candidate:2:60','base:2:60')
            call('branch','candidate:1:15:800000','base:1:15:800000','base:2:15:800000',
                 'candidate:2:15:800000','candidate:3:15:800000','base:3:15:800000')
            # 速率复核保留旧结果，独立编号，不能替换原始观察。
            call('block','repair')
        elif block=='repair':
            root=Path(os.environ['QW_RESULTS'])
            for p in sorted((root/'trials').glob('*/trial.json')):
                m=json.loads(p.read_text())
                if m['phase'] not in ('long','repeat'): continue
                q=json.loads((p.parent/'row.json').read_text())
                if not q['all_ok']:
                    call('run',f"repair:{m['arm']}:{m['index']}:60:2")
            # 分支原设定若两轮均未跟上，作为过载报告，不反复试到通过。
            for p in sorted((root/'branch').glob('*/row.json')):
                q=json.loads(p.read_text())
                if q['seconds']==60 and not q['all_ok'] and q['index']<=2 and q['arm']=='candidate':
                    call('branch',f"{q['arm']}:{q['index']+2}:60")
        elif block=='replay':
            for p in sorted((Path(os.environ['QW_RESULTS'])/'replay').glob('*/pairs.csv')):
                if not (p.parent/'replay_summary.csv').is_file():
                    call('replay','replay',p.parent,'--rounds',100)


if __name__=='__main__':
    main()
