"""将可核验的表格和图合并到 Excel。高频原始记录保留在有压缩的同目录 CSV。"""
from pathlib import Path
import csv
import json
import re
import sys
import os
import math
import hashlib
from zipfile import ZipFile, ZIP_DEFLATED
import xlsxwriter
import openpyxl
from PIL import Image
from tail_tables import read, js, ARM, save

# 中文标题给出单位；在每张表的备注中保留原始文件和英文键。
NAMES={
    'name':'轮次','phase':'组别','scope':'口径','description':'设置','arm':'方案','level':'探针级别',
    'rounds':'轮数','eligible':'合格数','attempts':'已运行','rate_pass':'速率通过','n':'样本数',
    'index':'第几轮','rate':'目标 (条/s)','seconds':'正式 (s)','verified':'读回 (条)',
    'all_ok':'速率通过','send_ok':'发送通过','strict_each_second':'逐秒均达标','written_s':'批写 (条/s)',
    'book_s':'更新 (条/s)','sent_s':'发送 (条/s)','recv_s':'接收 (条/s)','received_s':'接收 (条/s)',
    'added_s':'Add (条/s)','service_cpu':'进程 CPU %','writer_cpu':'Writer 前台 %','book_cpu':'Book CPU %',
    'writer_total_cpu':'Writer 合计 %','bg_cpu':'后台 CPU %','feed_cpu':'Feed CPU %',
    'bytes_event':'文件字节/条','peak_mib':'峰值 RSS MiB','over_1ms':'更新慢于 1ms (条)',
    'window_count':'分组总数','window_1pct':'慢行情至少 1% 的组数','window_50pct':'慢行情至少一半的组数',
    'second':'实际秒序号','ms':'计划起点 ms','sent':'发送条数','recv':'接收条数','book':'更新条数','added':'已接手条数','written':'批写条数',
    'record_block_ms':'Record 满累计 ms','feed_block_ms':'Feed 满累计 ms','record_blocks':'Record 满次数',
    'feed_blocks':'Feed 满次数','drain_pct':'等待交批占比 %','write_pct':'批写占时 %',
    'over_ms_pct':'更新慢于 1ms %','batches':'批次数','write_ge_1ms':'批写 ≥1 ms',
    'write_ge_5ms':'批写 ≥5 ms','write_ge_20ms':'批写 ≥20 ms','write_ge_100ms':'批写 ≥100 ms',
    'after_cut':'关窗后写完','post_cut':'关窗后更新','close_ms':'Close (ms)',
    'block_dep_write_us':'队满∩等位∩相应批写 μs','block_notify_wait_us':'队满∩已通知等返回 μs',
    'block_ready_gap_us':'队满∩后台取走前 μs','acquire_ge_1ms':'等位 ≥1ms',
    'notify_wait_ge_1ms':'通知后等候 ≥1ms','file':'文件','rows':'行数','batch0':'批号（0起）',
    'batch1':'批号（1起）','trigger':'提交原因','flags':'选中原因','band_ms':'区间 ms',
    'io_ge_half':'写调用占至少一半','cpu_lt_half':'CPU 不足一半','wall_us':'经过时长 μs',
    'cpu_us':'线程 CPU μs','io_us':'write 累计 μs','zstd_us':'ZSTD μs','other_us':'其余 μs',
    'io_max_us':'最长 write μs','cpu_mean_us':'均 CPU μs','io_mean_us':'均 write μs',
    'zstd_mean_us':'均 ZSTD μs','rest_mean_us':'均其他 μs','slow':'慢样本','matched':'已匹配',
    'medium':'介质','state_D':'D 状态样本','sampler_cpu':'采集 CPU %','missed':'漏采点',
    'copy_ms':'计时后导出 ms','wait_queue_ms':'Record 满累计 ms','worst_call_ms':'最长 write ms',
    'worst_ms':'最长批写 ms','write_us':'批写 μs','book_runq_pct':'Book 等调度≥1 ms 窗口 %',
    'sample_write_d':'批写 D 样本','sample_write_n':'批写采样数','sample_call_d':'调用 D 样本',
    'sample_call_n':'调用采样数','wchan':'内核等待点','slow_recv':'该段收取的慢行情数',
    'slow_overlap':'区间相交（勿求和）','write_cpu_ms':'批写线程 CPU ms','io_call_ms':'最长调用 ms',
    'io_call_start_ms':'调用开始 ms','time_ms':'批写开始 ms','runq_touching_ms':'附近等调度 ms',
    'case_batch':'慢批号（0起）','normal_batch':'正常批号（0起）','case_original_ns':'慢批原值 ns',
    'normal_original_ns':'正常批原值 ns','case_wall_ns':'慢批重写中位 ns','normal_wall_ns':'正常批重写中位 ns',
    'paired_wall_ratio':'同次重写时长比中位','case_max_ns':'慢批重写峰值 ns',
    'case_ge_1ms':'慢批重写 ≥1ms','normal_ge_1ms':'正常重写 ≥1ms',
    'clean_ge_1ms':'已排除等待的长间隔','clean_ge_1ms_ivcsw':'伴被动切换次数',
    'clean_ge_1ms_total_us':'长间隔合计 μs','clean_ge_1ms_off_lower_us':'未消耗 CPU 下限 μs',
    'off_lower_us':'未消耗 CPU 下限 μs','clean_us':'剔除后耗时 μs','raw_gap_us':'相邻处理间隔 μs',
    'off_sent':'发送偏离秒数','off_book':'更新偏离秒数','windows_off':'批写偏离秒数',
    'scheduled_book_p999_us':'计划到更新 P99.9 μs','send_book_p999_us':'发送到更新 P99.9 μs'}
NAMES.update({
    'off_us':'未运行 μs','preempt_us':'带抢占标记 μs','off_pct':'未运行 %','switched_pct':'未运行 %',
    'intervals':'调出段数','changed_cpu':'换核次数','from_cpu':'原 CPU','to_cpu':'恢复 CPU','preempt':'抢占标记',
    'max_off_us':'最长未运行 μs','begin_ms':'开始 ms','end_ms':'结束 ms','role':'线程',
    'completed':'完成条数','cycles_each':'Cycles / 条','instructions_each':'指令 / 条',
    'cpu_ns_each':'CPU ns / 条','branch_miss_pct':'分支预测失败 %','counter_pct':'最小计数覆盖 %',
    'enable_max_us':'计数开始误差上界 μs','disable_max_us':'计数结束误差上界 μs','thread':'线程','category':'统计视角',
    'pct':'百分比','symbol':'库 / 函数 / 类别','samples':'样本数','within_5ms':'启停误差 ≤5ms','mode':'方式',
    'timeouts':'定时交批数','mean_rows':'每批平均行数','oldest_mean_us':'首行均等待 μs','oldest_max_us':'首行最长等待 μs',
    'timeout_late_max_us':'最晚超时 μs','book_batch_p99_us':'更新至写完 P99 μs','book_batch_p999_us':'更新至写完 P99.9 μs',
    'longest_write_pct':'最长 write 重合占比 %','notified_pct':'通知后等待占比 %','pass_count':'合格轮数','label':'配置',
    'longest_write_ms':'所依赖批内最长 write 重合 ms','remaining_write_ms':'所依赖批其余写入 ms',
    'notified_ms':'已通知未返回 ms','other_wait_ms':'其他等位 ms','outside_wait_ms':'等位之外 ms',
    'after_cut':'关窗后写完','arm_order':'组内顺序','market_p999_us_min':'接收到更新 P99.9 最低 μs',
    'market_p999_us_max':'接收到更新 P99.9 最高 μs','record_block_ms_total':'队满累计 ms',
    'over_1ms_total':'慢于1ms 总条数','stat_ms':'采样时间 ms','wchan_n':'可读等待点次数','wchan_top':'最常见等待点',
    'state':'线程状态','in_io':'采样在调用内','sys_ms':'系统采样 ms','dirty_mib':'脏页 MiB','writeback_mib':'正在回写 MiB',
    'n':'正式测量条数','mask0_recovery':'未直接重叠 · 恢复期','mask0_other':'未直接重叠 · 其他',
    'no_overlap':'未直接重叠','record_overlap':'与队满有交集','threshold':'积压门槛 (条)',
    'consecutive_ms':'确认窗口 ms','slow_full':'队满期间接收','slow_recovery':'恢复期间接收','slow_other':'其他时段接收',
    'slow_left_unknown':'左边界不确定','slow_outside':'跨窗接收','full_ms':'队满 ms','recovery_ms':'恢复期 ms',
    'base':'默认','candidate':'候选','diff':'候选减默认','pct_change':'变化 %','metric':'指标',
    'io_ms':'写调用时间 ms','io_one_ms':'最长一次 write ms','io_max_ms':'最长 write ms','io_start_ms':'开始写入 ms',
    'files':'文件数','episodes':'堵塞段数','right_censored':'未恢复段数','wait_queue_ms':'队满累计 ms',
    'base_min':'默认最低','base_max':'默认最高','candidate_min':'候选最低','candidate_max':'候选最高'})
for pre,desc in [('market','接收到更新'),('writer','更新到 Add'),('write','单批写入'),('batch','更新到批写'),
                 ('drain','等待交批'),('post','交批到开写'),('late','发送晚点'),('send_book','发送到更新')]:
    for k,v in [('mean','均值'),('min','最低'),('p50','P50'),('p99','P99'),('p999','P99.9'),('p9999','P99.99'),('max','最大')]:
        NAMES[pre+'_'+k+'_us']=desc+' '+v+' μs'

def typed(v):
    if v is None or v=='':return None
    if v in ('True','False'):return '通过' if v=='True' else '未过'
    if re.fullmatch(r'-?[0-9]+',v):
        return int(v) if len(v.lstrip('-'))<=15 else v
    if re.fullmatch(r'-?(?:[0-9]*\.)?[0-9]+(?:[eE][+-]?[0-9]+)?',v):
        x=float(v)
        if math.isfinite(x):return x
    return v

def selected(data,cols):
    if not data:return []
    keys=data[0].keys()
    want=[k for k in cols.split() if k in keys] if cols else list(keys)
    return [{k:z[k] for k in want} for z in data]

def make(r):
    tables=r/'tables'
    root=r/'figures'
    wbpath=r/'Qbook-Writer.xlsx'
    trials=read(tables/'trials.csv')
    main=[x for x in trials if x['phase'] in ('long','repeat')]
    branch=read(tables/'branch.csv')
    attempts=r/'checks/incomplete/attempts.csv'
    counts=sum(int(x['verified']) for x in trials+branch)
    obs=sum(int(x['n']) for x in trials+branch)
    book=xlsxwriter.Workbook(wbpath,{'strings_to_formulas':False,'strings_to_urls':False,'constant_memory':True})
    book.set_properties({'title':'Qbook | Writer 尾延迟实验','author':'Qbook','comments':'只读回看真实服务、诊断与复写数据。'})
    def style(**kw):return book.add_format(dict(font_name='Microsoft YaHei',font_size=10,valign='vcenter',**kw))
    title=style(bold=True,font_color='white',bg_color='#123551',indent=1)
    info=style(font_color='#275367',bg_color='#E7F1F6',indent=1,text_wrap=True)
    heading=style(bold=True,font_color='white',bg_color='#006F69',align='center',text_wrap=True)
    accent=style(bold=True,font_color='#006C63',bg_color='#E4F4F1',indent=1,text_wrap=True)
    note=style(font_color='#1B3D52',indent=1,text_wrap=True)
    link=style(font_color='#135A88',bg_color='#F0F6FA',underline=True,indent=1)
    bad=style(font_color='#9C321B',bg_color='#FFE5D9',bold=True)
    passed=style(font_color='#105D4E',bg_color='#E6F5EF')
    fmts={}
    for alt in (0,1):
        for tag,fmt in [('str','General'),('int','#,##0'),('float','#,##0.000'),('precise','#,##0.000000')]:
            fmts[alt,tag]=style(font_color='#163952',bg_color='#F2F6F9' if alt else '#FFFFFF',num_format=fmt,indent=1)
    cover=book.add_worksheet('从这里看')
    cover.set_zoom(90);cover.hide_gridlines(2)
    cover.set_column(0,0,22);cover.set_column(1,8,15)
    cover.merge_range(0,0,0,8,'QBOOK    /    WRITER      后台停顿与行情尾延迟    ·    Release',title)
    cover.set_row(0,34);cover.set_tab_color('#123551')
    entries=[('这次检查了什么',f'完整服务 {len(trials)+len(branch)} 轮，其中主比较 {len(main)} 轮。正式样本共 {obs:,} 条。加上建簿、预热、保护窗口，共读回 {counts:,} 条。历史复盘和离线重写不计入。'),
        ('如何读图','先看图 01 里的六种实验方案。图 02 和图 10 追踪两次不同的写入停顿，图 14 单独核对线程何时离开 CPU。图 07、09 和 15 展示实际分支。'),
        ('测量起止','行情延迟从 Feed 收齐消息到 Book 完成更新。Writer Add 只表示记录被接手。批写在 WriteTable 返回时结束。没有测量物理落盘和断电保护时间。'),
        ('速率与正确性','每秒发送量与目标偏差不超过 1%，末秒发送迟到中位数相对首秒增加不超过 1 ms，各阶段整窗平均速率在目标 ±1% 内。另列逐秒全达标。速率未过的轮次仍读回校验，保留在异常分析中。'),
        ('样本和重复','P99.9 是每轮排好序后第 99.9% 位置的耗时。跨轮取中位数，不把几轮拼成一轮。行情按计划序号选取，批写按正式窗口内开写选取，队满时长只算窗口交集。'),
        ('分组','A–F 均为自旋和单个后台线程。A 优化订单编码和压缩，B 扩展至撤单及成交。C 换为计数式单批交接。D、E 改为两批、四批，含正在写的一批。F 再给三类记录加 10 ms 提交检查。'),
        ('独立分支','候选使用实际代码里的按列编码、单批异步、前台自旋，定时提交关闭。默认组关闭这三项。两组 Feed 使用 low_latency。主比较 A 到 F 属于独立实验副本。'),
        ('环境与限制','固定种子 42、100 个品种、同机 TCP。高负载为每秒 125 万条。线程 CPU 来自系统计时，未取得完整调度追踪。Perf 如有采集则在独立诊断页。100% 表示占用一个逻辑 CPU。'),
        ('异常口径','批写及等交批至少 1 ms、行情超过 1 ms 才标为异常。这是排查阈值。表中空白或 N/A 表示无样本或没有采集，不能当成零。时间相交不代表因果。'),
        ('证据','实际时序表的 batch0 从 0 起，历史表的 batch 和 batch1 从 1 起。每轮配置、每秒计数、每批时间戳和事件明细可在同目录 trials、branch、sched 复核。')]
    for i,(a,v) in enumerate(entries,1):
        cover.set_row(i,42);cover.write(i,0,a,accent);cover.merge_range(i,1,i,8,v,note)
    cover.set_row(11,28)
    cover.write(11,0,'直接跳到图表',accent)
    for j,(number,caption) in enumerate([('01','六组对照'),('02','积压过程'),('04','同批重写'),('10','写入等待'),
                                         ('14','调度停顿'),('07','分支对照'),('09','分支负载'),('15','慢行情')],1):
        if list(root.glob(number+'-*.png')):
            cover.write_url(11,j,"internal:'图 "+number+"'!A1",link,caption)
    toc=[]
    proof={}
    def tab(titletext,src,desc,fields='',data=None,color='#007B72'):
        if data is None and src.startswith('history/') and not (r/src).is_file(): return
        if data is None:data=read(r/src)
        if not data:return
        data=selected(data,fields)
        columns=list(data[0])
        sheet=book.add_worksheet(titletext)
        sheet.set_tab_color(color);sheet.hide_gridlines(2);sheet.set_zoom(82)
        sheet.set_landscape();sheet.fit_to_pages(1,0);sheet.repeat_rows(0,2)
        last=len(columns)-1
        width=max(3,min(8,last))
        sheet.merge_range(0,0,0,width,titletext+'     /     '+str(len(data))+' 行     ·     '+src,title)
        sheet.write_url(0,width+1,"internal:'从这里看'!A1",link,'返回目录')
        sheet.set_row(0,27)
        sheet.merge_range(1,0,1,width,desc,info);sheet.set_row(1,35)
        sheet.set_row(2,36)
        for j,k in enumerate(columns):
            lab=NAMES.get(k,k)
            wide=max(len(lab)+3,sum(1 if ord(c)<128 else 2 for c in lab)+2)
            w=68 if k=='symbol' else 40 if k in ('name','label','a','b','wchan','reason','action','flags','wchan_counts') else (33 if k=='description' else max(16,min(wide,30)))
            if k in ('names','binary_sha'): w=68
            sheet.set_column(j,j,w)
            sheet.write(2,j,lab,heading)
            sheet.write_comment(2,j,k)
        sheet.autofilter(2,0,2+len(data),last)
        sheet.freeze_panes(3,min(2,last))
        for i,z in enumerate(data):
            for j,k in enumerate(columns):
                raw=z[k]
                if raw=='' or raw is None: continue
                v=typed(raw)
                tag='int' if type(v)==int else ('precise' if abs(v)<1 else 'float') if type(v)==float else 'str'
                if raw in ('True','False'):
                    approved=k in ('rate_pass','send_ok','all_ok','strict_each_second','both_ok','written_ok')
                    if not approved:v='是' if raw=='True' else '否'
                    fmt=(passed if raw=='True' else bad) if approved else fmts[i%2,tag]
                else:fmt=fmts[i%2,tag]
                sheet.write(i+3,j,v,fmt)
        proof[titletext]=(src,len(data),columns,data[0],data[-1])
        toc.append((titletext,desc))
    fields='arm description rounds rate_pass write_mean_us write_p99_us writer_p99_us market_p999_us market_p999_us_min market_p999_us_max over_1ms_total record_block_ms_total writer_total_cpu service_cpu bytes_event'
    tab('交接与编码','tables/arms.csv','各方案原定轮次的中位数，包含速率未过的异常证据。带 total 的字段为各次之和。对比达标结果请看下一页。',fields)
    tab('速率合格对照','tables/qualified.csv','原定合格、含补测和逐秒全达标（含补测）分别计算，按实际轮次取中位数。少量试验不足以证明更稳定。',
        'arm scope eligible attempts write_mean_us drain_pct writer_p99_us writer_p999_us market_p99_us market_p999_us market_p9999_us batch_p999_us record_block_ms over_1ms writer_total_cpu service_cpu bytes_event names')
    tab('逐轮结果','tables/trials.csv','读回成功和速率筛查是两件事。1 ms 为诊断阈值，计时单位为微秒。详细原始字段在 CSV 中。',
        'name arm scope index seconds level verified send_ok all_ok strict_each_second sent_s book_s added_s written_s off_sent off_book windows_off market_min_us market_mean_us market_p50_us market_p99_us market_p999_us market_p9999_us market_max_us over_1ms writer_p50_us writer_p99_us writer_p999_us batch_p999_us send_book_p999_us scheduled_book_p999_us record_block_ms feed_block_ms drain_pct drain_p99_us write_mean_us write_p99_us write_max_us cpu_mean_us zstd_mean_us io_mean_us rest_mean_us write_ge_1ms write_ge_5ms write_ge_20ms notify_wait_ge_1ms block_dep_write_us block_notify_wait_us writer_total_cpu service_cpu bytes_event close_ms')
    if (tables/'branch_effect.csv').exists():
        tab('默认与候选','tables/branch_effect.csv','只看每秒 80 万档同编号、双方都达标的轮次。对每列取中位数。变化为负代表下降，单位均标在指标中。')
    tab('分支试验','tables/branch.csv','base 为默认 Writer，candidate 为候选。最初 125 万档的 15 秒试跑缺逐秒速率与计划时刻统计。CPU 代价比较整个服务，writer_cpu 仅含前台。',
        'name arm rate seconds index verified send_ok all_ok sent_s recv_s book_s added_s written_s over_1ms over_ms_pct window_count window_1pct window_50pct post_cut market_min_us market_mean_us market_p50_us market_p99_us market_p999_us writer_p50_us writer_p99_us writer_p999_us batch_p999_us send_book_p999_us scheduled_book_p999_us service_cpu writer_cpu bytes_event close_ms')
    tab('分支逐秒','tables/branch_seconds.csv','按真实发送、接收、更新、接手、批写完成时刻分组。同一秒各阶段对应的行情可能不同。两轮早期试跑没有记录本表。')
    tab('分支慢行情','tables/branch_windows.csv','按计划发送的序号每 100 ms 分组，含关窗后完成的记录。慢行情指接收到更新超过 1 ms。与逐秒实际时刻分组口径不同。')
    if (tables/'branch_prefix.csv').exists():
        tab('迟发前复查','tables/branch_prefix.csv','只看原定四轮，截到任何一轮发送量首次偏离目标 1% 以前的完整秒。每秒计数相近仍可能在秒内不均匀。此项事后核查不替代 60 秒速率筛查。')
    tab('定时交批','tables/files.csv','按目标序号选中正式时段的订单、成交和撤单。timeouts 表示未满 1,024 行但触发定时交批的次数。老记录的等待不受 10 ms 硬上限保证。',
        'name label file n rows batches timeouts mean_rows oldest_mean_us oldest_max_us timeout_late_max_us book_batch_p99_us book_batch_p999_us write_mean_us write_p99_us')
    tab('普通文件与内存','tables/storage.csv','同一程序交错运行。内存文件关闭后才复制至普通文件。state_D 为最长批写期间观察到的 D 状态次数。')
    tab('阶段分解','tables/bands.csv','只看主比较。每批耗时按左闭右开区间分组。控制批与异常批同轮、同文件、同行数、同触发方式。CPU 时间与各阶段重叠。')
    tab('异常批与邻近批','tables/matched.csv','批号从零起。每个慢写匹配最接近的同条件正常批。单次 write 只保留最大值及其时间。未匹配的比较字段留空。')
    tab('队满时间轴','cases/timeline.csv','每轮最长一次 Record 满。slow_recv 按接收时间互斥计数。slow_overlap 是交集，多个时间段可能包含同一笔。')
    tab('队满逐毫秒','cases/ms.csv','ms 是距正式开始的毫秒数。pre_book 和 pre_add 含线程手中的记录，不等同于实际队列长度。')
    tab('慢行情','event_audit/runs.csv','每行对应一次实测。重合数可重复，不能相加。no_overlap 表示与两次队列重试、快照和慢 Apply 都没有相交。')
    if (tables/'backpressure.csv').exists():
        tab('队满归类','tables/backpressure.csv','按所有原定、原定达标和各自补测达标三个口径，分别加总。最长一次 write 与通知后的等待均以 Record 队满重试时间为分母。')
    tab('队满期间','tables/trials.csv','每轮 Record 队满累计时长拆成五个不重叠部分。只在等待所依赖批次时计入其写入；每批仅知道最长一次 write 的准确区间。数据均为毫秒。',
        'name arm all_ok record_block_ms longest_write_ms remaining_write_ms notified_ms other_wait_ms outside_wait_ms',
        data=[x for x in trials if int(x['level'])>=2])
    if (r/'recovery/runs.csv').exists():
        tab('队满之后','recovery/runs.csv','按接收时刻互斥分类。恢复期含重试间隙、确认窗口。未直接重叠表示未与任一队满重试、快照或 50 微秒以上 Apply 直接相交。')
        tab('恢复期明细','recovery/episodes.csv','各个独立时段的起止点相对于正式开始。right_censored 表示窗口结束还未确认恢复。')
        tab('恢复判据','recovery/sensitivity.csv','变换积压阈值与确认时长，检查对恢复期统计的影响。正式口径为 128 条和连续 5 ms。')
    tab('交批与通知','probe_audit/runs.csv','逐批记录等位到返回，通知延迟仅计实际 wait 中发生的交集。block 各列有包含关系，不能相加。')
    tab('Book 诊断','bookdiag/runs.csv','仅用于定位。每 128 条和长间隔额外取样，从接收后开始，剔除快照、Record 满重试后，再扣掉整个采样段 CPU 时间得到下限。')
    tab('Book 明细','bookdiag/events.csv','每段长间隔按精确序号与接收时间关联。切换次数属于采样区间，不能给某一行代码定责。')
    if (tables/'switch_roles.csv').exists():
        tab('Perf 调出统计','tables/switch_roles.csv','只在两轮 60 秒 Book 诊断中用 PERF_RECORD_SWITCH 对齐 TID 调出和恢复。休眠和等待工作也会被调出，不能把全部离开时间当作异常。')
        for page,titletext,note_text in [('events','Book 调出交集','只列剔除 Record 满、快照后仍长于或等于 50 μs 的 Book 间隔，off_us 是与实际离开 CPU 的交集。'),
            ('calls','Writer 调出交集','超过 1 ms 的批写或完成通知后的 wait，记录其间有多久没有运行。没有精确唤醒时刻，不能拆分主动阻塞与等待调度。'),
            ('intervals','调出区间','正式窗口里至少 1 ms 没在 CPU 上运行的时间段。preempt 为 1 表示内核记录了抢占标记。')]:
            src='tables/switch_'+page+'.csv'
            if (r/src).exists():tab(titletext,src,note_text)
    tab('线程调度','tables/scheduling.csv','每 10 ms 分窗。runq 表示 CPU 运行队列等候计数。它可能延后入账。Record 未满的窗口也可能在消化之前的积压。')
    tab('内核等待','tables/kernel.csv','只列存储对照组的慢写。N/A 表示没有取到内核等待点。设备与主机计数覆盖前后两次采样，不能作为单个调用的独占 I/O 数据。')
    if (r/'wait/summary.csv').exists():
        tab('长写入','wait/long_writes.csv','每轮最长的 write，以及至少 1 ms 或取得内核等待点的调用。all_bytes 是该批所有调用总字节数。')
        tab('等待点明细','wait/focus_wait.csv','图 10 的原始采样。D 代表不可中断等待，in_io 为 1 表示采样落在最长一次 write 内。')
        tab('系统回写','wait/focus_system.csv','系统全局状态，只用来对齐时间。回写量不是这一个文件写入的字节数。')
        tab('设备对照','wait/device_counterexamples.csv','所见设备写入量最高的几个时间窗。max_write_ms 只计算与该窗口相交的各批最长一次调用。全机计数包括无关写入。')
    tab('观测成本','tables/trials.csv','F 方案的分项探针使用级别 2。0 表示不加本次分项探针，仍有常规实验计时。深度和 Book 的额外探针另算。单轮差异包含环境波动。',
        'name scope arm level seconds all_ok write_mean_us cpu_mean_us service_cpu writer_total_cpu market_p99_us market_p999_us writer_p99_us writer_p999_us over_1ms',
        data=[v for v in trials if v['phase'] in ('bare','sample','probe1','probe2','probe3','deep','bookdiag','smoke')])
    if (tables/'perf.csv').exists():
        tab('Perf 线程计数','tables/perf.csv','单独 15 秒诊断。用正式窗口内各线程实际处理条数作分母，后台按批写完的行情条数折算。启停误差另列。通用 cache-misses 与物理 L3 结论为 N/A。')
    if (tables/'perf_hotspots.csv').exists():
        tab('Perf 函数','tables/perf_hotspots.csv','只采集后台线程用户态 cycles。叶函数与所属库是同一批样本的两种视角。inclusive_and_leaf 包含相互重叠的调用路径。CPU 采样比例不能解释停顿时间。')
    tab('深度诊断','deep/runs.csv','深度探针另跑，仅用于定位。列准备还包含统计及分配等操作。pool 指整个进程的 Arrow 默认内存池，不能单独归因给后台线程。')
    tab('离线重写','tables/replay.csv','memory 是独立内存流，file 是普通文件。每对各 100 次。initial_slow 为否的代表批不计入慢批结论。')
    tab('历史复核','history/runs.csv','只读复查旧运行，历史数据没有逐批 CPU 或 write 细分。cohort 独立于本轮。')
    tab('历史异常','history/batches.csv','历史批号从 1 开始，包括建簿、预热批次。flags 标出入选原因，跨窗样本在 selected 列标识。')
    if attempts.is_file():tab('运行中断','checks/incomplete/attempts.csv','未完成的尝试独立存档，不能参与汇总。',color='#B74F35')
    images=sorted(root.glob('*.png'))
    figures={'01':'方案对照','02':'写入停顿','03':'Book 停顿','04':'同批重写','05':'存储对照','06':'批写阶段','07':'分支同负载比较','08':'Book 线程 CPU','09':'分支高负载','10':'内核等待证据','11':'积压恢复','12':'Record 队满','13':'Perf 计算开销','14':'实际离开 CPU 的时长','15':'分支慢行情分布'}
    for image in images:
        name='图 '+image.name[:2]
        sh=book.add_worksheet(name)
        sh.set_tab_color('#366899');sh.hide_gridlines(2);sh.set_zoom(85)
        sh.set_column(0,0,32)
        with Image.open(image) as img:
            dpi=img.info.get('dpi',(96,96))[0]
            scale=1390*float(dpi)/(img.width*96)
        sh.insert_image('A2',str(image),dict(x_scale=scale,y_scale=scale,description=image.stem))
        sh.write_url('A1',"internal:'从这里看'!A1",link,'返回目录')
        toc.append((name,figures.get(image.name[:2],image.stem)+'    ·    '+image.name))
    cover.merge_range(12,0,12,8,'点击工作表名称跳转。表头批注保留 CSV 英文字段。',title)
    toc.sort(key=lambda pair: not pair[0].startswith('图 '))
    for i,(name,text) in enumerate(toc,13):
        cover.write_url(i,0,"internal:'"+name+"'!A1",link,name)
        cover.merge_range(i,1,i,8,text,info);cover.set_row(i,31)
    book.close()
    wb=openpyxl.load_workbook(wbpath,read_only=True)
    checks=[]
    assert len(wb.sheetnames)==1+len(toc)
    for name,(source,n,fields,a,b) in proof.items():
        ws=wb[name]
        assert ws.max_row==n+3,(name,n,ws.max_row)
        buffer=ws.iter_rows(min_row=4,max_col=len(fields),values_only=True)
        first=next(buffer)
        last=first
        for last in buffer: pass
        for actual,expected in [(first,a),(last,b)]:
            for value,key in zip(actual,fields):
                if expected[key] in ('True','False'):
                    assert value in ('通过','未过','是','否')
                    continue
                x=typed(expected[key])
                assert (math.isclose(value,x,rel_tol=1e-12,abs_tol=1e-10) if type(x) in (int,float)
                        else x==value),(name,key,x,value)
        checks.append(dict(sheet=name,source=source,rows=n,columns=len(fields),readback='OK'))
    wb.close()
    with ZipFile(wbpath) as z:
        assert z.testzip() is None
        assert len([f for f in z.namelist() if f.startswith('xl/media/')])==len(images)
    save(r/'checks/workbook.csv',checks)
    print('xlsx',len(toc)+1,'sheets',len(images),'charts',wbpath.stat().st_size)

if __name__=='__main__':
    make(Path(sys.argv[1]).resolve())
