"""独立重做四项冷路径核对。只在服务与定时回放全部结束后调用。"""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess as sp
import sys
import tempfile

HERE = Path(__file__).resolve().parent

def run(root):
    assert __debug__, '离线校验不能使用 python -O'
    def call(name,*args):
        sp.run([sys.executable,'-B',str(HERE/('tail_'+name+'.py')),*args],check=True)
    scripts={'history':'current','case':'cases','event_audit':'event_audit','probe_audit':'probe_audit'}
    with tempfile.TemporaryDirectory(dir=root,prefix='.checks-') as temp:
        scratch=Path(temp)
        # 所有检查都在临时位置完成后再发布，重复执行不会覆盖原始数据。
        (scratch/'trials').symlink_to((root/'trials').resolve(),target_is_directory=True)
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs=[pool.submit(call,code,root,scratch/dest) for code,dest in scripts.items()]
            jobs+=[pool.submit(call,code,'--analyze',scratch) for code in ('deep','book')]
            for task in jobs: task.result()
        call('recovery',scratch)
        for kind in [*scripts.values(),'deep','bookdiag','recovery']:
            for file in (scratch/kind).glob('*.csv'):
                (root/kind).mkdir(exist_ok=True)
                file.replace(root/kind/file.name)
    call('tables',root)
    call('kernel',root)
    call('wait',root)
    call('perf','analyze',root)
    call('offcpu',root)

if __name__=='__main__':
    run(Path(sys.argv[1]).resolve())
