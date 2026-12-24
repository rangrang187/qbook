"""按先后顺序在真实磁盘跑对照。只改实验程序的导出和离线处理，不改服务源码。"""
import csv
import gzip
import json
import os
from pathlib import Path
import shutil
import sys

import numpy as np
import next_run
import reduce
import tail_replay

ROOT = next_run.ROOT
BASE = next_run.EXE
ORIGINAL = reduce.compact
ARMS = dict(A="V9_0_none_0", B="E_0_none_0", C="E_1_none_0", D="E_2_none_0",
            E="E_4_none_0", F="E_4_OCT_10", G="E_0_OCT_10", H="V9_4_none_0")


def align(d):
    """按实际接收时间归窗，保留慢行情总数以及每毫秒行情数，不能用同窗代替因果。"""
    m = json.loads((d/"trial.json").read_text())
    t = int((d/"origin").read_text()) + m["warm"]*10**9
    st = m["rate"]*m["warm"]
    end = st + m["rate"]*m["seconds"]
    recv, book = [np.memmap(d/(key+".bin"), dtype="i8", mode="r") for key in ("t2","t10")]
    added = np.memmap(d/"add.bin",dtype="u8",mode="r")
    ticks = np.arange(m["seconds"]*1000+1,dtype='i8')*10**6+t
    nr, nb = (np.searchsorted(x,ticks) for x in (recv,book))
    na = np.searchsorted((added & ((1<<62)-1)).view("i8"), ticks)
    # 每个实际接收时间窗口中只统计原计划位于正式测量段的记录。
    rows=[]
    with gzip.open(d/"slow.csv.gz","wt",compresslevel=2) as out:
        out.write("seq,recv_ns,book_ns,add_ns\n")
        for i in range(st,end,2000000):
            j=min(end,i+2000000)
            slow=np.flatnonzero(book[i:j]-recv[i:j] > 1000000)+i
            if len(slow):
                rows.append(slow)
                np.savetxt(out, np.column_stack((slow+100001,recv[slow],book[slow],(added[slow]&((1<<62)-1)).astype("i8"))),fmt="%d",delimiter=",")
    slow=np.concatenate(rows) if rows else np.empty(0,dtype="i8")
    ns=np.searchsorted(recv[slow],ticks)
    assert len(slow)==json.loads((d/"row.json").read_text())["over_1ms"]
    with gzip.open(d/"actual_ms.csv.gz","wt",compresslevel=2) as out:
        out.write("ms,received,updated,added,pre_book,pre_add,over_1ms_by_recv\n")
        np.savetxt(out,np.column_stack((np.arange(len(ticks)-1),np.diff(nr),np.diff(nb),np.diff(na),
                  (nr-nb)[1:],(nb-na)[1:],np.diff(ns))),fmt="%d",delimiter=",")


def compact(d):
    meta=json.loads((d/'trial.json').read_text())
    level=int(os.environ['QN_TAIL'])
    meta.update(tail_level=level,arm=next(k for k,v in ARMS.items() if v==meta["label"]))
    (d/'trial.json').write_text(json.dumps(meta,indent=1))
    if level:
        src=d/"tail.csv"
        with src.open("rb") as inp,gzip.open(d/'tail.csv.gz','wb',compresslevel=1) as out:
            shutil.copyfileobj(inp,out)
        with gzip.open(d/'tail.csv.gz','rt') as f,gzip.open(d/"groups.csv.gz","rt") as g:
            assert sum(1 for _ in f)==sum(1 for _ in g)
        src.unlink()
    align(d)
    if level and meta["seconds"] >= 60:
        # 在核对完全部行组之后抽出所有异常批及相邻批，随后才能清理整轮文件。
        import tail_keep
        tail_keep.extract(d)
    if level and meta["phase"] not in ('probe1','probe3','probe2','smoke'):
        tail_replay.extract(d, ROOT/'replay'/meta["name"])
    ORIGINAL(d)

def trial(phase,arm,index,seconds,level):
    os.environ["QN_TAIL"]=str(level)
    next_run.EXE=BASE.with_name('tail') if level else BASE
    reduce.compact=compact
    try:
        result=next_run.trial(phase,ARMS[arm],1250000,index,(5,seconds,2) if seconds>=15 else (1,seconds,1))
        if not result["all_ok"]: print("未满足速率筛查，保留本轮",result["name"],flush=True)
        return result
    finally: reduce.compact=ORIGINAL

if __name__=="__main__":
    for arg in sys.argv[1:]:
        phase,arm,i,s,l=arg.split(':')
        trial(phase,arm,int(i),int(s),int(l))
