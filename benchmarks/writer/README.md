# Writer 组件实验

从 [配置](../config/Writer-component.yaml)、[执行脚本](../../scripts/run-writer-benchmarks.py) 的 main 和 [C++ 入口](Main.cpp) 的 Queue 开始。V5 的 writer.mixed 直接调用 ParquetWriter 且五类等量。本实验使用 MBO，下游消费真实 RecordQueue，无 ZMQ、Feed 或 Book 工作线程。所有进程均从新目录启动，复测请选择新目录。

## 数据和边界

[Workload.cpp](Workload.cpp) 在线复用 E2E MarketGenerator。种子 42、100 个品种，初始化 10 万订单，接着每 100 笔新增 35、修改 20、撤单 35、成交 10。生产者维护 40 个价位的聚合量，每 3 秒计划事件数后追加 100 个深度一快照，过载时也按计划序号生成。快照单独计数。recv_ns 使用固定纪元、速率和按序号生成的纳秒扰动，保证文件组和内存组的输入相同。上次 E2E 的真实接收时间、到达突发和上游竞争无法通过该方式完全重现。计时独立使用 CLOCK_MONOTONIC。

qbook_writer_component 链接生产库。qbook_writer_observed 由 [CMakeLists.txt](CMakeLists.txt) 读取同一版本源码，在构建目录生成带出队和 Flush 观测点的专用副本。生产文件和 qlib 均保持原状。前者每 100 ms 观察累计计数和线程 CPU，后者额外预分配每条 40 字节的时序数组，使用 after_add 和 BatchWritten。快照参与写入和 CPU 分母，不参与行情速率或延迟分位数。启动后先追平初态，测量结束后按相同速率继续 2 秒。保护窗不会补算正式窗的吞吐。

一次成功入队的发布时间位于最后一次 try_push 的前、后时间之间，若取出早于返回，上界再截到出队探针。push_lo / push_hi 与 queue_lo / queue_hi 是区间两端。writer 指取出后的探针至 Add 和成功计数结束，含分发。component 从首次尝试入队开始，batch 以对应文件的 WriteTable 返回为终点，schedule 记录首次尝试比计划晚多久。所有时间曲线按计划序号选择，包括迟到、排空后完成的样本。实际吞吐按固定时间内完成计数。独立统计每个文件的第 1024 行触发者，满批写发生在该记录 Add 返回前。close_ms 包括尾批与文件关闭，WriteTable 和 Close 都不保证断电持久化。未插桩组用达到目标到线程退出的时间近似收尾，独立关闭耗时留空。

每 100 ms 以累计成功入队减成功追加估算在途记录，含正在处理的记录，允许采样错位。满队列等待为发生重试期间的墙钟时间。资源曲线来自 /proc 与设备计数，驻留内存为整个进程，含生产者和观测内存。写入归账和设备写入受页缓存及其他负载影响。采样点近似对齐正式窗口，非逐笔模式的速率按实际采样跨度计算。过载时仍生成和核验全部计划记录。

[writer_analysis.py](../../scripts/writer_analysis.py) 对入队或完成速率偏差超过 1%、首尾 5 个采样的积压中位数增加超过 max(128,速率 × 5 ms)、满队列重试等待超过 5% 的轮次发出标记。带探针组还检查最后一秒相对首秒的发送迟到中位数增加超过 1 ms、测量事件落入关闭批次、每秒 P99 的分段中位数连续上升且末段超过起段的两倍和起段加 1 ms。这些是实验筛查阈值，不是服务等级承诺。额外复核稳定档的曲线、满队列次数与长窗结果。短窗资格要求同一档 3 轮均通过。只在测试的工作负载和硬件上解释结果。

## 复现

从项目根目录使用 [E2E 文档](../E2E.md) 的 Release 环境、Arrow 26、NumPy、Matplotlib 及系统 libzstd.so.1。不要并行运行各阶段。使用开发容器已有 sudo perf，只有采集器需要相应能力。先检查当前环境实际可用事件。

```bash
set -euo pipefail
cmake -S . -B build/release -G Ninja -DCMAKE_BUILD_TYPE=Release -DQBOOK_BUILD_PIPELINE=ON -DQBOOK_BUILD_PERSISTENCE=ON -DQBOOK_BUILD_SERVICE=ON -DQBOOK_BUILD_BENCHMARKS=ON
cmake --build build/release --parallel 4 --target qbook_writer_component qbook_writer_observed
export PYTHONPATH="$PWD/build/e2e-python" OPENBLAS_NUM_THREADS=1 MPLCONFIGDIR="$PWD/build/e2e-mpl"
python3 -m unittest discover -s tests -p 'test_writer_component.py'
bash .devcontainer/check-perf.sh
r=results/benchmarks/writer/$(date -u +%Y%m%dT%H%M%SZ)
for phase in calibrate smoke check main; do
  python3 scripts/run-writer-benchmarks.py "$r" "$phase" --compact
done
```

calibrate 用轻量消费者校验队列中的连续序号，smoke 检查四种路径，check 在两档负载按正反序执行四种开销对照。main 六档均跑带探针版本。根据实测选择下一步速率，refine 和 baseline 各跑三轮，confirm 和 confirm-base 各跑一个 60 秒窗口。compare 对三条路径轮换顺序，使用 400 万条预生成输入全速运行，结束后导出内存流字节。profile 在同一负载分轮运行 stat、cache、record。下面的变量需按主实验结果指定，速率单位为条/秒。

```bash
python3 scripts/run-writer-benchmarks.py "$r" refine --compact --rates "$mid"
python3 scripts/run-writer-benchmarks.py "$r" baseline --compact --rates "$base"
python3 scripts/run-writer-benchmarks.py "$r" confirm --compact --rates "$stable"
python3 scripts/run-writer-benchmarks.py "$r" confirm-base --compact --rates "$stable_base"
python3 scripts/run-writer-benchmarks.py "$r" compare --compact
python3 scripts/run-writer-benchmarks.py "$r" profile --rates 1000000 --compact
python3 scripts/report-writer.py "$r" "$r/plots"
```

[writer_profile.py](../../scripts/writer_profile.py) 用 TID 附加，FIFO 控制启停并保存确认时刻。cycles 组含用户和内核，分层退休加载组和 499 Hz DWARF 栈只统计用户态。启停确认和 100 ms 计数采样并非同一指令，按条归一的硬件指标为近似值。检查 perf.csv 的运行覆盖、perf-window.json 的对齐误差与 perf.report 的样本丢失情况。火焰图按样本数绘制，report 采用事件权重。解析不出的帧保留模块名，内联或消失的函数无法精确拆账。双击 SVG 恢复视图。

每轮结束后 [Verify.cpp](Verify.cpp) 通过 V5 独立读回器读取五类文件，重新生成输入核对所有字段及文件内顺序，包含快照与空 L2。该校验检查写入忠实性，生成器本身的业务语义还依赖 E2E 测试。times.zst 含分块差分时序，恢复见 read_times。默认保留原始证据，--compact 只处理本次通过的轮次，校验 stats.json 并重绘 preview.svg 后删除五个 Parquet 文件和逐条时序。异常保留。归档结果能重绘分布和指定分位数，无法恢复精确单条时序。已有目录用 archive 阶段复查，report-writer.py 另指定新输出目录。

## 本次实际选档及归档

本次六档实验后加测 140 万。原生产库另测 150 万、160 万、155 万，长窗用 confirm-base 150 万及 confirm 140 万、120 万。profile 的两档为 100 万与 150 万。具体参数见相应结果目录的 commands.log 和 trial.json。早期校准及试跑通过同一可执行文件或编排函数直接启动，未进入统一命令日志。实验期间新增 confirm-base，分析后补入 perf.ip 恢复和长停顿保留规则，未改动已测 C++ 二进制。原始环境清单与交付时脚本哈希分别保存。

分析时先按 FIFO 实际启停窗口审查偏差。若 DWARF 栈为空，使用 perf script -i perf.data -G -F time,ip,sym,dso 按时间对齐，只恢复叶地址，不猜测父帧。超过 100 ms 的 WriteTable 即使整窗通过，也保留时序与文件。该保留规则不改变过载判定。本次 confirm-1200000-1-timed 在清理原路径前以硬链接保存到 long-stall-evidence，文件仍可完整读回。该目录的 cleanup.json 描述原路径的解除链接，不计入实际释放空间。
