"""从通过回读的轮次重绘 CDE 报告。正式轮、机制诊断和故障注入使用独立统计。"""
import csv, os, gzip, json, hashlib, zipfile
from pathlib import Path
from statistics import median as med
from collections import Counter
from datetime import datetime
import matplotlib
matplotlib.use('Agg')
from matplotlib import pyplot as plt
import matplotlib.font_manager as fm
import numpy as np
import xlsxwriter
from PIL import Image

ROOT=Path(os.environ['QW_RESULTS'])
OUT=ROOT/'export'
OUT.mkdir(exist_ok=True)
FONT=Path(os.environ.get('QW_FONT',str(Path(os.environ['QW_SCRATCH'])/'Noto.otf')))
fm.fontManager.addfont(str(FONT))
plt.rcParams.update({'font.family':fm.FontProperties(fname=str(FONT)).get_name(),'font.size':11,
                    'axes.unicode_minus':False,'axes.spines.top':False,'axes.spines.right':False,
                    'axes.edgecolor':'#b4c3cf','axes.labelcolor':'#304963','text.color':'#163247',
                    'xtick.color':'#405965','ytick.color':'#405965','axes.titleweight':'normal'})
colors=['#2365b0','#008a79','#d36920']
arms='CDE'
labs=['C · 1 批','D · 2 批','E · 4 批']
def load(p):
    with (gzip.open if p.suffix=='.gz' else open)(p,'rt',encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))
def write(name,items):
    assert len(items),name
    with (OUT/name).open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(items[0]))
        w.writeheader()
        w.writerows(items)
def sel(rows,**kw):
    return [x for x in rows if all(str(x[k])==str(v) for k,v in kw.items())]
def get(rows,**kw):
    x,=sel(rows,**kw)
    return x
def vals(rows,k,**kw):
    return [float(x[k]) for x in sel(rows,**kw)]
def ordered(rows,k,**kw):
    return [med(vals(rows,k,arm=c,**kw)) for c in arms]
def js(p):return json.loads(p.read_text())
def header(no,title,sub,shape=(1,2),h=7.4):
    fig,ax=plt.subplots(*shape,figsize=(14,h),squeeze=False,facecolor='#f7fafc')
    fig.subplots_adjust(top=1-1.7/h,bottom=1.12/h,left=.085,right=.968,wspace=.29,hspace=.62)
    fig.text(.047,1-.44/h,'QBOOK    /    WRITER     '+no+'      ·      1,250,000 条 / 秒',fontsize=11,color='#187f77',weight='normal')
    fig.text(.047,1-.9/h,title,fontsize=20,weight='normal')
    fig.text(.047,1-1.26/h,sub,fontsize=11.5,color='#425e74')
    return fig,ax.ravel()
def end(fig,path,note):
    fig.text(.047,.34/fig.get_figheight(),note,fontsize=10.2,color='#456575')
    fig.savefig(OUT/path,dpi=145)
    plt.close(fig)
    with Image.open(OUT/path) as im: im.verify()
def style(a,label,title):
    a.set_title(title,loc='left',pad=14,fontsize=13)
    a.set_ylabel(label)
    a.grid(axis='y',alpha=.23)
    a.set_axisbelow(True)
def bars(a,h,title,unit,fmt='.2f'):
    style(a,unit,title)
    a.bar(labs,h,color=colors,width=.57)
    a.set_ylim(0,max(h+[.0001])*1.22)
    for j,v in enumerate(h): a.annotate(format(v,fmt),(j,v),textcoords='offset points',xytext=(0,5),ha='center',weight='normal',fontsize=11)
def checks():
    rows=[]; stages=[]; pace=[]
    for f in sorted((ROOT/'trials').glob('*/row.json')):
        d=f.parent
        z=js(f); meta=js(d/'trial.json'); tags=js(d/'cde.json')
        assert z['verified']==(z['seconds']+z['warm']+z['guard'])*z['rate']+100000
        assert meta['status']=='CHECKED' and meta['exits']==[0,0]
        assert z['name']==d.name and z['rate']==1250000 and z['QN_MS']=='0' and z['QN_CODEC']=='DPF:DPBF'
        assert int(z['QN_K'])=={'C':1,'D':2,'E':4}[tags['arm']]
        z['strict']=z['all_ok'] and not any(z[k] for k in ('windows_off','off_sent','off_received','off_book','off_added'))
        rows.append(dict(arm=tags['arm'],mode=tags['mode'],profile=tags['profile'],stride=tags['stride'],**z))
        if (d/'sampled.csv').exists():
            stages.extend([dict(arm=tags['arm'],phase=z['phase'],**s) for s in load(d/'sampled.csv')])
        if (d/'pace.csv').exists():
            p,=load(d/'pace.csv')
            assert int(p['tail_n'])==z['n']//1000 and int(p['over1ms_n'])==z['over_1ms']
            pace.append(dict(arm=tags['arm'],phase=z['phase'],**p))
    rows.sort(key=lambda x:x['epoch'])
    expected={'cdetest':1,'main':18,'stall':3,'stages':3,'switch':3,'stat':3,'pin':6,'avoid':6,'burst':3}
    assert Counter(x['phase'] for x in rows)==expected
    assert all(x['epoch']+(x['warm']+x['seconds']+x['guard'])*10**9<=y['epoch'] for x,y in zip(rows,rows[1:]))
    assert len({x['binary_sha'] for x in rows if x['phase']!='stall'})==1
    main=sel(rows,phase='main')
    assert ''.join(x['arm'] for x in main)==''.join(['CDE','DEC','ECD','EDC','CED','DCE'])
    assert all(x['seconds']==60 and x['warm']==5 and x['guard']==2 for x in main)
    assert len(set(x['binary_sha'] for x in main))==1
    assert all(x['epoch']+67*10**9<y['epoch'] for x,y in zip(main,main[1:]))
    write('trials.csv',rows)
    write('pace.csv',pace)
    if stages: write('stages.csv',stages)
    return rows,main,stages,pace

def sensitivity(main):
    eligible = {x['index'] for x in main if all(v['all_ok'] for v in sel(main,index=x['index']))}
    strict = {x['index'] for x in main if all(v['strict'] for v in sel(main,index=x['index']))}
    matrix=[]
    for tag,subset in [('全部原定轮',main),('各自通过速率',[x for x in main if x['all_ok']]),
                       ('同组均通过速率',[x for x in main if x['index'] in eligible]),
                       ('同组均逐秒通过',[x for x in main if x['index'] in strict])]:
        for arm in arms:
            pick=sel(subset,arm=arm)
            if not pick:continue
            n=sum(x['n'] for x in pick)
            matrix.append({'范围':tag,'版本':arm,'组次':' / '.join(str(x['index']) for x in pick),
                         '轮数':len(pick),'正式样本':n,'Book P99.9 μs':med(vals(pick,'market_p999_us')),
                         '典型轮每百万超1ms':med(vals(pick,'over_1ms'))/75,
                         '合计每百万超1ms':sum(vals(pick,'over_1ms'))*1e6/n,
                         '批写完成 P99.9 ms':med(vals(pick,'batch_p999_us'))/1000})
    write('sensitivity.csv',matrix)

def mainfig(main,pace):
    summary=[]
    for c in arms:
        part=sel(main,arm=c)
        p=sel(pace,arm=c,phase='main')
        total=sum(vals(p,'tail_n'))
        summary.append(dict(arm=c,rounds=len(part),passed=sum(x['all_ok'] for x in part),strict=sum(x['strict'] for x in part),
                         **{k:med(vals(part,k)) for k in ['market_mean_us','market_p50_us','market_p99_us','market_p999_us',
                         'writer_p99_us','writer_p999_us','batch_p999_us','write_mean_us','drain_pct','writer_total_cpu',
                         'service_cpu','record_block_ms','book_s','written_s']},
                         min_p999_us=min(vals(part,'market_p999_us')),max_p999_us=max(vals(part,'market_p999_us')),
                         slow=sum(x['over_1ms'] for x in part),typical_ppm=med(vals(part,'over_1ms'))/75,above_ms_per_million=sum(x['over_1ms'] for x in part)/450,
                         record_overlap_pct=sum(vals(p,'tail_record_overlap_n'))*100/total,
                         recv_double_pct=sum(vals(p,'tail_recv_double_n'))*100/total))
    write('summary.csv',summary)
    fig,ax=header('01','多给 Writer 几个位置，订单簿更新会变慢吗？',
                  '左图每个点是一次 60 秒测试，按组交替运行。右图比较各版本六轮的中位数。两张图都从 Feed 收到行情计到 Book 更新完成。')
    a=ax[0];style(a,'P99.9（微秒，对数轴）','每组的实测结果')
    a.set_yscale('log')
    for j,c in enumerate(arms):
        data=sel(main,arm=c)
        y=vals(data,'market_p999_us')
        a.plot(range(1,7),y,'o-',linewidth=1.6,ms=6,label=labs[j],color=colors[j])
        for i,row in enumerate(data):
            if not row['all_ok']:a.scatter(i+1,y[i],s=125,facecolor='none',edgecolor='red',zorder=4)
    a.set_xticks(range(1,7));a.set_xlabel('独立测试组');a.legend(ncol=3,fontsize=9,loc='best')
    bars(ax[1],ordered(main,'market_p999_us'),'Book P99.9 的典型水平','微秒')
    end(fig,'01-book.png','纵轴越低越好。红圈表示未通过速率筛查，全部原定轮均保留。每组的精确数值见 Excel 的「逐轮」工作表。')
    fig,ax=header('02','把 Writer 接手、批写完成和 Book 更新分开看',
                '每根柱子是六轮的中位数。Writer Add 表示前台已接手，批写完成计到 WriteTable 返回，尚不代表断电安全。',(2,2),10)
    for a,k,title,unit,den in zip(ax,['writer_p99_us','batch_p999_us','drain_pct','writer_total_cpu'],
          ['Book 更新到 Writer Add · P99','Book 更新到对应批次写完 · P99.9','Writer 前台等待交批的时间占比','前台和后台 Writer 合计 CPU'],
          ['微秒','毫秒','%','%（100% 为一个逻辑 CPU）'],[1,1000,1,1]):
        bars(a,[v/den for v in ordered(main,k)],title,unit,'.3f' if den>1 else '.2f')
    end(fig,'02-writer.png','各图量纲不同。等待交批发生在 Writer 内部，只有进一步堵住 Record Queue 时，才会通过这条路径阻止 Book 处理下一笔。')
    fig,ax=header('03','最慢的行情，遇到了什么？','每轮取接收至更新最慢的 75,000 条，六轮合计每个版本 450,000 条。两个条件可能同时发生，不能把比例相加。')
    bars(ax[0],ordered(summary,'record_overlap_pct'),'等待期间遇到 Record Queue 满重试','占最慢 0.1% 的比例（%）')
    bars(ax[1],ordered(summary,'recv_double_pct'),'接收所在的 1 毫秒内收到至少 2,500 条','占最慢 0.1% 的比例（%）')
    end(fig,'03-tail.png','左图逐条核对时间交集。右图观察同一毫秒的接收密度，可能包括该笔之后到达的行情。相遇并不能证明因果。')

def feedfig(rows):
    """选 E 调度轮中记录到最长的 Feed 调出，所有边界由该轮实际数据决定。"""
    row=get(rows,phase='switch',arm='E')
    p=ROOT/'cpu'/row['name']
    meta=js(p/'meta.json')
    if meta['perf_status']!='ok':return
    ints=sel(load(p/'switch.csv.gz'),role='feed')
    if not ints:return
    hit=max(ints,key=lambda x:float(x['off_us']))
    lo,hi=[(int(hit[k])-meta['start'])/1e6 for k in ('begin_ns','end_ns')]
    d=ROOT/'trials'/row['name']
    ticks=[z for z in load(d/'pace_ms.csv.gz') if lo-5<=int(z['ms'])<=hi+9]
    write('feed_case.csv',ticks)
    write('feed_interval.csv',[dict(name=row['name'],start_ms=lo,stop_ms=hi,**hit)])
    fig,ax=header('10','发送节奏没变，行情为什么会集中到达？',
       f'E 的独立 Perf 诊断轮。蓝灰色阴影为该轮 Feed 最长的一次调出，持续 {hi-lo:.3f} 毫秒。每个柱或点覆盖 1 毫秒。',(2,1),9.6)
    xx=np.array(vals(ticks,'ms'))
    for a,title in zip(ax,['发送、接收和订单簿更新','未更新的积压，以及这一毫秒接收到的慢行情']):
        style(a,'行情数（条）',title)
        a.axvspan(lo,hi,color='#dbe7f0')
        a.set_xlim(xx[0],xx[-1]+1)
        a.ticklabel_format(useOffset=False)
        a.set_xticks(xx[::2])
        a.set_xlabel('从正式窗口起算（毫秒）')
    for key,color,label in [('send','#246aa7','开始发送'),('recv','#d36920','Feed 接收'),('book','#008a79','Book 更新')]:
        ax[0].plot(xx+.5,vals(ticks,key),label=label,color=color,lw=2,marker='o',ms=4)
    ax[1].bar(xx+.5,vals(ticks,'ge100'),width=.84,color='#d36920',label='延迟 ≥ 100 微秒')
    ax[1].plot(xx+1,vals(ticks,'pre_book'),color='#2365b0',lw=2,marker='o',ms=4,label='毫秒末已收未更新')
    for a in ax:
        a.set_ylim(0,a.get_ylim()[1]*1.3)
        a.legend(loc='upper left',ncol=3,fontsize=9)
    end(fig,'10-feed.png','调出只说明线程暂时没有在 CPU 上运行。橙色柱按接收时刻计数。单次事件不能解释全部轮次，也无法指定是谁让 Feed 等待。')

def timeline():
    events=load(ROOT/'stall/events.csv')
    byms=load(ROOT/'stall/ms.csv.gz')
    fig,ax=header('09','同一批订单，后台额外停顿 50 毫秒',
          '只取起点与停顿时长满足配对要求、发送速率通过的测试。曲线为每毫秒各事件的中位数，阴影是人为停顿。')
    for j,(a,k,t) in enumerate(zip(ax,['pre_add','pre_book'],['Book 已更新、Writer 还没接手','Feed 已接收、Book 还没更新'])):
        style(a,'未完成的行情数',t)
        a.axvspan(0,50,color='#e3eaf1')
        for i,c in enumerate(arms):
            ids={x['event'] for x in sel(events,arm=c,target_ms=50,paired_with_rate_ok=True)}
            lines=[]
            for event in sorted(ids):
                times=sel(byms,event=event,arm=c)
                xs=[int(r['start_ms'])+1 for r in times]
                lines.append([int(r[k]) for r in times])
            if lines:
                a.plot(xs,np.median(lines,axis=0),color=colors[i],lw=2,label=labs[i]+' (n='+str(len(ids))+')')
        a.set_xlim(-5,130)
        a.set_xlabel('相对停顿开始的时间（毫秒）')
        a.axhline(16384,linestyle='--',color='#596778',alpha=.8)
        a.set_ylim(-500,22000)
        a.legend(loc='upper right',frameon=False,fontsize=9)
    end(fig,'09-timeline.png','虚线是队列容量 16,384 条。未完成数按阶段计数相减，含正在处理的记录，与队列内部的瞬时长度有区别。')

def riskfig(main):
    fig,ax=header('08','如果只看超过 1 毫秒的行情，排序会改变吗？',
        '左图每轮单独换算到每百万条，取六轮中位数。右图把每个版本六轮共 4.5 亿条都算上，异常轮也保留。')
    h=[[x['over_1ms']*1e6/x['n'] for x in sel(main,arm=c)] for c in arms]
    bars(ax[0],[med(v) for v in h],'典型一轮','条 / 百万条',',.0f')
    bars(ax[1],[sum(v)/len(v) for v in h],'合计六轮','条 / 百万条',',.0f')
    y=max(max(a.get_ylim()) for a in ax)
    for a in ax:a.set_ylim(0,y)
    end(fig,'08-slow.png','阈值为 Feed 收到至 Book 更新超过 1 ms。每轮正式样本量相同，右图等于六轮比例的算术平均值。')

def timefig(main):
    from cde_windows import report
    s=report(main,ROOT,OUT,write)
    fig,axs=header('07','平时的延迟，和整轮尾延迟差多少？',
      '每轮按计划序号分为 600 段，每段 125,000 条。左图先算段内 P99.9 再取中位数，右图直接将每轮 7,500 万条放在一起计算。')
    for j,(a,k,t) in enumerate(zip(axs,['typical_window_us','market_p999_us'],['典型的 100 毫秒 · 6 轮散点','完整的 60 秒 · 6 轮散点'])):
        style(a,'P99.9（微秒，对数轴）',t)
        a.set_yscale('log')
        for i,c in enumerate(arms):
            v=vals(s,k,arm=c)
            a.scatter(i+np.linspace(-.18,.18,len(v)),v,s=40,color=colors[i],zorder=4,alpha=.8)
            mid=med(v)
            a.hlines(mid,i-.3,i+.3,color=colors[i],lw=3)
            a.annotate(f'{mid:,.2f}',(i,max(v)),xytext=(0,11),textcoords='offset points',ha='center',fontsize=11,weight='normal')
        a.set_xticks(range(3),labs)
        a.set_xlim(-.53,2.53)
    low=min(vals(s,'typical_window_us'))*.52
    high=max(vals(s,'market_p999_us')+vals(s,'typical_window_us'))*2.9
    for a in axs:a.set_ylim(low,high)
    end(fig,'07-windows.png','两图纵轴一致。横杠及数字是六轮中位数。左图代表典型的短时间表现，不能用它替代整轮 P99.9 或掩盖异常。')

def cpu_tables(rows):
    threads=load(ROOT/'cpu/threads.csv')
    a=[]
    for arm in arms:
        for i in [1,2]:
            d={'版本':arm,'配对':i}
            for key,name in [('pin','允许'),('avoid','避开')]:
                r=get(rows,phase=key,index=i,arm=arm)
                cpu=get(threads,name=r['name'],role='book')
                d.update({name+' P99.9 μs':r['market_p999_us'],name+' P99 μs':r['market_p99_us'],
                         name+' Book等CPU ms':cpu['runq_ms'],name+' 队满 ms':r['record_block_ms'],
                         name+' 超1ms':r['over_1ms'],name+' 批写最长 ms':r['write_max_us']/1000,
                         name+' 速率达标':r['all_ok']})
            d['P99.9降低 %']=100*(1-d['避开 P99.9 μs']/d['允许 P99.9 μs'])
            a.append(d)
    write('affinity.csv',a)
    if (ROOT/'cpu/stat.csv').exists():
        perf=sel(load(ROOT/'cpu/stat.csv'),role='book')
        if len(perf)==3:
            write('book_stat.csv',perf)

def diagfig(rows,stages):
    s=sel(stages,phase='stages')
    fig,ax=header('04','行情在等 Book，还是 Book 本身算得慢？',
                  '独立探针轮，每 32 条随机抽一条。左图用全部抽样，右图取落在全体最慢 0.1% 的抽样。两图用不同刻度。')
    fig.subplots_adjust(bottom=.215)
    parts=['decode','feed_other','send_handoff','queue_lower','book_dispatch','apply']
    names=['解码','Feed 其他','入队交接','排队下界','出队至调用','订单簿更新']
    shades=['#475b8e','#90a8c6','#dfb479','#177d7b','#9ca3b2','#cb5f32']
    for j,group in enumerate(['all','top']):
        a=ax[j]; bottom=np.zeros(3)
        style(a,'同组平均耗时（微秒）',['全部抽样行情','最慢 0.1% 中的抽样行情'][j])
        for k,col,tag in zip(parts,shades,names):
            h=np.array(ordered(s,'mean',stage=k,group=group))
            a.bar(labs,h,bottom=bottom,color=col,width=.57,label=tag)
            bottom+=h
        assert np.allclose(bottom,ordered(s,'mean',stage='total',group=group))
        for i,x in enumerate(bottom):
            wait=ordered(s,'mean',stage='queue_lower',group=group)[i]
            a.annotate(f'{x:,.2f} μs\n排队 ≥ {wait/x:.1%}',(i,x),textcoords='offset points',xytext=(0,6),ha='center',fontsize=10)
        a.set_ylim(0,max(bottom)*1.31)
    fig.legend(*ax[0].get_legend_handles_labels(),loc='lower center',ncol=6,bbox_to_anchor=(.5,.076),frameon=False,fontsize=10)
    end(fig,'04-stages.png','排队下界从成功入队返回起算，到出队为止，负值按零计。交接取其余边界差额。分段探针会影响运行，只在本组内比较。')
    fig,ax=header('05','固定 Book 后，让 Writer 避开同一核心有用吗？',
              'Book 固定在 CPU 3。蓝色允许 Writer 自由调度，绿色禁止前台和后台 Writer 使用 CPU 3、7。每个点代表一轮 15 秒诊断。')
    for a,k,t,u in zip(ax,['market_p999_us','market_p99_us'],['Book P99.9','Book P99'],['微秒，对数轴']*2):
        style(a,u,t)
        a.set_yscale('log')
        for i,arm in enumerate(arms):
            for index in (1,2):
                left,right=[get(rows,arm=arm,index=index,phase=z)[k] for z in ['pin','avoid']]
                offsets=np.array([i-.15,i+.15])+.047*(index*2-3)
                a.plot(offsets,[left,right],color='#a1b6c4',linewidth=1.5,zorder=2)
                for j,(v,label) in enumerate(zip([left,right],['允许','避开'])):
                    a.scatter(offsets[j],v,c=colors[j],s=60,marker='o' if index==1 else 's',zorder=3,label=label if i==0 and index==1 else None)
        a.set_xticks(range(3),labs)
        a.margins(.16,.17)
        a.legend(loc='best',ncol=2)
    end(fig,'05-affinity.png','圆点为第 1 组，方点为第 2 组。每条灰线连接同版本的一对结果。允许同核不保证实际同核，其他线程仍由系统调度。')
    all_stalls=sel(load(ROOT/'stall/summary.csv'),scope='all')
    fig,ax=header('06','后台停下来时，多出来的位置能撑多久？',
           '每个版本施加 25 次停顿，同一批订单横向对照。每次从停顿开始观察 250 毫秒，含 0 毫秒对照。')
    for j,k in enumerate(['record_full_events','record_block_ms_median']):
        a=ax[j]; doses=[0,2,14,16,50]
        style(a,['次数（每档共 5 次）','毫秒'][j],['有 Record Queue 满重试的次数','每个观察窗内的队满重试总时长 · 中位数'][j])
        for i,c in enumerate(arms):
            h=[float(get(all_stalls,target_ms=v,arm=c)[k]) for v in doses]
            pos=np.arange(5)+(i-1)*.265
            a.bar(pos,h,width=.24,label=labs[i],color=colors[i])
            for x,y in zip(pos,h):
                a.annotate(format(y,'.0f' if not j or y==0 else '.2f'),(x,y),textcoords='offset points',xytext=(0,3),ha='center',fontsize=8,rotation=90 if j else 0)
        a.set_xticks(range(5),doses);a.set_xlabel('目标额外停顿（毫秒）')
        a.set_ylim(0, a.get_ylim()[1]*1.27)
        a.legend(ncol=3,fontsize=9)
    end(fig,'06-stall.png','此组在内存文件中编码和写入，单独暂停后台线程。计入全部事件，包括速率异常。真实停顿、配对和恢复时间见 Excel。')

def convert(v):
    if not isinstance(v,str):return v
    if v in ('True','False'):return v=='True'
    if not v:return None
    if v.isdigit() and len(v)>15:return v
    try:return int(v)
    except ValueError:
        try:return float(v)
        except ValueError:return v

def workbook(rows,main):
    wc=OUT/'Qbook-CDE.xlsx'
    book=xlsxwriter.Workbook(wc)
    book.set_properties(dict(title='Qbook · Writer 在途批数实验',created=datetime(2026,12,24)))
    head=book.add_format(dict(bold=True,font_color='white',bg_color='#123B55',valign='vcenter'))
    dec=book.add_format(dict(num_format='#,##0.0000'))
    num=book.add_format(dict(num_format='#,##0'))
    warn=book.add_format(dict(bg_color='#FCE0C3'))
    def sheet(name,items,headers=None):
        if not items:return
        cols=list(items[0]) if not headers else headers.split()
        ws=book.add_worksheet(name);ws.freeze_panes(1,2)
        ws.set_row(0,28);ws.write_row(0,0,cols,head)
        ws.autofilter(0,0,len(items),len(cols)-1)
        ws.set_tab_color('#12776f' if len(name)<6 else '#467395')
        if name=='读法':ws.set_column(0,0,25)
        for j,k in enumerate(cols):
            w=max([len(str(v.get(k,''))) if isinstance(convert(v.get(k)),str) else 13 for v in items[:100]]+[len(k.encode())*.87+5])
            ws.set_column(j,j,(155 if j else 25) if name=='读法' else min(105,w+1))
            for i,r in enumerate(items,1):
                v=convert(r.get(k))
                fmt=dec if type(v)==float else num if type(v)==int else warn if v is False and k in ['all_ok','达标','速率通过'] else None
                ws.write(i,j,v,fmt)
    notes=[
       ('先看哪一页','先看「六轮对照」和「逐轮」，再看「分阶段」「调度重叠」「干预配对」。英文原数据和每张图都在后面。'),
       ('主实验','Release，100 个品种，MBO 种子 42，125 万条/秒。预热 5 秒、计时 60 秒、保护 2 秒。各版本独立 6 轮。'),
       ('共同配置','低延迟接收，Book 和 Writer 使用 PAUSE，扩展列编码，单后台，批量 1024，未开启定时提交。C、D、E 上限为 1、2、4 批，含正在写的一批。'),
       ('首要指标','market 是 Feed 收齐至 Book Apply 完成。包含解码和等待。低延迟更好。每轮独立算分位数，再取轮次中位数。'),
       ('Writer','writer 是 Book 完成至 Writer Add 返回。batch 是 Book 完成至相应批写完成回调。write 是批次调用自身耗时，均不代表物理持久化。'),
       ('样本','按计划序号选延迟，按墙钟算吞吐。verified 含预热、保护和初始 10 万条建簿记录。cdetest 是短试跑，不进主实验。'),
       ('速率通过','每秒实发量在目标 ±1% 内，发送迟到首尾中位数增幅 ≤1 ms，且接收、更新、接手、写完的整轮速率均在目标 ±1% 内。'),
       ('严格逐秒','strict 要求各阶段每秒都满足 ±1%。未过筛的轮次仍在主结果内，另见 valid 和配对敏感性分析。'),
       ('节奏','最慢 0.1% 精确取每轮 75,000 条，按序号打破并列。双倍接收指所在毫秒 ≥2,500 条。record_overlap 是与队满重试区间精确相交。'),
       ('诊断','stages 为每 32 条抽 1 条。switch 同时采集 Perf 调度，stat 单独读硬件计数。pin 固定 Book，avoid 另让两条 Writer 避开同核。burst 每 80 微秒计划发 100 条。'),
       ('调度','market_preempt_samples_pct 表示样本与抢占相交的比例。exposure_pct 按每笔累计，只有 unique_ms 把同一调出时段合并。'),
       ('控制停顿','stall 在真实编码和内存文件写入前额外停顿。每档 5 次在同一轮内，非独立 5 轮。恢复包含连续 5 ms 确认，见干预数据。'),
       ('硬件计数','按线程统计完整正式窗，含自旋。分母为实际完成数。Perf 调度记录用于确认时间，未用内核符号解析推断原因。'),
       ('单位','后缀 ns、us、ms 分别为纳秒、微秒、毫秒。CPU 100% 相当于一个逻辑核。空值或 N/A 不等于零。')]
    notes.extend([
        ('运行次序','主实验按 CDE、DEC、ECD、EDC、CED、DCE 排列。组次相同的三轮用于配对，依次运行。每组先后顺序不同。'),
        ('短窗','每轮切为 600 个按原计划序号划分的 100 毫秒片段。典型窗是 600 个 P99.9 的中位数。主图再次取六轮中位数。'),
        ('触发前积压','干预 250 毫秒窗内按实际接收选行情。起点筛查要求之前五个毫秒两端未完成数均 <128、期间无队满重试；含既有积压的窗另标。'),
        ('探针','stages 与 switch 分开看。top 指抽到且处于整轮最慢 0.1% 的记录，使用同一批记录的平均耗时拆分。队列为下界。'),
        ('CPU 采集','按独立的 Linux 线程号采集。发生迁移或刚好与抢占相遇，无法单独判断原因。统计含自旋，不能当作单次 Apply 指令开销。')])
    sheet('读法',[{'项目':k,'口径与限制':v} for k,v in notes])
    def basic(z):
        return {'版本':z['arm'],'Book P99.9 μs':z['market_p999_us'],'Book P99 μs':z['market_p99_us'],'Book 平均 μs':z['market_mean_us'],
        'Add P99 μs':z['writer_p99_us'],'Add P99.9 μs':z['writer_p999_us'],'批写完成 P99.9 ms':float(z['batch_p999_us'])/1000,
        '交批等待 %':z['drain_pct'],'Writer CPU %':z['writer_total_cpu'],'服务 CPU %':z['service_cpu'],'Book 条/秒':z['book_s'],'写完 条/秒':z['written_s']}
    summary=load(OUT/'summary.csv')
    sheet('六轮对照',[dict(**basic(z),速率通过轮数=z['passed'],逐秒通过轮数=z['strict'],典型轮每百万超1ms=z['typical_ppm'],合计每百万超1ms=z['above_ms_per_million']) for z in summary])
    def detail(z):
        return {'实验':z['phase'],'组次':z['index'],**basic(z),'速率通过':z['all_ok'],'严格逐秒':z['strict'],'超 1 ms 条数':z['over_1ms'],'Record 满重试 ms':z['record_block_ms'],'批写最长 ms':z['write_max_us']/1000,'核验条数':z['verified'],'目录':z['name']}
    sheet('逐轮',[detail(x) for x in main])
    sheet('不同筛选条件',load(OUT/'sensitivity.csv'))
    sheet('全部实验',[detail(x) for x in rows])
    valid=[x for x in main if x['all_ok']]
    sheet('valid',[detail(x) for x in valid])
    for name,file in [('短窗对照','export/time_summary.csv'),('分阶段','export/stages.csv'),('绑核逐对','export/affinity.csv'),('调度重叠','cpu/joined.csv'),('干预对照','stall/summary.csv'),('干预配对','stall/pairs.csv'),
       ('干预数据','stall/events.csv'),('CPU使用','cpu/threads.csv'),('硬件计数','cpu/stat.csv'),('计数覆盖','cpu/coverage.csv'),
       ('主实验汇总','export/summary.csv'),('输入节奏','export/pace.csv'),('干预速率','stall/runs.csv'),('Feed调出','export/feed_interval.csv'),('Feed逐毫秒','export/feed_case.csv'),('慢行情','pace_report/arms.csv'),('慢行情逐轮','pace_report/rounds.csv'),('配对差值','pace_report/pairs.csv'),
       ('配对胜负','pace_report/wins.csv'),('各轮原数据','export/trials.csv')]:
        if (ROOT/file).exists():sheet(name,load(ROOT/file))
    for p in sorted(OUT.glob('*.png')):
        ws=book.add_worksheet('图'+p.name[:2])
        ws.hide_gridlines(2);ws.insert_image('A1',str(p),{'x_scale':.78,'y_scale':.78})
    book.close()
    import openpyxl
    wb=openpyxl.load_workbook(wc,read_only=True)
    assert wb['逐轮'].max_row==19 and wb['全部实验'].max_row==len(rows)+1
    wb.close()

def main_report():
    rows,main,stages,pace=checks()
    mainfig(main,pace)
    sensitivity(main)
    timefig(main)
    riskfig(main)
    feedfig(rows)
    timeline()
    diagfig(rows,stages)
    cpu_tables(rows)
    workbook(rows,main)
    files=[p for p in OUT.iterdir() if p.suffix in ('.png','.csv','.xlsx')]
    for folder in ['pace_report','stall','cpu']:
        files.extend((ROOT/folder).glob('*.csv'))
    if (ROOT/'environment.txt').exists():files.append(ROOT/'environment.txt')
    with zipfile.ZipFile(OUT/'Qbook-CDE.zip','w',zipfile.ZIP_DEFLATED) as z:
        for p in sorted(files):z.write(p,p.relative_to(ROOT))
    with zipfile.ZipFile(OUT/'Qbook-CDE.zip') as z: assert z.testzip() is None
    print(Counter(t['phase'] for t in rows),sum(t['verified'] for t in rows))
    print('size',sum(p.stat().st_size for p in OUT.iterdir()))
if __name__=='__main__': main_report()
