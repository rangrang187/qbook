"""核对整轮批次与逐批探针。冷路径独立复核，输入时间为纳秒，CSV 时间统一为微秒。

batch0 从零计，batch1 与 tail_history 的物理批号相同。以 WriteTable 开始、申请位置
两个独立时间分别选正式样本，保留完整调用时长。队满交集限定在正式窗口内，跨界
也纳入。block_* 是同一组队满区间的不同切面，存在包含关系，不能直接相加。
notify_wait 仅指真正调用 wait 时从依赖批次完成通知到 wait 返回的交集。它包含
恢复执行开销、抢占及读钟，无法单凭这项判断为何落后。0 级 / 缺探针轮不纳入。
runs.csv 的 slow_* 是超限样本累计值。slow.csv 每批一行，按 slow_write 或
slow_acquire 过滤。handoff.csv 展开前台准备、通知、取走和归还等慢阶段，
单纯等待上一批写完的 backlog 在 runs.csv 单列。时间戳 *_at_us 从正式窗口起算。
write_cpu / acquire_cpu 计时略包围对应墙钟区间，短操作 CPU 读数可略大于墙钟。
"""
import csv
import gzip
import json
import re
import sys
from pathlib import Path

try:
    import numpy as np
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'build/e2e-python'))
    import numpy as np

GROUPS = 'file,rows,trigger,first,deadline,request,grant,post,write,end,callback'
TAIL = ('batch,wait_begin,wait_return,wait_calls,acquire_cpu,publish_begin,publish_store,'
        'publish_notify,pick,write_cpu,callback_end,release_begin,release_store,release_notify,'
        'nwrite,bytes,io,io_max,io_cpu,io_start,nz,compress,z_max,z_cpu,z_start')
MS = 10**6
SEC = 10**9
COMMON = 'name phase label level k batch0 batch1'
SLOW = (COMMON + ' dep_batch0 file rows trigger slow_write slow_acquire write_at_us request_at_us'
        ' wait_calls nwrite bytes nz io_max_us z_max_us dep_file dep_release_notify_at_us'
        ' wait_return_at_us grant_at_us write_us write_cpu_us io_us io_cpu_us z_us z_cpu_us'
        ' acquire_us acquire_cpu_us notify_wait_us release_us wait_return_grant_us block_acquire_us'
        ' block_dep_write_us block_after_callback_us block_after_store_us block_after_notify_us'
        ' block_notify_wait_us block_wait_return_grant_us block_write_us').split()
HANDOFF = (COMMON + ' file rows trigger write_at_us stages prepare_us publish_us backlog_us'
           ' ready_gap_us start_us callback_us destroy_us release_signal_us').split()


def load(path, expected):
    with (gzip.open if path.suffix == '.gz' else open)(path, 'rt', encoding='utf-8-sig') as f:
        if f.readline().strip() != expected:
            raise ValueError(f'{path} 字段不匹配')
        dtype = [(key, 'U20' if key in ('file', 'trigger') else 'i8') for key in expected.split(',')]
        return np.loadtxt(f, delimiter=',', dtype=dtype, ndmin=1, comments=None).view(np.recarray)


def overlap_clock(folder, lo, hi, row):
    # 已排序的互斥区间，计算截至 t 为止有多长时间与 RecordQueue 重试重叠。
    starts, ends = [], []
    prev = 0
    with (folder / 'record_blocks.csv').open(encoding='utf-8-sig') as stream:
        for r in csv.DictReader(stream):
            a, b = int(r['begin']), int(r['end'])
            if not (prev <= a < b and int(r['failures']) > 0):
                raise ValueError(f'{folder} 队满时间有误')
            prev = b
            a, b = max(a, lo), min(b, hi)
            if a < b:
                starts.append(a)
                ends.append(b)
    end = np.array(ends, dtype='i8')
    prefix = np.cumsum(np.array([0] + ends, dtype='i8') - np.array([0] + starts, dtype='i8'))
    if row and (len(ends) != int(row['record_blocks']) or
                prefix[-1] != round(float(row['record_block_ms']) * MS)):
        raise ValueError(f'{folder} 队满区间与统计不一致')
    start = np.array(starts + [2**62], dtype='i8')

    def total(t):
        i = np.searchsorted(end, t, side='right')
        return prefix[i] + np.maximum(t - start[i], 0)

    def overlap(a, b):
        return np.maximum(total(b) - total(a), 0)

    return int(prefix[-1]), overlap


def audit(folder, path, handoffs=None):
    trial = json.loads((folder / 'trial.json').read_text())
    row = json.loads((folder / 'row.json').read_text()) if (folder / 'row.json').exists() else {}
    phase = trial['phase']
    probe = re.search('probe([123])', phase)
    level = int(trial.get('tail_level', probe[1] if probe else 2))
    if level == 0:
        return
    k = max(1, int(trial['QN_K']))
    with (folder / 'publisher.csv').open(encoding='utf-8-sig') as stream:
        lo = int(next(csv.DictReader(stream))['origin']) + int(trial['warm']) * SEC
    hi = lo + int(trial['seconds']) * SEC
    g, t = load(folder / 'groups.csv.gz', GROUPS), load(path, TAIL)

    def check(cond, msg):
        if not np.all(cond):
            raise ValueError(f'{folder} {msg}，位置 {np.flatnonzero(~np.asarray(cond))[:3]}')

    def chain(*cols):
        for a, b in zip(cols, cols[1:]):
            check(a <= b, '时间倒退')

    check(level in (1, 2, 3) and trial['status'] == 'CHECKED' and trial['exits'] == [0, 0],
          '运行状态异常')
    check(len(g) == len(t) and len(t) > k, '批次数不符')
    check(t.batch == np.arange(len(t)), '探针批号')
    check((g.rows > 0) & (g.rows <= 1024) & ((g.rows == 1024) == (g.trigger == 'full'))
          & np.isin(g.trigger, ['full', 'close', 'timeout'])
          & ((g.trigger != 'timeout') | ((g.first < g.deadline) & (g.deadline <= g.request))),
          '交批原因')
    check((g.first > 0) & (t.write_cpu >= 0) & (t.acquire_cpu >= 0), '时钟异常')
    chain(g.first, g.request, g.grant, g.post, t.publish_begin, t.publish_store, t.publish_notify)
    chain(t.publish_begin, t.pick, g.write, g.end, g.callback, t.callback_end,
          t.release_begin, t.release_store, t.release_notify)
    chain(t.publish_notify[:-1], g.request[1:])
    chain(t.release_notify[:-1], t.pick[1:])
    # 原子更新可在写线程的第二个时间戳前被看到，不能强制 grant 晚于 release_store。
    chain(t.release_begin[:-k], g.grant[k:])
    waited = t.wait_calls > 0
    check((t.wait_calls >= 0) & (waited | ((t.wait_begin == 0) & (t.wait_return == 0))),
          '等待标志')
    chain(g.request[waited], t.wait_begin[waited], t.wait_return[waited], g.grant[waited])
    wall, acquire = g.end - g.write, g.grant - g.request
    for calls, cost, maximum, start, cpu in (
            (t.nwrite, t.io, t.io_max, t.io_start, t.io_cpu),
            (t.nz, t['compress'], t.z_max, t.z_start, t.z_cpu)):
        check((calls >= 0) & (maximum >= 0) & (maximum <= cost) & (cpu >= 0)
              & ((level >= 3) | (cpu == 0))
              & ((level >= 2) | (calls == 0))
              & (((calls == 0) & (cost == 0) & (start == 0) & (cpu == 0)) |
                 ((calls > 0) & (start >= g.write) & (start + maximum <= g.end))),
              '分项时间异常')
    check((t.io + t['compress'] <= wall) & (t.bytes >= 0), '分项总和')
    if level >= 2:
        check((t.nwrite > 0) & (t.nz > 0) & (t.bytes > 0), '缺少分项事件')
    record, overlap = overlap_clock(folder, lo, hi, row)
    # 先在未切窗的完整 FIFO 上配对。最前面 k 个批次不依赖前批。
    def dep(v):
        return np.concatenate((np.zeros(k, dtype='i8'), v[:-k]))

    valid = np.arange(len(t)) >= k
    notify = np.maximum(g.request, dep(t.release_notify))
    late = np.maximum(notify, t.wait_begin)
    actual = np.where(valid & waited, np.maximum(0, t.wait_return - late), 0)
    blocks = dict(
        acquire=overlap(g.request, g.grant),
        dep_write=overlap(np.maximum(g.request, dep(g.write)), np.minimum(g.grant, dep(g.end))),
        after_callback=np.where(valid, overlap(np.maximum(g.request, dep(g.callback)), g.grant), 0),
        after_store=np.where(valid, overlap(np.maximum(g.request, dep(t.release_store)), g.grant), 0),
        after_notify=np.where(valid, overlap(notify, g.grant), 0),
        notify_wait=np.where(valid & waited, overlap(late, t.wait_return), 0),
        wait_return_grant=np.where(waited, overlap(t.wait_return, g.grant), 0),
        write=overlap(g.write, g.end))
    chain(blocks['notify_wait'], blocks['after_notify'], blocks['after_store'],
          blocks['after_callback'], blocks['acquire'])
    check(blocks['dep_write'] + blocks['after_callback'] <= blocks['acquire'], '归因交集')
    check(blocks['notify_wait'] <= actual, '等待交集')
    check(all(int(x.sum()) <= record for x in blocks.values()), '重复记账')
    mw = (lo <= g.write) & (g.write < hi)
    ma = (lo <= g.request) & (g.request < hi)
    sw, sa = mw & (wall >= MS), ma & (acquire >= MS)
    check(mw.any() and ma.any(), '正式窗口为空')
    base = dict(name=folder.name, phase=phase, label=trial['label'], level=level, k=k)
    run = dict(**base, batches=int(mw.sum()), acquisitions=int(ma.sum()),
               write_ge_1ms=int(sw.sum()), acquire_ge_1ms=int(sa.sum()),
               notify_wait_ge_1ms=int((ma & (actual >= MS)).sum()),
               write_max_us=wall[mw].max()/1000, acquire_max_us=acquire[ma].max()/1000,
               record_block_us=record/1000)
    for key, x in blocks.items():
        run[f'block_{key}_us'] = x.sum()/1000
    parts = dict(write=(wall, 1), write_cpu=(t.write_cpu, 1), io=(t.io, 2), io_cpu=(t.io_cpu, 3),
                 z=(t['compress'], 2), z_cpu=(t.z_cpu, 3), acquire=(acquire, 1),
                 acquire_cpu=(t.acquire_cpu, 1), notify_wait=(actual, 1),
                 release=(t.release_notify-t.callback_end, 1),
                 wait_return_grant=(np.where(waited, g.grant-t.wait_return, 0), 1))
    for key, (x, minimum) in parts.items():
        use = sa if key in ('acquire', 'acquire_cpu', 'notify_wait', 'wait_return_grant') else sw
        run[f'slow_{key}_us'] = x[use].sum()/1000 if level >= minimum else 'N/A'
    # 前台已发布与后台已空闲是两个独立条件。取两者中较晚的时间，
    # 排除正在写上一批的时间，保守估计两者均满足后后台取走的迟滞。
    prev_notify = np.concatenate((np.zeros(1, dtype='i8'), t.release_notify[:-1]))
    ready = np.maximum(t.publish_notify, prev_notify)
    hand = dict(prepare=t.publish_begin-g.grant,
                publish=t.publish_notify-t.publish_begin,
                backlog=np.maximum(0, prev_notify - t.publish_notify),
                ready_gap=np.maximum(0, t.pick-ready),
                start=g.write-t.pick, callback=t.callback_end-g.end,
                destroy=t.release_begin-t.callback_end,
                release_signal=t.release_notify-t.release_begin)
    # 仅手上有批次时的启动/收尾应视为传递迟滞。backlog 另外统计，
    # 避免把多批排队误认为交接本身慢。
    masks = dict(prepare=g.grant, publish=t.publish_begin, backlog=t.publish_notify,
                 ready_gap=ready, start=t.pick, callback=g.end,
                 destroy=t.callback_end, release_signal=t.release_begin)
    hits = {key: (lo <= ts) & (ts < hi) & (hand[key] >= MS) for key, ts in masks.items()}
    for key, mask in hits.items():
        run[f'{key}_ge_1ms'] = int(mask.sum())
        run[f'{key}_slow_total_us'] = hand[key][mask].sum()/1000
    run['block_ready_gap_us'] = overlap(ready, t.pick).sum()/1000
    if handoffs is not None:
        chosen = np.logical_or.reduce([mask for key,mask in hits.items() if key!='backlog'])
        for i in np.flatnonzero(chosen):
            event = dict(**base, batch0=i, batch1=i+1, file=g.file[i], rows=g.rows[i],
                         trigger=g.trigger[i], write_at_us=(g.write[i]-lo)/1000,
                         stages='|'.join(key for key,mask in hits.items() if mask[i]))
            event.update({key+'_us': x[i]/1000 for key,x in hand.items()})
            handoffs.append(event)
    samples = []
    for i in np.flatnonzero(sw | sa):
        j = i-k
        event = dict(**base, batch0=i, batch1=i+1, dep_batch0=j if j>=0 else 'N/A',
                     file=g.file[i], rows=g.rows[i], trigger=g.trigger[i],
                     slow_write=int(sw[i]), slow_acquire=int(sa[i]),
                     write_at_us=(g.write[i]-lo)/1000, request_at_us=(g.request[i]-lo)/1000,
                     wait_calls=t.wait_calls[i], nwrite=t.nwrite[i] if level>=2 else 'N/A',
                     bytes=t.bytes[i] if level>=2 else 'N/A', nz=t.nz[i] if level>=2 else 'N/A',
                     io_max_us=t.io_max[i]/1000 if level>=2 else 'N/A',
                     z_max_us=t.z_max[i]/1000 if level>=2 else 'N/A',
                     dep_file=g.file[j] if j>=0 else 'N/A',
                     dep_release_notify_at_us=(t.release_notify[j]-lo)/1000 if j>=0 else 'N/A',
                     wait_return_at_us=(t.wait_return[i]-lo)/1000 if waited[i] else 'N/A',
                     grant_at_us=(g.grant[i]-lo)/1000)
        event.update({key+'_us': x[i]/1000 if level >= minimum else 'N/A'
                      for key, (x, minimum) in parts.items()})
        event.update({'block_'+key+'_us': x[i]/1000 for key, x in blocks.items()})
        samples.append(event)
    return run, samples


def main(root, target):
    if target.exists():
        raise FileExistsError(target)
    records, samples, handoffs = [], [], []
    for folder in sorted((root / 'trials').iterdir()):
        path = folder / 'tail.csv.gz'
        if not path.is_file():
            path = folder / 'tail.csv'
        if not path.is_file():
            continue
        report = audit(folder, path, handoffs)
        if report:
            records.append(report[0])
            samples.extend(report[1])
    if not records:
        raise ValueError('找不到带探针的有效轮次')
    target.mkdir(parents=True)
    for filename, data, fields in (('runs.csv', records, list(records[0])),
                                   ('slow.csv', samples, SLOW), ('handoff.csv', handoffs, HANDOFF)):
        with (target / filename).open('x', newline='', encoding='utf-8-sig') as f:
            out = csv.DictWriter(f, fieldnames=fields)
            out.writeheader()
            out.writerows(data)
    print(f'{len(records)} 轮核对通过，{len(samples)} 个慢批次或交接，输出 {target}')


if __name__ == '__main__':
    main(Path(sys.argv[1]), Path(sys.argv[2]))
