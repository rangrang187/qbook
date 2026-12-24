"""在已编好的 next/study 与 tail 基础上单独构建深度观察程序。
python3 -B tail_deep.py "$QW_BUILD"
python3 -B tail_deep.py --run F 1 A 1
python3 -B tail_deep.py --analyze "$QW_RESULTS"
运行使用 tail_run 的相同环境、正式窗口和完整读回校验。只观察实验副本。
"""
import csv
import gzip
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import tail_probe

HERE = Path(__file__).resolve().parent


def once(src, old, new):
    if src.count(old) != 1:
        raise ValueError(f"深度探针源码发生变化 {old}")
    return src.replace(old, new)


def transform(src):
    src = tail_probe.transform(src)
    # 仅在临时翻译单元中扩展原始探针，不改变普通 tail 二进制或它导出的字段。
    header = (HERE / "tail_probe.inc").read_text()
    header = once(header, "namespace qtail {",
                  "namespace qdeep { static void FirstZ(); static void BeforeIo(); }\nnamespace qtail {")
    header = once(header, "  Timer t(b->z);", "  qdeep::FirstZ();\n  Timer t(b->z);")
    header = once(header, "  qtail::Timer t(qtail::b->io);",
                  "  qdeep::BeforeIo();\n  qtail::Timer t(qtail::b->io);")
    src = once(src, '#include "tail_probe.inc"', header + '''
#include "tail_deep.inc"
namespace qdeep {
static void BeforeIo() { if (current && current->pending) current->bad = true; }
}''')
    src = once(src, '  qtail::Save(span_count);',
               '  qtail::Save(span_count);\n  qdeep::Save(span_count, spans);')
    src = once(src, '      qtail::f->cpu = qtail::Cpu();',
               '      qdeep::waits[drain_count].Begin();\n      qtail::f->cpu = qtail::Cpu();')
    line = '    if (qtail::f) qtail::f->cpu = qtail::Cpu() - qtail::f->cpu;'
    src = once(src, line, line + '\n    if (qtail::f) qdeep::waits[drain_count-1].End();')
    src = once(src, '    qtail::active = qtail::level >= 2;',
               '''    if (qtail::level != 3) throw std::runtime_error("deep requires QN_TAIL=3");
    qdeep::Begin(span_count, table->num_columns());
    qtail::active = true;''')
    return once(src, '    qtail::active = false;',
                '    qtail::active = false;\n    qdeep::End();')


def build(b):
    directory = b / 'next/study'
    command = subprocess.check_output(['ninja', '-t', 'commands', 'qbook_latency'], cwd=b, text=True)
    link = shlex.split(command.splitlines()[-1].split('&&')[1])
    link[link.index('-o')+1] = str(directory/'deep')
    compile_cmd = None
    for item in json.loads((b/'compile_commands.json').read_text()):
        path = Path(item['file'])
        if 'qbook_latency.dir/' not in item['command'] or path.stem not in (
                'WriterThread', 'ServiceTrial', 'Validate', 'ParquetWriter', 'Service',
                'FeedThread', 'BookThread'):
            continue
        cc = shlex.split(item['command'])
        pos = cc.index('-o')+1
        obj = directory / (path.name + '.o')
        if path.stem == 'FeedThread':
            obj = b / 'study' / (path.name + '.o')
        if path.stem == 'BookThread':
            obj = directory / 'tail_BookThread.o'
        if path.stem == 'ParquetWriter':
            target = directory / 'deep_ParquetWriter.cpp'
            target.write_text(transform((directory / path.name).read_text()))
            obj = target.with_suffix('.o')
            cc[cc.index(str(path))] = str(target)
            compile_cmd = cc
        elif not obj.is_file():
            raise FileNotFoundError(obj)
        link[link.index(cc[pos])] = str(obj)
        cc[pos] = str(obj)
        cc[1:1] = ['-I'+str(directory), '-I'+str(HERE)]
    if not compile_cmd:
        raise RuntimeError('缺少 ParquetWriter 编译指令')
    subprocess.run(compile_cmd, cwd=b, check=True)
    subprocess.run(link+['-Wl,--export-dynamic', '-ldl'], cwd=b, check=True)


def run(args):
    import tail_run
    if not args or len(args)%2:
        raise ValueError('--run 后应给出实验组和轮次，如 F 1 A 1')
    deep = tail_run.BASE.with_name("deep")
    if not deep.exists():
        raise FileNotFoundError(deep)
    original = tail_run.compact

    def compact(d):
        raw = d/'deep.csv'
        with raw.open('rb') as src, gzip.open(d/'deep.csv.gz','xb',compresslevel=1) as dst:
            shutil.copyfileobj(src,dst)
        with gzip.open(d/'deep.csv.gz','rt') as f, gzip.open(d/'groups.csv.gz','rt') as g:
            if sum(1 for _ in f) != sum(1 for _ in g):
                raise ValueError('深度观察与批次数不匹配')
        raw.unlink()
        original(d)

    old, old_exe = tail_run.reduce.compact, tail_run.next_run.EXE
    try:
        for arm, trial in zip(args[::2], args[1::2]):
            os.environ['QN_TAIL'] = '3'
            tail_run.next_run.EXE = deep
            tail_run.reduce.compact = compact
            tail_run.next_run.trial('deep', tail_run.ARMS[arm], 1250000, int(trial), (5,15,2))
    finally:
        tail_run.reduce.compact = old
        tail_run.next_run.EXE = old_exe


COLUMNS = dict(
    orders='seq order_id price qty new_qty event_ns recv_ns instrument_id side type action'.split(),
    trades='seq buy_order_id sell_order_id price qty event_ns recv_ns instrument_id side'.split(),
    cancels='seq order_id qty event_ns recv_ns instrument_id side'.split(),
    levels='seq price qty event_ns recv_ns instrument_id side'.split(),
    books='event_ns recv_ns instrument_id bid_price bid_qty ask_price ask_qty'.split())
USAGE = [p+'_'+key for p in ('front','bg')
         for key in ('vcsw','ivcsw','minflt','majflt','inblock','oublock')]


def check_columns():
    """先与独立读回测试中的五个 schema 核对，避免列数相同但顺序错位。"""
    import re
    readback = HERE.parents[1]/'tests/support/ParquetReadback.cpp'
    declarations = re.findall(
        r'result\.(\w+)\s*=\s*Read\(directory\s*/\s*"(\w+)\.parquet",\s*max_rows_per_file,'
        r'\s*\{([^{}]+)\}\);', readback.read_text(encoding='utf-8'))
    if len(declarations) != len(COLUMNS) or {name for name, _, _ in declarations} != set(COLUMNS):
        raise ValueError(f'{readback} 无法确认五个文件的字段声明，请检查读回测试')
    for name, file, fields in declarations:
        expected = re.findall(r'(?:I64|U32|U8|List)\("([^"]+)"\)', fields)
        if file != name or expected != COLUMNS[name]:
            raise ValueError(f'{name} 的读回字段为 {expected}，分析配置为 {COLUMNS[name]}')


def analyze(root):
    """单调纳秒求差，输出微秒。慢批按 write 起点，慢交接按 request 起点归窗。
    front、bg 两组 getrusage 分别包围申请位置和 WriteTable，含少量探针开销。
    pool 指默认 Arrow 内存池在该区间内进程级累计增量，包含其他线程。
    """
    import statistics
    check_columns()
    dest=root/'deep'
    if dest.exists():
        raise FileExistsError(dest)
    summaries, events = [], []
    for path in sorted((root/'trials').glob('*/deep.csv.gz')):
        folder=path.parent
        trial=json.loads((folder/'trial.json').read_text())
        if trial['status']!='CHECKED' or int(trial['tail_level'])!=3 or trial['exits']!=[0,0]:
            raise ValueError(f'{folder} 深度观察状态错误')
        with (folder/'publisher.csv').open(encoding='utf-8-sig') as f:
            start=int(next(csv.DictReader(f))['origin'])+trial['warm']*10**9
        finish=start+trial['seconds']*10**9
        normal, slow, acquire = [], [], []
        batch_count=0
        invalid=0
        with (gzip.open(folder/'groups.csv.gz', 'rt') as g, gzip.open(folder/'tail.csv.gz', 'rt') as t,
              gzip.open(path, 'rt') as d):
            for i,(group,tail,deep) in enumerate(zip(csv.DictReader(g),csv.DictReader(t),
                                                       csv.DictReader(d),strict=True)):
                x={k:int(v) for k,v in deep.items()}
                y={k:int(v) for k,v in tail.items()}
                context=f"{folder.name} 批次 {i}（从 0 起）文件 {group['file']}"
                if group['file'] not in COLUMNS:
                    raise ValueError(f'{context} 无法识别')
                cols=COLUMNS[group['file']]
                a,b,req,grant=map(int,(group['write'],group['end'],group['request'],group['grant']))
                wall=b-a
                wait=grant-req
                if not i==x['batch']==y['batch']:
                    raise ValueError(f"{context} 序号不一致，deep={x['batch']}，tail={y['batch']}")
                if x['ncols']!=len(cols):
                    raise ValueError(f"{context} 探针记录 {x['ncols']} 列，预期 {len(cols)} 列 {cols}")
                if not req<=grant<=a<=b:
                    raise ValueError(f'{context} 交接和写入时间倒序 {req}, {grant}, {a}, {b}')
                for key in USAGE:
                    if x[key] < 0:
                        raise ValueError(f'{context} 线程资源计数 {key}={x[key]} 小于零')
                if y['write_cpu']<0 or y['nwrite']<=0 or y['nz']<=0:
                    raise ValueError(f"{context} write_cpu={y['write_cpu']}, nwrite={y['nwrite']}, nz={y['nz']}")
                valid=x['valid']==1
                if valid:
                    prep=[x['prep'+str(j)] for j in range(len(cols))]
                    if not (x['codec_count']==x['prep_count']==len(cols)
                            and x['prep_other']>=0 and sum(prep)==x['prep']
                            and 0<=x['prep_col0']<len(cols)
                            and x['prep_max']==max(prep)==prep[x['prep_col0']]
                            and a<=x['prep_start']<=b-x['prep_max']
                            and sum(x[z] for z in ('codec','prep','prep_other'))+y['io']+y['compress']==wall):
                        raise ValueError(f"{context} 列拆分不一致，列数 {len(cols)}，"
                                         f"codec_count={x['codec_count']}, prep_count={x['prep_count']}, "
                                         f"prep_col0={x['prep_col0']}, prep={x['prep']}, "
                                         f"各列准备时间 {prep}，批写耗时 {wall} ns")
                else:
                    invalid+=1
                batch_count+=1
                wmark=start<=a<finish
                smark=wmark and wall>=10**6
                amark=start<=req<finish and wait>=10**6
                if not (wmark or amark):
                    continue
                event=dict(name=folder.name,arm=trial.get('arm',''),batch0=i,batch1=i+1,
                           file=group['file'],rows=group['rows'],trigger=group['trigger'],
                           slow_write=int(smark),slow_acquire=int(amark),valid=int(valid),
                           write_at_us=(a-start)/1000,request_at_us=(req-start)/1000,
                           wall_us=wall/1000,write_cpu_us=y['write_cpu']/1000,
                           acquire_us=wait/1000,acquire_cpu_us=y['acquire_cpu']/1000,
                           io_us=y['io']/1000,io_cpu_us=y['io_cpu']/1000,
                           z_us=y['compress']/1000,z_cpu_us=y['z_cpu']/1000,
                           ncols=len(cols),codec_count=x['codec_count'],prep_count=x['prep_count'],
                           prep_col0=x['prep_col0'] if valid else 'N/A',
                           prep_field=cols[x['prep_col0']] if valid else 'N/A',
                           prep_at_us=(x['prep_start']-start)/1000 if valid else 'N/A')
                for key in ('codec','prep','prep_cpu','prep_max','prep_other'):
                    event[key+'_us']=x[key]/1000 if valid else 'N/A'
                for key in USAGE+['pool_alloc','pool_bytes']:
                    event[key]=x[key]
                if smark or amark:
                    events.append(event)
                if wmark:
                    (slow if smark else normal).append(event)
                if amark:
                    acquire.append(event)
        if not batch_count or not normal:
            raise ValueError(f'{folder} 观察样本不足')
        summary=dict(name=folder.name,arm=trial.get('arm',''),physical_batches=batch_count,
                     invalid_decomposition=invalid,batches=len(normal)+len(slow),
                     write_ge_1ms=len(slow),acquire_ge_1ms=len(acquire))
        for tag,group in [('normal',normal),('slow',slow),('acquire',acquire)]:
            keys = (['acquire_us','acquire_cpu_us'] if tag=='acquire' else
                    ['wall_us','write_cpu_us','io_us','io_cpu_us','z_us','z_cpu_us',
                     'codec_us','prep_us','prep_cpu_us','prep_other_us','pool_alloc','pool_bytes'])
            for key in keys:
                vals=[r[key] for r in group if r[key]!='N/A' and r[key]>=0]
                value=round(statistics.fmean(vals),4) if vals and len(vals)==len(group) else 'N/A'
                summary[tag+'_mean_'+key]=value
            role='front' if tag=='acquire' else 'bg'
            for key in [k for k in USAGE if k.startswith(role)]:
                summary[tag+'_'+key+'_batches']=sum(r[key]>0 for r in group)
                summary[tag+'_'+key+'_sum']=sum(r[key] for r in group)
            if tag!='acquire':
                summary[tag+'_no_switch_batches']=sum(not(r['bg_vcsw'] or r['bg_ivcsw']) for r in group)
                summary[tag+'_with_switch_batches']=len(group)-summary[tag+'_no_switch_batches']
        summaries.append(summary)
        print(folder.name, 'batches',batch_count, 'invalid',invalid, 'slow',len(slow),
              'with switches',summary['slow_with_switch_batches'],'long acquisitions',len(acquire))
    if not summaries:
        raise ValueError('没有 deep.csv.gz')
    dest.mkdir()
    for filename, data, keys in [('runs.csv',summaries,list(summaries[0])),
                                 ('slow.csv',events,list(event))]:
        with (dest/filename).open('x', encoding='utf-8-sig', newline='') as f:
            out=csv.DictWriter(f,fieldnames=keys)
            out.writeheader()
            out.writerows(data)


if __name__ == '__main__':
    if sys.argv[1] == '--run':
        run(sys.argv[2:])
    elif sys.argv[1] == '--analyze':
        analyze(Path(sys.argv[2]))
    else:
        build(Path(sys.argv[1]).resolve())
