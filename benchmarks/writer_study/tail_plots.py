"""只从逐轮归档和审计表重画静态科学图，生成的 PNG 可在 VS Code 直接查看。"""
from pathlib import Path
import csv
import gzip
import json
import statistics as st
import os
import sys
from collections import defaultdict
import matplotlib
matplotlib.use("Agg")
from matplotlib import font_manager
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter
import numpy as np
from PIL import Image
from tail_tables import read, index, ARM

FONT=Path(os.environ['QW_FONT'])
font_manager.fontManager.addfont(str(FONT))
ink='#112d47'
text='#395368'
gray='#5d7282'
grid='#d8e3e9'
blue='#1c609b'
teal='#007b72'
green='#318455'
red='#be452c'
orange='#d77d22'
violet='#795998'
paper='#f6f8fa'
plt.rcParams.update({'font.family':font_manager.FontProperties(fname=str(FONT)).get_name(),
    'font.size':12,'axes.edgecolor':grid,'axes.titlelocation':'left','axes.titlecolor':ink,
    'axes.labelcolor':text,'xtick.color':text,'ytick.color':text,'xtick.major.size':0,
    'ytick.major.size':0,'text.color':ink,'axes.spines.top':False,'axes.spines.right':False,
    'axes.unicode_minus':False,'axes.spines.left':False,'axes.spines.bottom':False,
    'axes.axisbelow':True,'figure.facecolor':paper})
FNAME={'orders':'订单','cancels':'撤单','trades':'成交','books':'快照'}
colors=[blue,teal,violet]
def f(x,k): return float(x[k])
def label(x): return f"{x:,.0f}" if x>=1000 else f"{x:.1f}" if x>=100 else f"{x:.2f}"
def fig(n,title,sub,h=9):
    frame=plt.figure(figsize=(16,h),dpi=120)
    frame.text(.05,.949,f'QBOOK    /    WRITER    +    TAIL LATENCY                                      {n:02d}',color=teal,size=11,weight='bold')
    frame.text(.05,.890,title,size=24,weight='bold')
    frame.text(.05,.839,sub,color=text,size=13)
    return frame

def save(frame,out,name,notes):
    frame.text(.05,.046,notes,va='center',size=11,color=text,linespacing=1.55)
    frame.savefig(out/(name+'.png'),dpi=145,facecolor=paper)
    plt.close(frame)
    with Image.open(out/(name+'.png')) as pic:
        assert pic.width>=1800 and pic.height>=1050
        pic.verify()

def frameaxis(frame,box,axis='x'):
    a=frame.add_axes(box)
    a.grid(axis=axis,linewidth=.8,color=grid)
    a.tick_params(axis='both',pad=9,labelsize=11)
    return a

def matrix(r,out):
    data=read(r/'tables/trials.csv')
    runs=[x for x in data if x['phase'] in ('long','repeat')]
    byarm=defaultdict(list)
    for x in runs:byarm[x['arm']].append(x)
    arms=sorted(byarm)
    notes='每个点代表一轮，数字是各轮中位数，含速率未过。× 标出发送或吞吐未达标的轮次，仍保留原值。右侧两图用对数刻度。'
    fr=fig(1,'一批写得更快，订单簿更新也会更稳吗？',
           f'目标 125 万条/秒  ·  每轮 60 秒  ·  全部 {len(runs)} 轮  ·  同一行对比三个时间段，越靠左耗时越短。')
    axes=[]
    for j,(key,head) in enumerate([('write_mean_us','后台单批平均  /  μs'),
                     ('writer_p99_us','Book 更新到 Add 的 P99  /  μs'),
                     ('market_p999_us','Feed 收到 → Book 更新 P99.9  /  μs')]):
        a=frameaxis(fr,[.219+.263*j,.185,.211,.545])
        axes.append(a)
        a.set_title(head,pad=17,size=13,weight='bold')
        a.set_ylim(len(arms)-.5,-.5)
        a.set_yticks(range(len(arms)),[f'{k}   {ARM[k]}' for k in arms] if not j else ['']*len(arms))
        vals=[f(x,key) for x in runs]
        if j:
            a.set_xscale('log')
            a.set_xlim(min(vals)/1.55,max(vals)*1.6)
            a.set_xticks([t for t in [.1,1,3,10,30,100,300,1000,3000,10000,30000,100000] if min(vals)/1.55<=t<=max(vals)*1.6 and (max(vals)/min(vals)<140 or t in [1,10,100,1000,10000,100000])])
            a.xaxis.set_major_formatter(FuncFormatter(lambda x,pos:f'{x:g}'))
            a.minorticks_off()
        else:
            pad=max(20,(max(vals)-min(vals))*.16)
            a.set_xlim(min(vals)-pad,max(vals)+pad)
        for i,k in enumerate(arms):
            if i%2==0:a.axhspan(i-.5,i+.5,color='#eaf1f6',zorder=-2)
            xs=sorted(byarm[k],key=lambda x:int(x['index']))
            yy=np.linspace(-.145,.145,len(xs)) if len(xs)>1 else [0]
            xx=[f(x,key) for x in xs]
            a.hlines(i,min(xx),max(xx),lw=1.8,color='#97a9bb',zorder=1)
            for x,v,y in zip(xs,xx,yy):
                ok=x['all_ok']=='True'
                a.scatter(v,i+y,s=50,color=colors[(int(x['index'])-1)%3] if ok else red,
                          marker='o' if ok else 'x',linewidth=1.9 if not ok else 0,zorder=4)
            a.text(1.025,i,label(st.median(xx)),transform=a.get_yaxis_transform(),ha='left',
                   va='center',size=10.8,color=ink,weight='bold')
    fr.text(.22,.115,'●   第一轮',color=blue)
    fr.text(.322,.115,'●   第二轮',color=teal)
    fr.text(.425,.115,'●   第三轮',color=violet)
    fr.text(.535,.115,'×   速率筛查未通过',color=red)
    fr.text(.73,.115,'额度含正在写的一批，每批最多 1,024 条',color=gray,size=11)
    save(fr,out,'01-matrix',notes)

def episode(r,out):
    summary=index(r/'cases/runs.csv')
    batches=read(r/'cases/batches.csv')
    cohort=[]
    for x in batches:
        case=summary[x['name']]
        if x['name'].startswith(('long-','repeat-')) and case['all_ok']=='True' and case['peak_wait_batch'] and case['feed_start_ms'] and case['peak_overlap_batch']==x['batch'] and x['io_max_ms']:
            cohort.append(x)
    if not cohort: return
    x=next((v for v in cohort if v['name']=='long-1250000-1-E_4_OCT_10' and v['batch']=='70129'),None)
    if x is None: x=max(cohort,key=lambda v:f(v,'io_max_ms'))
    name=x['name']; y=summary[name]
    arm=y['arm']+name.split('-')[2]
    w=next(v for v in batches if v['name']==name and v['batch']==y['peak_wait_batch'])
    t=f(x,'write_start_ms')
    intervals=[('后台执行 write()',x,'io_start_ms','io_end_ms',red),
               ('Writer 等待交批',w,'request_ms','grant_ms',orange),
               ('Record Queue 满',y,'record_start_ms','record_end_ms',teal),
               ('Feed Queue 满',y,'feed_start_ms','feed_end_ms',blue)]
    rows=[z for z in read(r/'cases/ms.csv') if z['name']==name]
    name_cn=FNAME.get(x['file'],x['file'])
    fr=fig(2,f'一批{name_cn}写入花了 {f(x,"write_ms"):.1f} ms，积压怎样传回 Feed？',
           f'{arm}  ·  批号 {x["batch"]}（从 0 计）  ·  正式计时第 {t/1000:.3f} 秒开始写  ·  整批占用 CPU {f(x,"write_cpu_ms"):.3f} ms。')
    a=frameaxis(fr,[.173,.533,.768,.221])
    b=frameaxis(fr,[.173,.177,.768,.241],'both')
    for j, (tag,row,begin,end,c) in enumerate(intervals):
        l=f(row,begin)-t; u=f(row,end)-t
        a.barh(j,u-l,left=l,color=c,height=.56)
        a.text(u+3,j,f'{u-l:.3f} ms',va='center',color=c,weight='bold',size=12)
    a.set_yticks(range(4),[x[0] for x in intervals])
    a.set_ylim(3.55,-.55)
    hi=max(f(y,'feed_end_ms')-t+42,float(rows[-1]['ms'])-t+1)
    lo=min(-10,float(rows[0]['ms'])-t)
    for q in (a,b):
        q.set_xlim(lo,hi)
        q.axvline(0,color=gray,lw=1,ls='--')
        q.axvspan(f(y,'feed_start_ms')-t,f(y,'feed_end_ms')-t,color=blue,alpha=.075)
    a.tick_params(labelbottom=False)
    times=[f(z,'ms')+1-t for z in rows]
    # 两条线可能叠在一起，虚线使重合可见。
    b.plot(times,[int(z['pre_add']) for z in rows],label='已更新，未完成 Writer Add',color=teal,lw=3)
    b.plot(times,[int(z['pre_book']) for z in rows],label='已接收，未完成 Book 更新',color=blue,lw=2,ls=(0,(3,2)))
    b.legend(frameon=False,loc='lower left',bbox_to_anchor=(0,1.005),ncol=2,fontsize=11)
    b.set_ylim(bottom=-500,top=19700)
    b.set_yticks([0,8000,16384],['0','8,000','16,384'])
    b.set_ylabel('每毫秒末的未完成数  /  条')
    b.set_xlabel('相对这批开始写入的时间  /  ms',labelpad=6)
    if y['recovery_ms']:
        h=f(y,'recovery_ms')-t
        b.axvline(h,color=red,ls='--')
        b.text(h-3,18200,f"队列松开后约 {f(y,'recovery_after_record_ms'):.1f} ms 恢复",ha='right',va='center',size=11,color=red)
    save(fr,out,'02-stall','上图的时间条互相重叠，不能相加。下图包含线程手里正在处理的记录。恢复指两项未完成数连续 5 个毫秒末均少于 128 条。\nwrite() 返回表示操作系统接收写入请求，图中没有测量数据何时真正落到物理盘。')

def selection(r,out):
    chosen='long-1250000-1-V9_0_none_0'
    records=read(r/'trials'/chosen/'actual_ms.csv.gz')
    best=last=0
    for i,v in enumerate(records):
        if int(v['updated'])>0:
            last=i+1
        elif i+1-last>best and int(v['pre_add'])<128:
            a,b=last,i+1
            best=b-a
    if best<2: return
    m=index(r/'tables/trials.csv')[chosen]
    data=records[max(0,a-24):b+18]
    n=sum(int(v['received']) for v in records[a:b])
    t=np.array([int(w['ms']) for w in data])
    fr=fig(3,f'另一段停顿，Book 连续 {best} 毫秒没有更新',
           f'A1  ·  这段时间接收了 {n:,} 条，更新了 0 条。全轮 Record Queue 满重试累计 {f(m,"record_block_ms"):.3f} ms。')
    top=frameaxis(fr,[.136,.498,.805,.238],'y')
    bot=frameaxis(fr,[.136,.159,.805,.225],'y')
    for ax in (top,bot):
        ax.axvspan(a,b,color=orange,alpha=.19,zorder=0)
        ax.set_xlim(t.min(),t.max()+1)
        ax.yaxis.set_major_formatter(FuncFormatter(lambda v,p:f'{v:,.0f}'))
        ax.xaxis.set_major_formatter(FuncFormatter(lambda v,p:f'{v:.0f}'))
    top.bar(t+.25,[int(w['received']) for w in data],width=.45,color=teal,label='Feed 接收')
    top.bar(t+.72,[int(w['updated']) for w in data],width=.45,color=blue,label='Book 更新')
    top.text((a+b)/2,.88,'更新停顿',va='center',ha='center',size=11,color=red,transform=top.get_xaxis_transform())
    top.set_ylim(0,max(max(int(z[k]) for z in data) for k in ('updated','received'))*1.21)
    top.set_ylabel('每毫秒处理数  /  条')
    bot.plot(t+1,[int(w['pre_book']) for w in data],color=blue,lw=2.3,marker='o',ms=4,label='已接收，未更新')
    bot.plot(t+1,[int(w['pre_add']) for w in data],color=teal,lw=2,marker='o',ms=4,label='已更新，未 Add')
    bot.set_xlabel('正式开始后的时间  /  ms')
    bot.set_ylim(-50,max(max(int(z[k]) for z in data) for k in ('pre_book','pre_add'))*1.13)
    bot.set_ylabel('每毫秒末的未完成数  /  条')
    for ax in (top,bot):
        ax.legend(loc='lower left',bbox_to_anchor=(0,1.01),frameon=False,ncol=2,fontsize=11)
    save(fr,out,'03-book','按真实接收与完成时间归入毫秒窗口。橙色区域从第 '+str(a)+' 毫秒开始，到第 '+str(b)+' 毫秒为止（不含）。\n这段现象能排查当时有没有下游队满。要区分线程被调走、计算变慢等原因，还需要同时看线程调度记录。')

def playback(r,out):
    rows=[x for x in read(r/'tables/replay.csv') if x['initial_slow']=='True' and x['phase'] in ('long','repeat')]
    disk=[x for x in rows if x['medium']=='file']
    if not disk: return
    case=next((x for x in disk if x['name']=='long-1250000-1-E_4_OCT_10' and x['case_batch']=='70129'),max(disk,key=lambda x:f(x,'case_original_ns')))
    mem=next(x for x in rows if x['medium']=='memory' and x['name']==case['name'] and x['pair']==case['pair'])
    fr=fig(4,'拿同一批行情再写 100 次，它还会这么慢吗？',
        f'主比较抽到 {len(disk)} 对原写入至少 1 ms 的样本。每对匹配同一轮、同一文件类型、行数和提交方式相同的正常批。')
    a=frameaxis(fr,[.09,.223,.397,.48],'both')
    for med,c,lab in [('file',blue,'普通文件'),('memory',teal,'内存流')]:
        g=[v for v in rows if v['medium']==med]
        a.scatter([f(z,'case_original_ns')/1e6 for z in g],[f(z,'case_wall_ns')/1e6 for z in g],s=19,label=lab,alpha=.63,color=c,linewidth=0)
    a.set_xscale('log'); a.set_yscale('log')
    a.minorticks_off()
    low=min(f(z,'case_wall_ns')/1e6 for z in rows)
    a.set_ylim(bottom=min(.09,low*.70),top=max(1.9,max(f(z,'case_wall_ns')/1e6 for z in rows)*1.3))
    a.set_xlim(.85,max(2,max(f(z,'case_original_ns')/1e6 for z in rows)*1.35))
    for ax in (a.xaxis,a.yaxis):ax.set_major_formatter(FuncFormatter(lambda v,p:f'{v:g}'))
    a.axhline(1,color=red,ls='--',lw=1)
    a.set_ylabel('重写 100 次的中位数  /  ms')
    a.set_xlabel('在线服务中第一次写入的耗时  /  ms')
    a.set_title('全部入选慢批  ·  双对数坐标',pad=20,size=14,weight='bold')
    a.legend(frameon=False,loc='lower left',ncol=2,fontsize=10)
    a.text(.99,1.025,'1 ms 观察线',ha='right',va='bottom',color=red,transform=a.get_yaxis_transform(),size=10)
    b=frameaxis(fr,[.61,.223,.32,.48])
    b.set_title(f'取一对{FNAME.get(case["file"],"")}对照  ·  批号 {case["case_batch"]} 和 {case["normal_batch"]}',pad=20,size=14,weight='bold')
    b.set_yticks([0,1,2],['在线原值','普通文件','内存流'])
    b.set_ylim(2.52,-.55)
    b.set_xscale('log')
    xs=[f(item,role+k)/1e6 for item,k in ((case,'_original_ns'),(case,'_wall_ns'),(mem,'_wall_ns')) for role in ('case','normal')]
    b.set_xlim(min(.08,min(xs)*.7),max(max(xs)*5,8)); b.minorticks_off()
    b.xaxis.set_major_formatter(FuncFormatter(lambda v,p:f'{v:g}'))
    for j,(role,lab,c) in enumerate([('case','原来写得慢的批次',red),('normal','邻近正常批次',blue)]):
        vals=[f(case,role+'_original_ns')/1e6,f(case,role+'_wall_ns')/1e6,f(mem,role+'_wall_ns')/1e6]
        yy=np.array([0,1,2])+(-.125 if j==0 else .125)
        b.scatter(vals,yy,s=70,color=c,label=lab,zorder=3)
        for x,y in zip(vals,yy):
            b.annotate(f'{x:.3f}',(x,y),xytext=(9,0),textcoords='offset points',va='center',size=11,color=c,weight='bold')
    b.set_xlabel('耗时  /  ms  ·  对数刻度')
    b.legend(frameon=False,ncol=2,loc='upper left',bbox_to_anchor=(-.04,-.16),fontsize=10)
    save(fr,out,'04-replay','回放使用原始批内数据，交替先写正常批和异常批。计时覆盖 WriteTable，不含文件打开、关闭和读回。\n回放排除了在线负载和原先的线程竞争。慢批取各类中最慢的代表，不用它推算全体行情的异常概率。')

def device_chart(r,out):
    rows=read(r/'tables/storage.csv')
    names=[('普通文件 ' if d['medium']=='disk' else '内存文件 ')+d['i']+('   ×' if d['rate_pass']!='True' else '') for d in rows]
    fr=fig(5,'换成内存文件以后，长时间的写入停顿还在吗？',
           'F 配置  ·  同一套程序、每轮 60 秒。内存组在服务结束后复制到普通文件，单独读回核对，复制时间不计入测量。')
    for j,(key,title) in enumerate([('worst_ms','最慢一批 / ms'),('worst_call_ms','最慢一次 write() / ms'),
                                   ('wait_queue_ms','Record 队满累计 / ms'),('market_p999_us','接收到更新 P99.9 / ms')]):
        ax=frameaxis(fr,[.141+.221*j,.219,.172,.483])
        xx=[float(x[key])/(1000 if key=='market_p999_us' else 1) for x in rows]
        ax.set_title(title,pad=19,size=12.5,weight='bold')
        ax.set_ylim(len(rows)-.5,-.5)
        ax.set_yticks(range(len(rows)),names if not j else ['']*len(rows))
        if not j:
            for t,z in zip(ax.get_yticklabels(),rows):
                if z['rate_pass']!='True':t.set_color(red)
        ax.set_xlim(0,max(xx)*1.38+.01)
        for i,(v,d) in enumerate(zip(xx,rows)):
            c=blue if d['medium']=='disk' else teal
            ax.barh(i,v,height=.49,color=c)
            ax.annotate(f'{v:.3f}',(v,i),xytext=(5,0),textcoords='offset points',va='center',size=10.5,color=ink)
    fr.text(.141,.126,'■   普通文件',color=blue)
    fr.text(.297,.126,'■   内存文件',color=teal)
    fr.text(.452,.126,'×   速率筛查未过，保留作异常分析',color=red)
    save(fr,out,'05-storage','各图横轴尺度不同，读数均为毫秒。各轮最慢一批和最慢一次调用可能来自不同记录。内存组仍会经过系统调用和内核内存管理。\n普通文件可能受到系统写回、文件系统或设备等待影响。单凭这组对照还无法归因到物理硬盘。')

def composition(r,out):
    d=read(r/'tables/bands.csv')
    fr=fig(6,'耗时较长的批次，时间都花在哪里？',
           '按每批 WriteTable 持续时间分组，主比较的异常轮也保留。左图分解真实经过的时间，右图看后台线程实际拿到了多少 CPU。')
    a=frameaxis(fr,[.205,.237,.375,.48])
    b=frameaxis(fr,[.714,.237,.193,.48])
    bars=['io_us','zstd_us','other_us']
    for ax in (a,b):
        ax.set_ylim(len(d)-.5,-.5)
        ax.set_xlim(0,100)
        ax.set_xticks([0,25,50,75,100],['0','25%','50%','75%','100%'])
    a.set_yticks(range(len(d)),[v['band_ms']+' ms   ·   '+f"{int(v['slow']):,} 批" for v in d])
    b.set_yticks([])
    a.set_title('时间分布  ·  右侧为该组平均耗时',pad=20,size=14)
    b.set_title('线程 CPU 时间 / 经过时间',pad=20,size=14)
    for i,z in enumerate(d):
        total=f(z,'wall_us')
        left=0
        for key,c in zip(bars,(red,blue,teal)):
            size=f(z,key)*100/total
            a.barh(i,size,left=left,color=c,height=.55)
            if size>=12:
                a.text(left+size/2,i,f'{size:.1f}%',color='white',ha='center',va='center',size=11)
            left+=size
        a.text(103,i,f'{total/1000:.2f} ms',va='center',size=11)
        cpu=f(z,'cpu_us')*100/total
        b.barh(i,cpu,color=violet,height=.55)
        b.text(cpu+3,i,f'{cpu:.1f}%',va='center',size=11)
    fr.text(.21,.129,'■   write() 调用',color=red)
    fr.text(.368,.129,'■   ZSTD',color=blue)
    fr.text(.48,.129,'■   列准备、页面组织及其余时间',color=teal)
    fr.text(.766,.129,'■   批写线程 CPU',color=violet)
    save(fr,out,'06-phases','各区间包含左端点，不含右端点。百分比按组内累计耗时计算。CPU 时间与左图重叠，不能相加。\n某次调用耗时长，也可能是线程在调用期间被暂停。特别慢的批次很少，需结合回放和线程状态判断。')

def branch_case(r,out):
    branches=read(r/'tables/branch.csv')
    names=['默认 Writer','候选 Writer']
    groups=[[x for x in branches if x['arm']==tag and x['rate']=='800000' and x['seconds']=='15' and x['all_ok']=='True'] for tag in ('base','candidate')]
    if not all(groups): return
    nums=set(x['index'] for x in groups[0]) & set(x['index'] for x in groups[1])
    groups=[[x for x in xs if x['index'] in nums] for xs in groups]
    if not nums: return
    fr=fig(7,'在实际分支上打开 Writer 的三个开关，有什么变化？',
        f'每秒 80 万条  ·  默认和候选各有 {len(nums)} 轮配对通过速率筛查  ·  每轮 15 秒，展示各轮中位数。两组都用低延迟接收。')
    for n,(key,title) in enumerate([('writer_p99_us','更新到 Writer Add 的 P99  /  μs'),
               ('market_p999_us','Feed 接收到订单簿更新的 P99.9  /  μs'),
               ('service_cpu','Qbook 进程 CPU  /  %'), ('bytes_event','Parquet 文件大小  /  字节每条')]):
        a=frameaxis(fr,[.135+(n%2)*.461,.534-(n//2)*.338,.315,.183])
        a.set_title(title+('（对数轴）' if n<2 else ''),pad=15,size=13,weight='bold')
        a.set_yticks([0,1],names)
        a.set_ylim(1.54,-.54)
        vals=[[f(v,key) for v in x] for x in groups]
        if n<2:
            lo=min(min(v) for v in vals)*.7
            hi=max(max(v) for v in vals)*1.25
            a.set_xscale('log')
            a.set_xlim(lo,hi)
            ticks=[s*10**k for k in range(-4,8) for s in (1,2,5) if lo<s*10**k<hi]
            if len(ticks)>7:ticks=[s*10**k for k in range(-4,8) for s in (1,3) if lo<s*10**k<hi]
            a.set_xticks(ticks)
            a.xaxis.set_major_formatter(FuncFormatter(lambda x,pos:f'{x:g}'))
            a.minorticks_off()
        else:
            a.set_xlim(0,1.25*max(max(v) for v in vals))
        for j,(data,c) in enumerate(zip(vals,(blue,teal))):
            mid=st.median(data)
            if n<2:
                a.hlines(j,min(data),max(data),color=c,lw=2)
                a.scatter([mid],[j],color=c,s=96,marker='D',zorder=2)
            else:
                a.barh(j,mid,height=.395,color=c)
            a.text(1.01,j,f'{mid:,.2f}',va='center',transform=a.get_yaxis_transform(),size=11,color=c)
            a.scatter(data,[j+.256]*len(data),s=35,color=orange,zorder=3)
    fr.text(.135,.107,'●   每个橙点是一轮原始读数。上排横线连接最低和最高读数，菱形是中位数。下排条形从 0 起，长度代表中位数。',size=11,color=text)
    save(fr,out,'07-candidate','候选只开启按列编码、后台单批写入、Writer 自旋，未打开定时提交。CPU 以一个逻辑核为 100%，不含行情发送器。\nAdd 是记录已被 Writer 接手，仍需按批写入文件。文件字节数包括元数据与快照，除以全部读回行情数。')

def worker(r,out):
    obs=read(r/'bookdiag/events.csv')
    events=[v for v in obs if f(v,'clean_us')>=1000]
    desc=f'余下至少 1 ms 的间隔有 {len(events)} 段。' + ('仅展示最长的 8 段。' if len(events)>8 else '')
    if not events:
        events=[v for v in obs if f(v,'clean_us')>=50]
        desc=f'没有剩余 ≥1 ms 的间隔，展示 ≥50 μs 中最长的 {min(8,len(events))} 次。'
    if not events:return
    fr=fig(8,'Feed 收到行情后，Book 的长间隔里有多少时间没计入 CPU？',
           '独立诊断  ·  从实际接收、上条更新和上次探针结束中最晚处起算，扣除 Record 队满重试与快照。'+desc)
    top=sorted(events,key=lambda x:-f(x,'clean_us'))[:8]
    ax=frameaxis(fr,[.24,.202,.62,.529])
    ax.set_yticks(range(len(top)),['诊断 '+x['arm']+'  ·  seq '+f"{int(x['seq']):,}" for x in top])
    ax.set_ylim(len(top)-.5,-.5)
    cap=max(f(x,'clean_us') for x in top)/1000
    for i,x in enumerate(top):
        lower=f(x,'off_lower_us')/1e3
        elapsed=f(x,'clean_us')/1e3
        ax.barh(i,elapsed,height=.53,color='#afc7d8')
        ax.barh(i,lower,height=.53,color=teal)
        ax.text(elapsed+cap*.018,i,f"{lower:.3f} / {elapsed:.3f} ms",va='center',size=11)
        ax.text(-.042,i,f"{int(x['anchor_ivcsw'])}",transform=ax.get_yaxis_transform(),ha='right',va='center',
                color=red if int(x['anchor_ivcsw']) else gray,weight='bold',bbox=dict(boxstyle='square,pad=0.15',fc=paper,ec='none'))
    ax.set_xlim(0,cap*1.25)
    ax.tick_params(axis='y',pad=62)
    ax.set_xlabel('停顿时间  /  ms')
    fr.text(.194,.755,'被动切换',size=10.5,color=gray)
    fr.text(.242,.765,'■   线程没有消耗 CPU 的时间下限',size=11,color=teal)
    fr.text(.522,.765,'■   其余时间',size=11,color=gray)
    fr.text(.676,.765,'标注为下限 / 整段时间',size=11,color=text)
    save(fr,out,'08-book-cpu','每 128 条及遇到长间隔时读取线程计数。把两次采样间消耗的全部 CPU 时间扣掉，得到保守下限。\n被动切换按采样间隔计，不能精确定位到某行代码。A、F 是分别运行的诊断组，图中时间段不与第 3 张图混用。')

def pressure(r,out):
    data=read(r/'tables/branch.csv')
    items=sorted([x for x in data if x['seconds']=='60' and x['rate']=='1250000' and x['arm'] in ('base','candidate')],key=lambda x:(int(x['index']),x['arm']))
    if not items: return
    fr=fig(9,'给定每秒 125 万条，默认和候选 Writer 各完成了多少？',
           '分支复核  ·  正式窗口内按实际完成时间统计。关窗后才完成的工作不计入这 60 秒的速率，仍需在关闭文件后核对。')
    a=frameaxis(fr,[.158,.203,.421,.51])
    b=frameaxis(fr,[.696,.203,.23,.51])
    a.set_title('各阶段实际速率  /  万条每秒',size=14,pad=21)
    b.set_title('接收至订单簿更新超过 1 ms 的比例',size=13,pad=21)
    a.set_ylim(len(items)-.5,-.5);b.set_ylim(len(items)-.5,-.5)
    tags=[('默认 ' if v['arm']=='base' else '候选 ')+v['index']+(' 补测' if int(v['index'])>2 else '')+('   ×' if v['all_ok']=='False' else '') for v in items]
    a.set_yticks(range(len(items)),tags); b.set_yticks([])
    a.set_xlim(0,147); b.set_xlim(0,115)
    a.axvline(125,color=red,lw=1.3,ls='--')
    for i,x in enumerate(items):
        for j,(k,c) in enumerate([('sent_s','#7897ad'),('book_s',teal),('written_s',blue)]):
            y=i+(j-1)*.218
            v=f(x,k)/10000
            a.barh(y,v,height=.185,color=c)
            a.text(v+1,y,f'{v:.2f}',color=c,va='center',size=10)
        fraction=f(x,'over_1ms')/f(x,'n')*100
        b.barh(i,fraction,color=red if fraction>1 else teal,height=.42)
        b.text(fraction+1.2,i,f'{fraction:.3f}%',va='center',size=10)
    b.set_xticks([0,25,50,75,100],['0','25%','50%','75%','100%'])
    fr.text(.155,.119,'■   发送',color=gray)
    fr.text(.26,.119,'■   更新',color=teal)
    fr.text(.36,.119,'■   批写完成',color=blue)
    fr.text(.50,.119,'虚线为目标速率，× 标出速率筛查未过',color=red)
    save(fr,out,'09-branch-load','右图以计划在正式窗口发送的行情为分母，保留关窗后才处理完的样本。高负载时外部发送也可能受阻。\n候选 3、4 如出现表示另跑的速率复核。实际速率不同的两轮只用于识别过载，不能用延迟之比计算提升。')

def kernel_evidence(r,out):
    # 用两张图各自的实测例子，底图仅代表全机，不把设备计数当做某次调用独占。
    source=r/'wait'
    if not (source/'focus.csv').exists():return
    chosen=read(source/'focus.csv')
    if not chosen:return
    x,=chosen
    obs=read(source/'focus_wait.csv')
    t=f(x,'io_start_ms')
    duration=f(x,'io_ms')
    inside=[v for v in obs if v['in_io']=='1']
    section=[v for v in inside if v['state']=='D' and v['wchan']==x['wchan_top']]
    if not section:return
    sysdata=[v for v in read(source/'focus_system.csv') if v['writeback_mib'] not in ('','N/A')]
    tag=x['label']+'  ·  '+FNAME.get(x['kind'],x['kind'])+'批号 '+x['batch0']+'（从 0 起）'
    fr=fig(10,f'一次 write() 用了 {duration:.3f} ms，线程当时在做什么？',
           f"{tag}  ·  整批 {f(x,'write_ms'):.3f} ms，消耗 CPU {f(x,'cpu_ms'):.3f} ms。{x['nio']} 次 write() 共写 {int(x['all_bytes']):,} 字节。")
    a=frameaxis(fr,[.15,.532,.783,.177],'x')
    b=frameaxis(fr,[.15,.191,.783,.224],'x')
    a.set_title(f"调用内 {len(inside)} 次状态采样，{len(section)} 次在内核中等候于 {x['wchan_top']}",size=14,pad=14)
    a.set_yticks([2,1,0],['D   内核等待','R   运行或就绪','其他状态'])
    a.set_ylim(-.45,2.5)
    for state,hue,y in [('D',red,2),('R',teal,1),('other',gray,0)]:
        vals=[f(v,'stat_ms')-t for v in obs if (v['state'] if v['state'] in ['D','R'] else 'other')==state]
        a.scatter(vals,[y]*len(vals),s=28,color=hue,zorder=3)
    a.tick_params(labelbottom=False)
    radius=max(12,min(100,duration*.60))
    for ax in (a,b):
        ax.set_xlim(-radius,duration+radius)
        ax.axvspan(0,duration,color=red,alpha=.075)
        for boundary in [0,duration]:ax.axvline(boundary,color=red,lw=1.1,ls='--')
    if sysdata:
        b.set_title('同期，整台虚拟机正在回写多少数据？',size=14,pad=12)
        b.plot([f(v,'sys_ms')-t for v in sysdata],[f(v,'writeback_mib') for v in sysdata],lw=2.6,marker='o',color=blue)
        b.set_ylabel('Writeback  /  MiB')
        b.set_ylim(0,max(1,max(f(v,'writeback_mib') for v in sysdata)*1.15))
    else:
        b.text(.5,.5,'未采集到系统回写量',ha='center',transform=b.transAxes)
    b.set_xlabel('相对这次 write() 开始的时间  /  ms。浅红色区域是这次调用持续的时间。',labelpad=8)
    hotspots=[v for v in read(source/'device_counterexamples.csv') if v['name']==x['name'] and f(v,'D')==0 and f(v,'record_overlap_ms')==0 and f(v,'max_write_ms')<.1]
    foot='观察到等待点可以帮助我们缩小范围，无法单凭它判定是物理磁盘性能不足，或推断具体文件页。'
    if hotspots:
        h=max(hotspots,key=lambda v:f(v,'mib'))
        foot=(f"同轮另外 {f(h,'end_ms')-f(h,'begin_ms'):.1f} ms 内，设备写入 {f(h,'mib'):.2f} MiB，所记录的最长 write() 仅 {f(h,'max_write_ms')*1000:.2f} μs。设备活跃时程序也可能很快。")
    save(fr,out,'10-kernel','上图每个圆点是一条真实采样，不能覆盖采样之间的所有状态。下图只表示系统正在回写的数据量，不能归到某一笔写入。\n'+foot)

def recovery_chart(r,out):
    if not (r/'recovery/runs.csv').exists():return
    rows=sorted([v for v in read(r/'recovery/runs.csv') if v['phase'] in ('long','repeat')],
                key=lambda v:(v['arm'],int(v['name'].split('-')[2])))
    if not rows:return
    tags=[v['arm']+v['name'].split('-')[2]+('  ×' if v['all_ok']=='False' else '') for v in rows]
    fr=fig(11,'订单簿更新超过 1 ms 的行情，是什么时候收到的？',
           '按 Feed 实际接收的时刻归类，一条只计一次。每行是一次 60 秒运行，× 表示速率未达标，保留作排查。',10.8)
    a=frameaxis(fr,[.103,.192,.648,.572])
    a.set_yticks(range(len(rows)),tags)
    a.set_ylim(len(rows)-.5,-.5)
    a.set_xlabel('接收到更新超过 1 ms 的行情数量  /  条',labelpad=7)
    a.xaxis.set_major_formatter(FuncFormatter(lambda x,p:f'{x:,.0f}'))
    keys=['slow_full','slow_recovery','slow_other','unknown']
    hues=[red,orange,teal,gray]
    names=['Record 队列满','队满后的恢复期','其他时段','跨窗或无法判断']
    for j in range(4):
        fr.text([.103,.26,.437,.57][j],.788,'■   '+names[j],size=11.3,color=hues[j])
    fr.text(.814,.788,'超时条数',ha='right',size=11.3)
    fr.text(.929,.788,'该轮中占比',ha='right',size=11.3)
    for i,v in enumerate(rows):
        if (i//3)%2==0:a.axhspan(i-.49,i+.49,color='#edf2f7',zorder=-2)
        left=0
        for key,hue in zip(keys,hues):
            x=int(v[key]) if key!='unknown' else int(v['slow_left_unknown'])+int(v['slow_outside'])
            if x:a.barh(i,x,left=left,height=.665,color=hue)
            left+=x
        assert left==int(v['slow'])
        for pos,lab in [(1.098,f'{left:,}'),(1.275,f"{100*left/int(v['n']):.4f}%")]:
            a.text(pos,i,lab,transform=a.get_yaxis_transform(),size=10.3,ha='right',va='center')
    a.set_xlim(left=0)
    save(fr,out,'11-recovery','恢复期从 Record 队满开始算，扣除正在队满重试的时间，直到连续 5 个完整毫秒内两级未再队满、且每毫秒末两项积压均小于 128 条。\n图中是同时段关系。其他时段发生的慢行情也可能在后来碰上队满。Excel 另列整段延迟是否和队满重叠。')

def support(r,out):
    if not (r/'tables/backpressure.csv').exists():return
    parts=read(r/'tables/backpressure.csv')
    data=[v for v in parts if v['scope']=='原定全部' and v['arm'] in ARM]
    allrows=next(v for v in parts if v['scope']=='原定全部' and v['arm']=='合计')
    if not data or f(allrows,'record_block_ms')==0:return
    total=f(allrows,'record_block_ms')
    fr=fig(12,'Record Queue 满时，Writer 到底在等什么？',
           f"主比较全部 {allrows['rounds']} 轮，队列满重试累计 {total:,.2f} ms。每一段时间只算一次，含未通过速率筛查的异常轮。")
    a=frameaxis(fr,[.23,.231,.58,.458])
    defs=[('longest_write_ms','依赖批内最长一次 write()',red),('remaining_write_ms','依赖批的其余写入',orange),('notified_ms','已通知尚未返回',violet),
          ('other_wait_ms','其他等位时间',teal),('outside_wait_ms','未在等位',blue)]
    a.set_ylim(len(data)-.5,-.5)
    a.set_yticks(range(len(data)),[z['arm']+'    '+ARM[z['arm']] for z in data])
    a.set_xlabel('按方案累计的 Record 队满重试时间  /  ms',labelpad=9)
    for i,z in enumerate(data):
        left=0
        for key,lab,hue in defs:
            x=f(z,key)
            a.barh(i,x,left=left,height=.58,color=hue)
            left+=x
        a.text(1.024,i,f"{left:,.3f} ms",transform=a.get_yaxis_transform(),size=11,va='center')
        a.text(1.22,i,z['pass_count']+'/'+z['rounds'],transform=a.get_yaxis_transform(),size=11,va='center',ha='center')
    a.set_xlim(left=0)
    for i,(key,lab,hue) in enumerate(defs):
        fr.text([.051,.275,.471,.656,.826][i],.772,'■  '+lab,color=hue,size=11)
        fr.text([.051,.275,.471,.656,.826][i],.736,f"{f(allrows,key):,.2f} ms   ({100*f(allrows,key)/total:.1f}%)",color=ink,size=10.9)
    fr.text(.939,.707,'达标轮数',color=gray,ha='center',size=10)
    save(fr,out,'12-queue','交批额度用完时，前台 Writer 必须等之前的一批腾出位置，图里称它为依赖批。每批只对最长一次 write() 记录精确起止时间。\n紫色表示已发出相应通知而 wait 还没返回。占比以队满时间为分母，不能解释成占整轮运行时间或全部行情延迟的比例。')


def counter_graph(r,out):
    path=r/'tables/perf.csv'
    if not path.exists():return
    stats=read(path)
    ok=lambda v:v['all_ok']=='True' and v['within_5ms']=='True'
    row=[v for v in stats if v['role']=='bg' and v['mode']=='stat' and ok(v)]
    keys=sorted(set(v['idx'] for v in row if v['arm']=='A') & set(v['idx'] for v in row if v['arm']=='B'))
    if not keys:return
    row=[v for v in row if v['idx'] in keys]
    fr=fig(13,'同样的单批交接，调整编码和压缩后省了多少计算？',
           f'Perf 独立诊断  ·  两组都已优化订单列，B 还优化了撤单与成交。仅取速率和启停均达标的 {len(keys)} 对 15 秒计数。')
    for j,(col,head) in enumerate([('cycles_each','Cycles  /  条'),('instructions_each','Instructions  /  条'),
                                   ('cpu_ns_each','线程 CPU 时间  /  ns 每条')]):
        a=frameaxis(fr,[.083+.312*j,.546,.233,.164])
        a.set_title(head,size=13,pad=14)
        a.set_ylim(1.47,-.5)
        a.set_yticks([0,1],['A','B'])
        for i,(arm,c) in enumerate(zip('AB',(blue,teal))):
            nums=[f(v,col) for v in row if v['arm']==arm]
            v=st.median(nums)
            a.barh(i,v,height=.465,color=c)
            a.scatter(nums,[i+.26]*len(nums),color=orange,s=26,zorder=4)
            a.text(1.015,i,f'{v:,.1f}',va='center',transform=a.get_yaxis_transform(),color=c,weight='bold')
        a.set_xlim(0,max(f(v,col) for v in row)*1.04)
    leaves=read(r/'tables/perf_hotspots.csv')
    valid=[v for v in stats if v['mode']=='record' and ok(v)]
    labels=[('libparquet','Parquet',blue),('libzstd','ZSTD',teal),('libarrow','Arrow',violet),('libc.','libc',orange),('','其余模块',gray)]
    a=frameaxis(fr,[.095,.183,.799,.152])
    a.set_title('后台用户态 CPU 采样落在哪些库里？',size=13,pad=13)
    a.set_ylim(1.5,-.52)
    a.set_xlim(0,100);a.set_xticks([0,25,50,75,100],['0','25%','50%','75%','100%'])
    a.set_yticks([0,1],['A','B'])
    for i,arm in enumerate('AB'):
        src=next((x for x in valid if x['arm']==arm),None)
        if not src:
            a.text(5,i,'本轮不符合速率或采集条件，详见 Excel',color=gray,va='center')
            continue
        data=[x for x in leaves if x['name']==src['name'] and x['category']=='leaf_modules']
        share=defaultdict(int)
        for x in data:
            key=next(k for k,_,_ in labels if k in x['symbol'].lower())
            share[key]+=int(x['samples'])
        total=sum(share.values())
        assert total==int(src['samples'])
        left=0
        for k,title,hue in labels:
            v=100*share[k]/total
            a.barh(i,v,left=left,height=.615,color=hue)
            if v>5:a.text(left+v*.5,i,f'{v:.1f}%',color='white',ha='center',va='center',size=10.5)
            left+=v
        a.text(1.015,i,f'{total:,} 个',transform=a.get_yaxis_transform(),va='center',size=10.5)
    for j,(_,title,hue) in enumerate(labels):fr.text(.455+.103*j,.382,'■  '+title,color=hue,size=11)
    save(fr,out,'13-perf','上方数字是按正式窗口批写完成行情条数折算后的轮次中位数，橙点是单轮读数。计数器只附加到相应后台线程。\n下方每组另跑一轮，只采样用户态执行时间。线程阻塞时不会像持续计算时那样贡献采样，图中百分比不能直接当作延迟占比。')


def actual_switches(r,out):
    folder=r/'tables'
    if not (folder/'switch_roles.csv').is_file():return
    def rows(name):
        path=folder/f'switch_{name}.csv'
        return read(path) if path.exists() else []
    events=[x for x in rows('events') if f(x,'clean_us')>=1000]
    data=sorted(events,key=lambda x:f(x,'clean_us'),reverse=True)[:8]
    if not data:return
    calls=rows('calls')
    fr=fig(14,'停顿的这几毫秒里，线程真的在运行吗？',
        'A 用原单批，F 用扩展编码、四批交接和 10 ms 定时提交。两组各测 60 秒，每秒 125 万条，同轮 Perf 调出和恢复时刻与业务时间戳对齐。')
    count=f'共 {len(events)} 段' if len(data)==len(events) else f'取最长的 {len(data)} 段'
    fr.text(.05,.75,f'Book 排除快照和队满后的长间隔，{count}',size=15,weight='bold')
    fr.text(.553,.75,'各类长间隔中，线程离开 CPU 的时间占比',size=15,weight='bold')
    fr.text(.05,.697,'条形长度表示间隔总时长，蓝色部分是离开 CPU 的时间。',size=11,color=text)
    fr.text(.553,.697,'每一行单独累计，右侧数字是这类间隔的个数。',size=11,color=text)
    a=frameaxis(fr,[.155,.20,.325,.448])
    width=max(f(x,'clean_us') for x in data)/1000
    for i,x in enumerate(data):
        wall=f(x,'clean_us')/1000
        off=f(x,'off_us')/1000
        a.barh(i,wall,height=.54,color=orange)
        a.barh(i,off,height=.54,color=blue)
        a.text(wall+width*.018,i,f'{off:.3f} / {wall:.3f}',va='center',size=10.5)
    a.set(yticks=range(len(data)),yticklabels=[f"{x['arm']}   #{x['seq']}" for x in data],
          ylim=(len(data)-.4,-.6),xlim=(0,width*1.44),xlabel='离开 CPU / 总时长（ms）')
    b=frameaxis(fr,[.673,.20,.245,.448])
    labs=[]
    for kind,group,field,hue in [('Book 更新',events,'clean_us',blue),
                ('Writer 通知后',[x for x in calls if x['kind']=='notified'],'wall_us',teal),
                ('后台批写',[x for x in calls if x['kind']=='WriteTable'],'wall_us',violet)]:
        for arm in ('A','F'):
            seq=[x for x in group if x['arm']==arm]
            i=len(labs)
            labs.append(arm+'    '+kind)
            if seq:
                pct=sum(f(x,'off_us') for x in seq)/sum(f(x,field) for x in seq)*100
                assert 0<=pct<=100.0001
                b.barh(i,pct,color=hue,height=.56)
                b.text(pct-2 if pct>=28 else pct+2,i,f'{pct:.2f}%',va='center',size=11,
                       color='white' if pct>=28 else ink,ha='right' if pct>=28 else 'left')
            else:b.text(2,i,'无样本',va='center',color=gray,size=11)
            b.text(102,i,f'{len(seq):,} 段',va='center',size=10.5)
    b.set(yticks=range(6),yticklabels=labs,ylim=(5.6,-.6),xlim=(0,100),xlabel='离开 CPU 时长 / 对应间隔时长（%）')
    save(fr,out,'14-switch','只看至少 1 ms 的间隔。Book 按行情序号标记，从上条更新、本条接收和上次探针结束三者最晚处起算，扣除快照及队满重试。\nWriter 通知后指后台通知结束后仍在等的时间。离开 CPU 可能涉及阻塞或抢占。这里没有采集唤醒事件，无法确定与哪个任务竞争。')


def branch_bursts(r,out):
    jobs=sorted([x for x in read(r/'tables/branch.csv') if x['seconds']=='60' and x['rate']=='1250000'],
                key=lambda x:(x['arm'],int(x['index'])))
    if not jobs:return
    rows=defaultdict(list)
    for x in read(r/'tables/branch_windows.csv'):rows[x['name']].append(x)
    fr=fig(15,'慢行情是偶尔一两条，还是连续出现了一大片？',
        '实际分支的高负载对照。每条色带是单独运行的 60 秒，按计划发送时间每 100 ms 分一组，每组 12.5 万条。')
    fr.text(.155,.75,'颜色越深，接收后超过 1 ms 才更新订单簿的行情比例越高。',size=14)
    fr.text(.821,.75,'慢行情占比',size=12,ha='center')
    fr.text(.926,.75,'至少一半的组数',size=12,ha='center')
    ax=frameaxis(fr,[.155,.275,.60,.42],axis='y')
    palette=matplotlib.colors.ListedColormap(['#e6ebef','#b7dae8','#67a6c7','#216598','#f3ab58','#b7442d'])
    bounds=[0,1e-5,.1,1,10,50,101]
    norm=matplotlib.colors.BoundaryNorm(bounds,6)
    tags=[]
    for i,job in enumerate(jobs):
        ids=rows[job['name']]
        values=np.array([f(x,'over_ms_pct') for x in ids])
        assert len(values)==600 and int(np.sum(values>=50))==int(job['window_50pct'])
        assert abs(np.mean(values)-f(job,'over_ms_pct'))<1e-7
        ax.imshow(values[None,:],extent=(0,60,i-.386,i+.386),aspect='auto',
                  interpolation='nearest',cmap=palette,norm=norm)
        tags.append(('默认 ' if job['arm']=='base' else '候选 ')+job['index']+(' 补测' if int(job['index'])>2 else '')+('   ×' if job['all_ok']=='False' else ''))
        ax.text(1.11,i,f"{f(job,'over_ms_pct'):.3f}%",transform=ax.get_yaxis_transform(),va='center',ha='center')
        ax.text(1.285,i,job['window_50pct']+' / 600',transform=ax.get_yaxis_transform(),va='center',ha='center')
    ax.grid(False)
    ax.set(xticks=range(0,61,5),yticks=range(len(tags)),yticklabels=tags,ylim=(len(tags)-.5,-.5),xlim=(0,60),xlabel='计划发送时间（秒）')
    for n,key in enumerate(('0 条','低于 0.1%','0.1% 至 1%','1% 至 10%','10% 至 50%','至少 50%')):
        x=.147+n*.124
        fr.text(x,.145,'■',color=palette(n),size=17)
        fr.text(x+.02,.147,key,size=11)
    save(fr,out,'15-incidence','× 表示速率筛查未通过。慢行情占比按全轮 7,500 万条计算。最右列数出慢行情至少一半的组。颜色分界包括左端点，不含右端点。\n横轴是计划发送时刻，无法据此精确定位某次系统调用。接收前发生的等待未计入图中的 1 ms。')


def export(root):
    out=root/'figures'
    out.mkdir(exist_ok=True)
    for fn in (matrix,episode,selection,playback,device_chart,composition,branch_case,worker,pressure,kernel_evidence,recovery_chart,support,counter_graph,actual_switches,branch_bursts):
        fn(root,out)
    print('figures',len(list(out.glob('*.png'))))

if __name__=='__main__':
    export(Path(sys.argv[1]).absolute())
