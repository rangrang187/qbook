"""仅构建独立 Book 诊断程序，复用已编好的 tail 对象。
python3 -B tail_book.py "$QW_BUILD"
python3 -B tail_book.py --run A 1 F 1 --seconds 15
python3 -B tail_book.py --analyze "$QW_RESULTS"
可用 --pilot A 1 先跑 4 秒校准。要求使用与 tail_run 相同的环境。
"""
from pathlib import Path
import csv
import gzip
import json
import os
import shlex
import subprocess
import sys

PROBE = r"""
#include "Probe.h"
#include <sched.h>
#include <sys/resource.h>
#include <ctime>
#include <cstdint>
#include <fstream>
#include <stdexcept>
namespace qbook::latency {
namespace bookdiag {
using Ns = std::uint64_t;
struct Anchor {
  Ns seq, start, finish, cpu;
  long voluntary, involuntary, minor, major;
  int processor;
};
struct Note { Ns previous, before, after; Anchor left, right; };
static Note notes[1U<<18];
static Anchor last{};
static Ns samples, total, worst, regular, size, previous, costly;
static Anchor sample(Ns seq) {
  auto a = Now();
  timespec c{};
  rusage r{};
  if (clock_gettime(CLOCK_THREAD_CPUTIME_ID,&c) || getrusage(RUSAGE_THREAD,&r))
    throw std::runtime_error("Book 线程时钟或资源采样失败");
  auto id=sched_getcpu();
  auto z=Now();
  if (!a || a>z) throw std::runtime_error("Book 单调钟失败");
  ++samples;
  total += z-a;
  if (z-a > worst) worst=z-a;
  if (z-a >= 50000) ++costly;
  return {seq,a,z,static_cast<Ns>(c.tv_sec)*1000000000ULL+c.tv_nsec,r.ru_nvcsw,r.ru_nivcsw,
          r.ru_minflt,r.ru_majflt,id};
}
static inline void observe(Ns seq,Ns before,Ns after) {
  // 不在两个 Apply 时间戳之间读任何额外的时钟。
  Ns old=previous;
  previous=after;
  bool slow=old && (before-old>=50000 || after-before>=50000);
  bool tick=!old || !(seq&127);
  if (!tick && !slow) return;
  auto now=sample(seq);
  if (tick) ++regular;
  if (slow) {
    if (size==std::size(notes)) throw std::runtime_error("Book 诊断容量不足");
    notes[size++]={old,before,after,last,now};
  }
  last=now;
}
static void save() {
  std::ofstream out;
  out.exceptions(std::ios::failbit|std::ios::badbit);
  out.open("anchors.csv");
  out << "previous,before,after";
  for (auto name: {"left","right"})
    for (auto key: {"seq","begin","end","cpu","vcsw","ivcsw","minflt","majflt","core"})
      out << ',' << name << '_' << key;
  out << '\n';
  auto print=[&](const Anchor& a) {
    out << ',' << a.seq << ',' << a.start << ',' << a.finish << ',' << a.cpu << ','
        << a.voluntary << ',' << a.involuntary << ',' << a.minor << ',' << a.major << ','
        << a.processor;
  };
  for (Ns j=0;j<size;++j) {
    const auto& e=notes[j];
    out << e.previous << ',' << e.before << ',' << e.after;
    print(e.left);
    print(e.right);
    out << '\n';
  }
  out.close();
  out.open("anchor_cost.csv");
  out << "samples,regular,slow,total_ns,worst_ns,ge50us\n"
      << samples << ',' << regular << ',' << size << ',' << total << ',' << worst
      << ',' << costly << '\n';
  out.close();
}
}
}
"""


def transform(src):
    export = "void ExportRecordBlocks() {"
    note = "  if (latency::watch) latency::note(1, before, after);"
    if src.count(export) != 1 or src.count(note) != 1:
        raise ValueError("需要 tail_build 生成的临时 BookThread 副本")
    return PROBE + src.replace(export, export+"\n  bookdiag::save();").replace(
        note, note+"\n  if (latency::watch) latency::bookdiag::observe(seq, before, after);")


def build(b):
    main=b/'next/study'
    cmd=subprocess.check_output(['ninja','-t','commands','qbook_latency'],cwd=b,text=True)
    link=shlex.split(cmd.splitlines()[-1].split('&&')[1])
    link[link.index('-o')+1]=str(main/'bookdiag')
    compile_cmd=None
    for e in json.loads((b/'compile_commands.json').read_text()):
        p=Path(e['file'])
        if 'qbook_latency.dir/' not in e['command'] or p.stem not in (
            'WriterThread','ServiceTrial','Validate','ParquetWriter','Service','FeedThread','BookThread'):
            continue
        cc=shlex.split(e['command'])
        idx=cc.index('-o')+1
        obj=main/(p.name+'.o')
        if p.stem=='FeedThread':
            obj=b/'study'/(p.name+'.o')
        if p.stem=='ParquetWriter':
            obj=main/'tail_ParquetWriter.o'
        if p.stem=='BookThread':
            target=main/'bookdiag_BookThread.cpp'
            target.write_text(transform((main/'tail_BookThread.cpp').read_text()))
            obj=target.with_suffix('.o')
            cc[cc.index(str(p))]=str(target)
            compile_cmd=cc
        elif not obj.is_file():
            raise FileNotFoundError(obj)
        link[link.index(cc[idx])]=str(obj)
        cc[idx]=str(obj)
        cc[1:1]=['-I'+str(main),'-I'+str(Path(__file__).resolve().parent)]
    if not compile_cmd:
        raise RuntimeError('缺少 BookThread 编译指令')
    subprocess.run(compile_cmd,cwd=b,check=True)
    subprocess.run(link+['-Wl,--export-dynamic','-ldl'],cwd=b,check=True)


def read(path):
    op = gzip.open if path.suffix=='.gz' else open
    with op(path,'rt',encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))


def capture(d):
    """退出后在原始时间戳释放以前核对，保留每次长间隔的精确接收时间与积压。"""
    import numpy as np
    recv,book=[np.memmap(d/(key+'.bin'),dtype='i8',mode='r') for key in ('t2','t10')]
    with (d/'anchors.csv').open() as raw, gzip.open(d/'anchors.csv.gz','xt',compresslevel=2) as dst:
        ins=csv.DictReader(raw)
        out=csv.DictWriter(dst,fieldnames=ins.fieldnames+['recv','pending_before','pending_after'])
        out.writeheader()
        for row in ins:
            i=int(row['right_seq'])-100001
            previous,before,after=map(int,(row['previous'],row['before'],row['after']))
            if 0<=i<len(book):
                if not (int(recv[i])<=before<=after==int(book[i]) and
                        (not i or previous==int(book[i-1]))):
                    raise ValueError(f"Book 探针与真实收取或更新时刻不符 {i}")
                row.update(recv=int(recv[i]),
                           pending_before=int(recv.searchsorted(before,'right'))-i,
                           pending_after=int(recv.searchsorted(after,'right'))-i)
            else:
                if i>=len(book):
                    raise ValueError(f"Book 序号越界 {i}")
                row.update(recv=-1,pending_before=-1,pending_after=-1)
            out.writerow(row)
    if len(read(d/'anchors.csv.gz'))!=int(read(d/'anchor_cost.csv')[0]['slow']):
        raise ValueError('锚点压缩后条数不一致')
    (d/'anchors.csv').unlink()


def run(args,pilot=False,seconds=60):
    import tail_run
    exe=tail_run.BASE.with_name('bookdiag')
    if not exe.exists():
        raise FileNotFoundError(exe)
    if not args or len(args)%2:
        raise ValueError('需要实验组和轮号，例如 A 1 F 1')

    def compact(d):
        capture(d)
        tail_run.compact(d)

    old,prev=tail_run.reduce.compact,tail_run.next_run.EXE
    try:
        for arm,n in zip(args[::2],args[1::2]):
            os.environ['QN_TAIL']='2'
            tail_run.reduce.compact=compact
            tail_run.next_run.EXE=exe
            tail_run.next_run.trial('bookpilot' if pilot else 'bookdiag',tail_run.ARMS[arm],
                                    1250000,int(n),(1,4,1) if pilot else (5,seconds,2))
    finally:
        tail_run.reduce.compact=old
        tail_run.next_run.EXE=prev


def intersections(intervals, ends, start, end):
    from bisect import bisect_right
    j=bisect_right(ends,start)
    while j<len(intervals) and intervals[j][0]<end:
        a,b,*rest=intervals[j]
        if min(b,end)>max(a,start):
            yield (max(a,start),min(b,end),*rest)
        j+=1


def covered(pieces):
    total=last=0
    for a,b,*_ in sorted(pieces):
        total+=max(0,b-max(last,a))
        last=max(last,b)
    return total


def inspect(d):
    """耗时、交集在纳秒整数上计算。每个被记录的停顿有一个独立锚点区间。
    先截去下一条行情尚未到达的空档、前一探针自身及正式窗口外部分。再把
    RecordQueue 满与快照取并集扣除。即使把两锚点间所有 CPU 时间都算给剩余
    区间，仍解释不完的墙钟才作为未计入线程 CPU 时间的下限。这个差值无法
    确定哪一个线程抢占、虚拟机是否被暂停，或线程在何时失去了调度机会。
    """
    row=json.loads((d/'row.json').read_text())
    trial=json.loads((d/'trial.json').read_text())
    if trial['status']!='CHECKED' or trial['exits']!=[0,0] or trial['tail_level']!=2:
        raise ValueError(f'{d} 运行未通过校验')
    start=int(read(d/'publisher.csv')[0]['origin'])+trial['warm']*10**9
    stop=start+trial['seconds']*10**9
    anchors=read(d/'anchors.csv.gz')
    costs={k:int(v) for k,v in read(d/'anchor_cost.csv')[0].items()}
    if len(anchors)!=costs['slow'] or not costs['samples']:
        raise ValueError(f'{d} 锚点缺失')
    records=[(int(r['begin']),int(r['end']),int(r['seq'])) for r in read(d/'record_blocks.csv')]
    work=read(d/'book_work.csv')
    snaps=[(int(r['begin']),int(r['end'])) for r in work if int(r['kind'])==2]
    applies={(int(r['begin']),int(r['end'])) for r in work if int(r['kind'])==1}
    for intervals in (records,snaps):
        if any(a>=b or (i and a<intervals[i-1][1]) for i,(a,b,*_) in enumerate(intervals)):
            raise ValueError(f'{d} 交集时间倒序')
    rend=[x[1] for x in records]
    send=[x[1] for x in snaps]
    diagnostic=[]
    left_seq=0
    last_end=0
    count_apply=0
    for sample in anchors:
        x={k:int(v) for k,v in sample.items()}
        old,a,b,recv=[x[k] for k in ('previous','before','after','recv')]
        seq=x['right_seq']
        delta={k:x['right_'+k]-x['left_'+k] for k in
               ('seq','cpu','vcsw','ivcsw','minflt','majflt')}
        if not (old<=a<=b<=x['right_begin']<=x['right_end'] and
                x['left_begin']<=x['left_end']<=a and x['left_begin']>=last_end and
                left_seq<=x['left_seq']<seq and 1<=delta['seq']<=128 and
                min(delta.values())>=0 and max(a-old,b-a)>=50000):
            raise ValueError(f'{d} seq={seq} 时序或累计计数错误 {x}')
        if b-a>=50000:
            if (a,b) not in applies:
                raise ValueError(f'{d} seq={seq} Apply 与 book_work 不一致')
            count_apply+=1
        # 上一个异常锚点可直接成为此异常的左锚点，计数区间不重复。
        left_seq=seq
        last_end=x['right_begin']
        if b<=start or old>=stop:
            continue
        if recv<0 or recv>a or x['pending_before']<1 or x['pending_after']<x['pending_before']:
            raise ValueError(f'{d} seq={seq} 缺少实际接收证据')
        raw=max(old,start)
        end=min(b,stop)
        begin=min(end,max(raw,recv,x['left_end']))
        # prev_record_full 表示上一条确实遇过队满，而 record_us 只记已有输入的交集。
        prev_full=any(z[2]==seq-1 for z in intersections(records,rend,old,a))
        blocked=list(intersections(records,rend,begin,end))
        snapshot=list(intersections(snaps,send,begin,end))
        active=end-begin
        either=covered(blocked+snapshot)
        clean=active-either
        cpu=delta['cpu']
        floor=max(0,clean-cpu)
        info=dict(name=d.name,arm=trial['arm'],seq=seq,left_seq=x['left_seq'],
                  at_ms=(begin-start)/1e6,recv_ms=(recv-start)/1e6,after_ms=(b-start)/1e6,
                  prev_record_full=int(prev_full),pending_before=x['pending_before'],
                  pending_after=x['pending_after'],anchor_events=delta['seq'],
                  anchor_wall_us=(x['right_end']-x['left_begin'])/1000,
                  anchor_cpu_us=cpu/1000,anchor_vcsw=delta['vcsw'],anchor_ivcsw=delta['ivcsw'],
                  anchor_minor=delta['minflt'],anchor_major=delta['majflt'],
                  left_core=x['left_core'],right_core=x['right_core'],
                  probe_cut_us=max(0,begin-max(raw,recv))/1000,
                  idle_cut_us=max(0,min(end,recv)-raw)/1000,
                  raw_gap_us=(a-old)/1000,raw_apply_us=(b-a)/1000,
                  market_us=(b-recv)/1000,active_us=active/1000,
                  active_gap_us=max(0,min(end,a)-begin)/1000,
                  active_apply_us=max(0,end-max(a,begin))/1000,
                  record_us=covered(blocked)/1000,snapshot_us=covered(snapshot)/1000,
                  overlap_union_us=either/1000,clean_us=clean/1000,off_lower_us=floor/1000)
        diagnostic.append(info)
    if count_apply!=len(applies):
        raise ValueError(f'{d} Apply 间隔总数与 book_work 不一致')
    comparison=d.parent/f"long-{row['rate']}-1-{row['label']}"/'row.json'
    ref=json.loads(comparison.read_text()) if comparison.exists() else {}
    high=[x for x in diagnostic if x['clean_us']>=1000]
    summary=dict(name=d.name,arm=trial['arm'],seconds=trial['seconds'],verified=row['verified'],
                 all_ok=row['all_ok'],market_p999_us=row['market_p999_us'],over_1ms=row['over_1ms'],
                 record_blocks=row['record_blocks'],feed_blocks=row['feed_blocks'],
                 long_reference=ref.get('name','N/A'),long_market_p999_us=ref.get('market_p999_us','N/A'),
                 samples=costs['samples'],extra_samples=costs['samples']-costs['regular'],
                 probe_mean_us=round(costs['total_ns']/costs['samples']/1000,4),
                 probe_max_us=costs['worst_ns']/1000,probe_ge_50us=costs['ge50us'],
                 probe_total_us=costs['total_ns']/1000,observed=len(diagnostic),
                 record_overlap=sum(x['record_us']>0 for x in diagnostic),
                 snapshot_overlap=sum(x['snapshot_us']>0 for x in diagnostic),
                 active_ge_1ms=sum(x['active_us']>=1000 for x in diagnostic),
                 clean_ge_1ms=len(high),
                 clean_ge_1ms_ivcsw=sum(x['anchor_ivcsw']>0 for x in high),
                 clean_ge_1ms_vcsw=sum(x['anchor_vcsw']>0 for x in high),
                 clean_ge_1ms_minor=sum(x['anchor_minor']>0 for x in high),
                 clean_ge_1ms_major=sum(x['anchor_major']>0 for x in high),
                 clean_ge_1ms_changed_cpu=sum(x['left_core']>=0 and x['right_core']>=0 and
                                             x['left_core']!=x['right_core'] for x in high),
                 clean_ge_1ms_total_us=round(sum(x['clean_us'] for x in high),3),
                 clean_ge_1ms_off_lower_us=round(sum(x['off_lower_us'] for x in high),3),
                 clean_max_us=max((x['clean_us'] for x in diagnostic),default=0),
                 off_lower_max_us=max((x['off_lower_us'] for x in diagnostic),default=0))
    return summary,diagnostic


def analyze(root):
    destination=root/'bookdiag'
    if destination.exists():
        raise FileExistsError(destination)
    summaries=[]
    events=[]
    for x in sorted((root/'trials').glob('book*/anchors.csv.gz')):
        summary,observed=inspect(x.parent)
        print(summary)
        summaries.append(summary)
        events.extend(observed)
    if not summaries:
        raise ValueError('未发现 Book 诊断归档')
    destination.mkdir()
    for path,group in [('runs.csv',summaries),('events.csv',events)]:
        with (destination/path).open('x',encoding='utf-8-sig',newline='') as f:
            if group:
                csvout=csv.DictWriter(f,fieldnames=list(group[0]))
                csvout.writeheader()
                csvout.writerows(group)


if __name__=='__main__':
    duration=60
    if '--seconds' in sys.argv:
        i=sys.argv.index('--seconds')
        duration=int(sys.argv[i+1])
        if not 1<=duration<=73:
            raise ValueError('正式时长必须介于 1 和 73 秒')
        del sys.argv[i:i+2]
    if sys.argv[1]=='--analyze':
        analyze(Path(sys.argv[2]))
    elif sys.argv[1] in ('--run','--pilot'):
        run(sys.argv[2:],sys.argv[1]=='--pilot',duration)
    else:
        build(Path(sys.argv[1]).resolve())
