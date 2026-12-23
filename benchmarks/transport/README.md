# ZeroMQ 独立通信实验

我们想知道，同一台机器上，发送进程开始调用 `send` 到接收进程成功从 `recv` 返回需要多久。把订单簿和持久化移开以后，如果同样的尖峰仍然出现，就可以在更小的程序里研究它。这里的延迟包括两个进程、ZeroMQ 的两端 I/O 线程、TCP 回环、操作系统调度和排队。跨机器网络、网卡和交易所时间不在这个范围内。

## 在仓库根目录复现

使用现有的 Arrow / Parquet 26.0.0、NumPy、Matplotlib 和 Pillow，参见 [E2E](../E2E.md)。构建目录临时创建。所有组串行运行，不绑核。复现本轮时，若系统已提供固定版本，可将 P 指向系统安装目录。

```bash
set -e
D=$(mktemp -d /tmp/qbook-transport.XXXXXX)
P="$PWD/.deps/arrow-26.0.0/usr/lib/x86_64-linux-gnu/cmake"
R="$PWD/results/benchmarks/transport/tcp-$(date -u +%Y%m%dT%H%M%SZ)"
export PYTHONPATH="$PWD/build/e2e-python:$PWD/scripts" OPENBLAS_NUM_THREADS=1
export MPLCONFIGDIR="$D/mpl" PYTHONDONTWRITEBYTECODE=1
cmake -S . -B "$D/b" -G Ninja -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF \
  -DQBOOK_BUILD_PIPELINE=ON -DQBOOK_BUILD_PERSISTENCE=ON -DQBOOK_BUILD_SERVICE=ON \
  -DQBOOK_BUILD_BENCHMARKS=ON -DQLIB_BUILD_TESTS=OFF \
  -DArrow_DIR="$P/Arrow" -DParquet_DIR="$P/Parquet"
cmake --build "$D/b" --parallel 8 --target qbook_transport qbook_latency
for phase in screen formal confirm spin; do
  python3 scripts/run-transport.py "$R" "$phase" --build "$D/b"
done
python3 scripts/transport_analysis.py "$R"
python3 scripts/plot-transport.py "$R"
python3 -m unittest discover -s tests -p 'test_*.py'
rm -r -- "$D"
```

`screen` 在 1,000、100,000、1,000,000 条/秒分别比较两组，另测每隔 10 ms 集中发 1,000 条，以及 100,000 条/秒关闭 recv 入口计时的对照。均预热 1 秒、计时 2 秒、保护 1 秒，每种一轮，适合找线索。控制组仍有发送和接收完成时间戳，只考察额外入口探针。短测无法证明探针无影响。

`formal` 固定 100,000 条/秒，预热 5 秒、计时 15 秒、保护 2 秒。每轮重启两个进程，按 AB、BA、AB 交替。A 是独立 SUB，接收后解码、核对序号、备份载荷，计时结束再重放种子核对内容。B 是完整服务的观测副本，Feed、Book、Writer、Metrics 全部运行，最终读回五类 Parquet 并核对状态。两者在收完一条后做的工作不同，会影响下一条，差值不能直接归为某项业务成本。`confirm` 只把正式测量时间延长到 60 秒，各一次。可选的 `spin` 在独立 SUB 进程里增加一条空转的 PAUSE 线程，按 15 秒方案另跑三轮。它模拟额外的 CPU 占用，不访问真实队列，也不复现 Book 访存和线程间通信。这三轮单独执行，可能受运行时段影响。

## 从时间戳读图

[发送器](../e2e/Publisher.cpp) 复用 MBO 的种子 42 和 100 品种分布，等 XPUB 确认订阅就绪，启用 XPUB_NODROP。初始 100,000 条单独校验，后续按绝对截止时间发，延误后不平移计划。独立接收见 [Receiver.cpp](Receiver.cpp)，完整服务的观测点只由 [generate.py](../latency/generate.py) 写到构建目录。两端使用同机 CLOCK_MONOTONIC，按行情序号对齐。计时从进入 send 前开始，到成功 recv 返回后结束。send 返回与 recv 返回可能并行，不能把 send 调用时间从总延迟直接扣掉。retries 包含初始化后到首帧间的等待，不能当成正式窗口的超时次数。

`overview.png` 的每列先在计划时间落入正式窗口的行情中取最近秩分位数，再对同组各轮取中位数。Min 为各轮最小值的中位数。Sched. P99 从计划发送时刻开始计，Late 衡量迟发，Send 衡量调用耗时。线程 CPU 以一个逻辑核为 100%，按 /proc 中正式窗口内首末采样差分，覆盖时长见 trials.csv。Publisher 是含定速自旋的发送线程，不包含预编码线程。完整服务的 Feed 上下文在实验副本中设置 7/ 前缀，以便和 Metrics 的同名 I/O 线程区分。缺失留空。

`tails.png` 每行独立，按计划发送时刻切成 100 ms 窗，颜色越深表示该窗越多行情超过 100 µs。Before 只看最慢的 0.1%，把对应 recv 开始之前已经流逝的传输时间求和，再除以这批消息的传输总时间。此时消息也可能在传输中。对每个连续超过 100 µs 的序号段，episodes.csv 保留第一条和段长。first_in_recv_pct 表示这些段的首条里有多少在对应 recv 调用期间度过了超过一半的传输耗时。这里计的是墙钟时间，线程可能在运行、阻塞或等待调度。example.csv 记录最长段及前后各最多五条，episode.png 取独立组 60 秒内最长段展示，不能代表常态。

`trials.csv` 分开记录按实际发送返回、接收返回时间统计的固定窗口速率。均速偏差超过 1% 或单秒发出数偏差超过 1% 标记 OFF_TARGET，最后一秒迟发中位数比第一秒增加超过 1 ms 标记 LATE。完整性或时序错误直接拒绝分析。短测样本有限，例如 1,000 条/秒的 P99.9 只有约两条处于更慢的尾部。

完成检查后可以运行 `python3 scripts/compact-transport.py "$R"`，从原始文件复算，重绘核对后只清掉有效轮的大文件。沿用 latency_compress 的规则，接收到订单簿更新 P99 超过 1 ms 的异常轮保留证据。保留逐轮摘要、每秒计数、100 ms 分窗、最慢 0.1% 序号与时间戳、异常段和原始采样表。之后仍可用上面两条分析和绘图命令重新生成 CSV 与图像，无法从摘要恢复所有逐笔记录。

## 接收、调度与传输对照

先按上文创建新的临时目录和 Release 构建，保留同一个 D，并将下列命令放在清理 D 之前。输出目录只存 CSV 和图。测量目录位于临时构建树，完成校验和重绘后可以随构建树一起删除。只想重新绘图时执行最后两条 Python 命令即可，后续无需编译。

```bash
R="$PWD/results/benchmarks/transport/variants-$(date -u +%Y%m%dT%H%M%SZ)"
python3 scripts/run-variants.py "$R" screen --build "$D/b"
python3 scripts/run-variants.py "$R" confirm block spin ipc --build "$D/b"
python3 scripts/run-variants.py "$R" profile block spin ipc --build "$D/b"
python3 scripts/variant_report.py "$R" --build "$D/b"
python3 scripts/variant_report.py "$R"
python3 scripts/plot-variants.py "$R"
```

[方案配置](../config/Transport-variants.yaml) 固定每秒 10 万条 MBO，使用 [E2E](../config/E2E-baseline.yaml) 的种子 42、100 个品种和初始 10 万条。筛查每轮预热 1 秒、正式 4 秒、保护 1 秒，每个组合独立三轮，每轮交错顺序按 42 加轮号洗牌。确认轮预热 3 秒、正式 30 秒、保护 2 秒，保留原 TCP 阻塞基线、纯轮询和同机 IPC 三组完整服务。短窗用于筛查，30 秒单次复核也不能保证极端尾部的可重复性。图表使用每轮指标的中位数，summary.csv 同时保留各组最佳和最差单轮 P99.9、总超阈计数。原生 TCP 和共享内存仅在独立组测量。

[Variant.h](Variant.h) 同时用于独立和完整组。Block 是现有阻塞接收，Spin 使用 DONTWAIT 反复取消息，空时执行 PAUSE，每 256 次空轮询检查超时。Hybrid 从每次进入接收循环算起，先自旋约 5 µs 再阻塞。它需要额外读钟。三个策略都保留接收超时和停止检查。批次中的连续消息仍按单帧依次处理。所有方案统一关闭 recv 入口探针，以免轮询失败时反复读钟。每条消息在实际发送开始、发送返回及接收成功时打点，完整服务另测订单簿更新。计划发送时间来自原始绝对计划，planned-book.csv 根据相同序号直接相减，避免相加各阶段分位数。

[variant_cpu.py](../../scripts/variant_cpu.py) 在初始化后、预热结束前，只对发送、发送 I/O、接收 I/O、Feed 四个线程临时设置亲和性。Split 使用客户机报告的四个不同核心，Sibling 只移动 Feed，使其和接收 I/O 共用一个核心的两个逻辑 CPU。Spin + split 同时应用纯轮询和分核。其他线程仍由系统调度。绑核不保证独占物理核心。采样时检查掩码，保存观测到的运行队列累计等待时间和迁移数。rq_ms_s 表示线程已经可运行、却在等待 CPU 的累计毫秒数除以采样跨度秒数，不包含所有阻塞时间。无法由此求出单次唤醒延迟。scheduling.png 展示完整服务 Split 组中通信 P99.9 最高的一轮，前两行按计划发送分成 100 ms 窗，最下一行按 /proc 实际采样区间的中点对齐，两个边界并不完全重合。

ZeroMQ IPC 仅把同机传输换成 Unix 域套接字。另两种[独立对照](Native.cpp)分别使用 TCP_NODELAY、接收缓冲区及按 MBO 标签分帧，或者使用 Linux memfd 映射的 65,536 槽共享环和双端 PAUSE。共享环以 acquire/release 交接槽位，仅用于当前 Linux x86-64 同机双进程。这两种对照不提供 XPUB/SUB 的通用订阅和连接管理，缺少独立 I/O 线程。任何差值都无法单独归为某个库函数的耗时。

[variant_perf.py](../../scripts/variant_perf.py) 的独立 profile 轮要求 sudo -n perf 可用，按 Feed、两端 I/O 的 Linux TID 采集 stat 和用户态 cycles:u 叶函数。等待 perf 控制 FIFO 的确认，启停误差与计数运行比例保存在 perf.csv。各线程的叶样本数和占比在 functions.csv 中，不等于墙钟延迟占比。没有 Perf 权限时可以跳过 profile 命令。其他阶段不依赖 Perf。原始收发速率、每 100 ms 时间片和调度采样分别见 rates.csv、windows.csv、scheduler.csv。

## ZeroMQ 内部等待与交付实验

本实验只在临时目录复制项目并构建。要先按本页前文准备 NumPy、Matplotlib、Pillow 和 Arrow/Parquet 26.0.0。保留原版、带策略但无内部计时的副本、逐帧诊断副本三份库。脚本只针对项目固定的 libzmq 4.3.5、同机 Linux TCP 和单一行情源。每轮用 LD_PRELOAD 指定一个副本，并从两个进程的 /proc/maps 核实加载结果。生产文件、第三方源码和系统库不动。

```bash
set -eu
D=$(mktemp -d /tmp/qz.XXXXXX)
R="$PWD/results/benchmarks/transport/zmq-$(date -u +%Y%m%dT%H%M%SZ)"
export PYTHONPATH="$PWD/build/e2e-python:$PWD/scripts" MPLCONFIGDIR="$D/mpl"
export OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1
bash scripts/build-zmq.sh "$D"
python3 scripts/run-zmq.py "$D" "$R" diagnose base
python3 scripts/run-zmq.py "$D" "$R" control original base
python3 scripts/run-zmq.py "$D" "$R" screen base pub sub both first eight
python3 scripts/plot-zmq-probe.py "$R"
python3 scripts/plot-zmq.py "$R"
```

[配置文件](../config/Transport-zmq.yaml) 的每组数字依次为预热秒数、正式秒数、保护秒数与独立轮数。每轮先完成 10 万条建簿，后续 MBO 用种子 42、100 个品种，新增、修改、撤单、成交占 35%、20%、35%、10%。正式样本由计划时间决定。若发送迟到仍按原计划统计，保护期继续施压，最后排空。burst 是一次计划同刻到达的条数，0 表示均匀。100 和 1000 在每秒 10 万档分别相隔 1 和 10 毫秒。有多少已到的消息就处理多少，所有策略都不等着凑批。

original 是未经修改的库，base 是实验库关闭策略时的对照。pub、sub、both 只让行情发布端、订阅端或两端的 I/O 线程使用零超时 epoll_wait，空返回后 PAUSE。数字后缀 3 或 12 限制每次有效事件后继续轮询的微秒数。first 在每次成功读取后尽早发布第一条完整行情，eight 每 8 条发布一次，均保留原末尾发布。缓冲区和网络协议不变。Feed 继续阻塞，Book 保持 PAUSE，Metrics 和 Reaper 不参与轮询。实验库只面向单连接单帧 MBO，勿直接部署。

diagnose 额外记录同一条行情进入 send、发送 I/O 取帧、第一次尝试写出该帧、收到帧末尾的读取返回、接收 I/O 解码并写入内部队列、flush 入口、应用收到消息这七个时刻。write 到 read 包含系统调用、缓冲、调度与回环传输。flush 入口到 recv 包含内部发布及 Feed 调度。都不能当成纯网络或纯唤醒时间。probes.csv 的 tail 是整段发送到接收最慢的 0.1% 行情在各段的平均耗时。batches.csv 仅统计落在窗口内的完整非空组，按帧最后一次读取分组。未启用内部时间戳的实验仍有策略开关和线程私有计数，trials.csv 的 zero_polls、early_flush 等为生命周期计数，仅证明生效。CPU 和调度按正式窗口采样，total_cpu 包括两个进程与行情生成器，每 100% 是一个逻辑 CPU。

筛查后单独验证两端轮询及提前交付是否改变内部的交付批量，诊断数据不混入正式结果。完整服务保持 Feed、Book、Writer、Metrics、两条 SPSC 和 Parquet 读回。final 主对照有两端轮询、每 8 条交付、两者组合和默认策略，另保留第一条提前交付。各组按独立重复交错运行，不要同时运行多个测量命令。

```bash
python3 scripts/run-zmq.py "$D" "$R" diagnose both --bursts 0 1000
python3 scripts/run-zmq.py "$D" "$R" diagnose first eight --bursts 1000
python3 scripts/run-zmq.py "$D" "$R" final base both first eight both+eight
```

本次以均匀输入下三轮 P99 都有改善的两端轮询做 30 秒的原版复核，再检查低负载和高负载。每一对中的两个版本按 AB、BA 交换先后顺序，避免只在同一时段测试某个版本。原版与实验副本关闭策略不是同一份二进制，解释时分别使用 Stock、Default。

```bash
python3 scripts/run-zmq.py "$D" "$R" confirm original both --bursts 0
python3 scripts/run-zmq.py "$D" "$R" edge base both
python3 scripts/run-zmq.py "$D" "$R" confirm original eight --bursts 100
python3 scripts/run-zmq.py "$D" "$R" screen both3 both12 --bursts 0
python3 scripts/check-zmq.py "$D" "$R"
python3 scripts/plot-zmq-probe.py "$R"
python3 scripts/plot-zmq.py "$R"
```

每 100 条突发时额外用原版与每 8 条交付的实验库做两次 30 秒配对，评估不额外占用两条轮询线程的收益。3、12 微秒的有限轮询属于补充短测，和前面持续轮询组不在同一时段，不据此作生产决策。工作目录内只有 result.json 完整的实验才跳过。发现异常时保留该目录，排查原因后再跑新轮，不覆盖已有证据。

从结果目录可以单独运行两个 plot 命令重绘，不用重新构建。check-zmq.py 在清理前按整批时刻独立重建计划，复算 P99、P99.9 和首末条 P95。trials.csv 按独立轮列出观察值，summary.csv 以有效轮中位数汇总。positions.csv 横轴是每个突发内部的位置，纵轴从同批共同计划时间开始算到订单簿更新。spill_pct 统计末条未能在下一批计划前完成更新的突发比例。recv_book_peak 和 book_add_peak 是阶段间未完成的记录峰值，包含处理中消息，不能当成精确队列长度。

paired.csv 给出同一阶段、重复编号和负载下各方案相对对照的百分比变化，负数表示降低。decomposition.csv 对每轮最慢的 0.1% 消息使用相同序号分解迟发、通信、接收后处理三段，均值可相加。scheduler.csv 只取正式窗口内同一线程连续的调度采样，以该区间内计划发送的消息为观察对象。rq_ms 是可运行但没拿到 CPU 的累计时间，同期出现延迟尖峰不代表已经确定了因果关系。每个阶段时间片和每秒完成数分别保存在 windows.csv 与 rates.csv。空值表示未采集或不适用。确认数据可重绘后，仅清理本次临时 D，保留 R。

如果要保留异常轮，在所有测量、检查及重绘结束后，可再运行以下命令。它会重新验证原始时间戳，将未达标轮和手动指定的尖峰轮移入 R/evidence。仅列出本次实际出现的异常，复测应基于自己的数据选取。此步骤完成后，原始目录不再适合追加或重新分析。

```bash
python3 scripts/check-zmq.py "$D" "$R" --archive both-1000/final-full-100000-2
```

证据保留顺序及内容校验文件、Parquet 和时间戳。差分压缩的 *.delta.zst 可用 scripts/latency_compress.py 中 restore(path, meta) 恢复，meta 是同名 *.delta.json 读取的字典。压缩后已逐字节或逐元素复核。重新实验请另建独立的 D 和 R。

## 同机 TCP 的联合轮询、队列通知与可写事件

全部正式组都走独立 XPUB 发布进程和完整服务副本，使用 TCP 回环、订阅确认、XPUB_NODROP、Feed、Book、Writer、Metrics、两条业务队列、Parquet 读回及终态核验。固定 MBO、种子 42、100 个品种、每秒 10 万条。保留跨机器的 ZeroMQ 协议，结果只表示同一台机器上的延迟。实验改动只生成在仓库外的临时目录，不能将生成的库安装到系统。沿用上文的 Python、Arrow 和 CMake 环境。

```bash
D=$(mktemp -d /tmp/qm.XXXXXXXX)
R=results/benchmarks/transport/mechanisms-$(date -u +%Y%m%dT%H%M%SZ)
export PYTHONPATH="$PWD/build/e2e-python:$PWD/scripts" OPENBLAS_NUM_THREADS=1
export MPLCONFIGDIR="$D/mpl" PYTHONDONTWRITEBYTECODE=1
bash scripts/build-mechanisms.sh "$D"
python3 scripts/run-mechanisms.py "$D" "$R" diag V0
```

先读 rx.csv。V0 记录已配对的空读到下一次发布前的间隔，le5、le12 除以 gaps 得 5 和 12 微秒覆盖率。首选能覆盖至少一半的较短预算，若两者都不够则先复核到达分布。本机此次选定 12 微秒，后续固定不变。tx.csv 的 shadow 模式沿用原登记方式，仅记录本可省去的候选次数。先确认 unsafe 为零、确实出现候选，并核实后续空回调和重新激活能解释候选，再测试变体。保持同一构建、串行执行，各命令独立重复且按种子打乱短测顺序。已完成轮次不会覆盖。

```bash
python3 scripts/run-mechanisms.py "$D" "$R" diag V4 V5 V6 --budget 12
python3 scripts/run-mechanisms.py "$D" "$R" screen stock V0 V1 V2 V3 V4 V5 V6 --budget 12
python3 scripts/check-mechanism-tx.py "$D" "$R" --budget 12
python3 scripts/check-mechanism-rx.py "$D" "$R" --budget 12
python3 scripts/run-mechanisms.py "$D" "$R" screen V2+V5 V2+V5+V6 V3+V6 V5+V6 --budget 12
```

stock 加载原版库，V0 对应临时库关闭所有优化。V1 仅让 Feed 持续非阻塞接收，V2 仅让两端 I/O 线程持续轮询，V3 同时采用 V1 和 V2。V4 先由 Feed 在外层执行 DONTWAIT 与 PAUSE，到期转为阻塞。V5 则在阻塞接收内，仅在单条活跃数据管道首次读空时，给读者一次短暂直接等待发布位置变化的机会。两者都在接收调用入口确定截止时间，提前有数据就立即处理。V5 保留原 CAS、超时和控制路径。V6 从空闲恢复时，限于稳定的 TCP XPUB 连接，尝试延后登记 EPOLLOUT。仅在已确认管道读空、编码批未满且实际全部写完等条件成立时省去登记，其他情况保留可写通知。限定无心跳、NULL 机制的实验连接。

rx.csv 在 diag 轮统计正式窗口中配对到的 SUB 数据管道激活和命令信号，不能按线程实际被操作系统唤醒的次数解读。V5 的 gaps 只覆盖退回通知的空档。非诊断轮里只有全生命周期 recv、spins 和 hits 用于确认策略。tx.csv 计整条连接的生命周期，ctl_add、ctl_del 代表开启和关闭可写关注，两者均通过 epoll_ctl 的 MOD 操作执行。只有 shadow 用 unsafe 检查候选反例，只有 shadow 和 diag 的耗时有意义，起点是恢复发送判定后，终点在首次写调用前。计时和详细诊断本身会增加开销，diag 不参与排名。

筛查阶段 V0～V6 与 stock 在同一轮内交错，四种组合在第二个时间段交错，跨时间段的短测对比只用于挑选候选。V3+V6 与 V2+V5+V6 都让两端 I/O 线程轮询并延后写事件登记，前者 Feed 持续轮询，后者在管道内部有界等待。按独立轮次比较相同计划窗口，确认轮把第二次执行顺序倒过来。

```bash
python3 scripts/run-mechanisms.py "$D" "$R" burst stock V3+V6 V2+V5+V6 --budget 12
python3 scripts/run-mechanisms.py "$D" "$R" confirm stock V3+V6 V2+V5+V6 --budget 12
```

burst 保持总速率，改为每 1 ms 集中计划 100 条。每轮都等待完整读回，发送和接收用 CLOCK_MONOTONIC 按同一序号关联。收发、更新、Writer Add 的窗口速率偏差超过 1% 或发送单秒偏差超过 1% 会标记 OFF_TARGET，结束后的排空不补入窗口。send_book 是调用发送之前到 Book 的 Apply 返回，plan_book 包含发送器迟发。解码、排队和更新都计入，后续写入和文件关闭不在该延迟内。under1_pct 严格统计小于 1000 ns 的实际发送到更新占比，over1ms_ppm 统计同一边界严格大于 1 ms 的每百万条数量。CPU 100% 表示一个逻辑 CPU，合计含发送及生成器，按窗口内采样计算。

单独的边界检查用两个进程实际收发，末帧确认走独立通道，不发送保护行情。tx-boundaries.csv 包括单独末帧、恰好填满或越过 8192 字节编码缓冲区、强制部分或零字节写入、读空与写出之间追加消息、双订阅者之一故意慢读。rx-boundaries.csv 覆盖短间隔与静默交替、退订、重订、断线再连接、多段帧和停止。断开时持续处理 SUB 端命令，避免测试自身在等对端确认的同时阻塞异步清理。间隔由测试发布者控制，不代表对接收管道做纳秒级时序注入。重连后以订阅就绪确认作为校验起点，不能据此宣称断开期间可靠补发。

本轮持续验证选 V3+V6。两次确认中它的 P99、P99.9 均低于 V2+V5+V6，突发 P99.9 也较低。V2+V5+V6 平均延迟更低。一次持续验证不构成长期稳定性保证。

```bash
python3 scripts/run-mechanisms.py "$D" "$R" sustain V3+V6 --budget 12
python3 scripts/run-mechanisms.py "$D" "$R" verify
python3 scripts/plot-mechanisms.py "$R"
python3 -m unittest discover -s tests -p 'test_*.py'
```

verify 会独立检查时间顺序、重建发送计划和分位数，重算每轮超过 1 ms 的连续序号段。decomposition.csv 以计划发送到更新为准，actual-tail.csv 和 slowest.csv 以实际发送到更新为准，各自选出同一批最慢的 0.1% 比较通信和接收后耗时。episodes.csv 可核对超时与整批消息的关系，scheduler.csv 存在采样时间偏差，只用于找线索。summary.csv 按独立轮次取中位数，pairs.csv 只在同一阶段同一负载下按轮号计算百分比，负数表示降低。不同筛查批次虽有相同轮号，未与彼此交错执行，不能单独确定归因。confirm 图逐轮展示，不将 60 秒和 30 秒数据混合汇总。

compare.svg 可在浏览器或支持 SVG 的编辑器查看。清理临时目录后只需保留结果目录下的 CSV 以及相应脚本，再次运行 plot-mechanisms.py 即可重绘。清理前复核校验与重绘，并单独保留异常轮证据。正常轮不依赖任何旧构建目录。图表中时间单位为微秒，1 微秒等于 1000 纳秒。

## 继续拆解发布到接收的耗时（V7 至 V10）

这组实验保留两个进程、ZeroMQ XPUB/SUB、TCP、Feed、Book、Writer、Metrics 和最终文件读回。地址使用同机回环，不能据此推断跨机时延。沿用预先编码的 100 个品种、种子 42 和 MBO 数据。起点在取出预编码消息、等到发送计划之后，实际进入发送封装之前。终点分别是 Feed 拿到完整帧、Book 更新完成。计划到 Book 还计入发送迟到，尤其适合看一批消息同时到达时的表现。Writer 继续异步运行，读回成功不代表交易路径等到了落盘。

[构建脚本](../../scripts/build-path.sh) 复制源码到独立临时目录。REF 使用原 V3+V6 实验程序和机制库，A 是把新策略全部关掉后的同库对照。发送和接收 I/O 都以零超时轮询 epoll，Feed 使用非阻塞接收和 PAUSE，保持 V6 的可写登记机制。TRACE 用 REF 的程序记录分段，parts 则给 A 和候选库加相同的分段计时。每轮核对两端实际加载的共享库、线程和策略，按固定的计划时间选取整批序号，保留超出窗口才完成的消息。

* [V7](../../scripts/path_v7.py) 比较发送队列从空闲到可读的交接。B 先写出手头的数据，再确认是否读空。C 在确认前最多查 2、5 或 12 微秒，B、C 连续接管上限为 8 批。D 在发送 I/O 线程直接看发布游标，每检查 8、32 或 128 次或命中一次就回到事件循环。每个 I/O 线程只监视一条连接，其他连接保留 V6。读游标和真正取数据分别使用原子观察与原队列接口。仍保留建连、重连、控制命令、部分写与无可用槽位时的原路径。
* [V8 和 V9](../../scripts/path_buffers.py) 的 T1、T4、T8、T16 只限制 XPUB 从空闲恢复后的首次写入，取不到就立即发送。达到上限并不等于队列为空。R2 在接收端留两个备用块，引用计数回到 1 才可换入，仍忙时走正常分配。只在 memory 轮计时，malloc 时间已经包含在取块总时间里。
* [V10](../../scripts/path_pool.py) 的 P 和 L 共用[发送消息池](PathPool.h)与票号队列。P 复制载荷后归还，L 使用最后一份引用的释放回调归还。借用仍有控制块、编码和网络成本。逐条发送计时包含查槽与构造消息，生成线程预编码和等待槽位的时间单列，归还不等于远端收到。

在仓库根目录使用与上文相同的 Python 依赖。先复现一个阶段时也要完成构建和 A/A。程序和动态库由临时目录提供，生产配置和固定依赖保持原样。所有数据阶段串行执行，避免并行编译或其他测试影响结果。

```bash
set -euo pipefail
D=$(mktemp -d /tmp/qpath.XXXXXXXX)
R="$PWD/results/benchmarks/transport/path-$(date -u +%Y%m%dT%H%M%SZ)"
export PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 MPLCONFIGDIR="$D/mpl"
export PYTHONPATH="$PWD/build/e2e-python:$PWD/scripts"
P="$PWD/.deps/arrow-26.0.0/usr/lib/x86_64-linux-gnu"
if [[ -d "$P" ]]; then export LD_LIBRARY_PATH="$P:$P/blas:$P/lapack"; fi
mkdir -p "$R"
bash scripts/build-path.sh "$D" init
python3 scripts/run-mechanisms.py "$D" "$R/aa" screen V3+V6 --reps 1 2 3 4 5
python3 scripts/run-mechanisms.py "$D" "$R/aa" verify
bash scripts/build-path.sh "$D" trace
python3 scripts/run-path.py "$D" probe TRACE REF
bash scripts/build-path.sh "$D" path
python3 tests/test_path_v7.py "$D/path/libzmq.so.5" --csv "$R/v7-checks.csv"
QP_ZMQ_CONFIG="$D/b/third_party/libzmq" python3 tests/test_path_buffers.py
g++ -O1 -std=c++23 -pthread -Iinclude -Itests -Ibenchmarks -Ithird_party/qlib/include \
    -Ithird_party/cppzmq -Ithird_party/libzmq/include tests/path_pool_checks.cpp \
    "$D/path/libzmq.so.5" -Wl,-rpath,"$D/path" -o "$D/check-pool"
timeout 30s "$D/check-pool"
python3 scripts/run-path.py "$D" memory A R2
python3 scripts/run-path.py "$D" screen A B C2 C5 C12 D8 D32 D128 R2 P L T8 REF
bash scripts/build-path.sh "$D" parts

archive_path_rounds() {
    python3 scripts/path_analysis.py "$D" "$R"
    python3 scripts/plot-path.py "$R"
    sha256sum "$R"/*.png "$R/windows.svg" "$R/index.html" > "$D/group.sum"
    python3 scripts/plot-path.py "$R"
    sha256sum -c "$D/group.sum"
    python3 scripts/path_analysis.py "$D" "$R" --prune
}
archive_path_rounds
python3 scripts/run-path.py "$D" parts A D8
python3 scripts/run-path.py "$D" burst A T8 --burst 100
python3 scripts/run-path.py "$D" burst A T8 --burst 1000
python3 scripts/run-path.py "$D" burst T1 T4 T16 D8 D8+T8 --burst 100
archive_path_rounds
```

性能确认时让 A、D8、D128 各占一次首位、中间和末位，避免只按固定顺序比较。均匀组每轮预热 1 秒、测量 4 秒、保护 1 秒，确认组为 3、30、2 秒，持续组为 3、60、2 秒。所有窗口取自[参数表](../config/Transport-path.yaml)。Perf 是独立的 5 秒诊断，不参与其他组的成绩。使用既有的 `sudo -n perf` 权限，缺少硬件计数时可以单独跳过 perf 分组。不要把容器内不能测的事件写为零。

```bash
python3 scripts/run-path.py "$D" perf A D8
python3 scripts/run-path.py "$D" confirm A D8 D128
archive_path_rounds
python3 scripts/run-path.py "$D" sustain A D8 D128
archive_path_rounds
python3 tests/test_path_v7.py "$D/path/libzmq.so.5" --all-budgets --csv "$R/v7-all-checks.csv"
QP_LIB="$D/path/libzmq.so.5" QP_ZMQ_CONFIG="$D/b/third_party/libzmq" python3 -m unittest discover -s tests -p 'test_*.py'
python3 scripts/path_evidence.py "$R" --compress-trace
```

`scripts/path_analysis.py` 复算所有通信和实际发送到 Book 的逐笔分位数，核对 5 个 Parquet 文件及各阶段计数，检查窗口图可重绘。每次先执行上面的绘图与哈希复核，再用 `--prune` 清理本轮临时大文件。未达标、实际发送到 Book 最大延迟至少 1 ms 或迟发 P99.9 至少 1 ms 的轮次保留完整逐笔证据和 Parquet 文件。逐笔时间戳用列差分及 zstd 无损压缩，`latency_compress.restore` 核对 SHA-256 后按原始布局还原。若实验意外中止，不使用部分数据。将未完成目录和日志转移到本次输出的 `evidence/interrupted/` 后用原参数恢复，已成功的同身份轮次会跳过。所有复核完成后只需清理本次单独创建的临时目录 D。

打开 `index.html` 查看中文导读，或用 `python3 scripts/plot-path.py "$R"` 从 CSV 直接重画。图表将 100 微秒写作 100 µs，表内空值表示不适用或没有采集。trials.csv 里各轮各占一行，summary.csv 先在每轮内取最近秩，再分组对达标各轮取中位数。changes.csv 中 median_change_pct 是两组中位数的变化率，median_pair_pct 是各对变化率的中位数。按阶段、负载、突发大小、重复编号匹配，负数表示数值下降。后续细测的批上限组和最初的 A、T8 并非相邻执行，配对不能消除环境漂移，需结合批内同一条曲线相邻位置判断。

segments.csv 记录同一条消息从发送至接收的十段非重叠耗时。脚本按短帧的两字节 ZMTP 头及实际部分写推进量定位覆盖末字节的写调用。每帧顺序必须与外部逐笔记录一致，共用一次接收端 flush 的帧按批尾映射，不要求对端收到时本端已从系统调用返回。仅 additive=1 的段可以求和。slow_mean_us 对应整段通信最慢的同一批 0.1% 消息。decomposition.csv 另按计划到 Book 的最慢 0.1% 选取，不能和前一张表混加。notify_notify_timed 仅计发布主线程在正式序号段触发的 activate_read 命令，V7、V8、V9、V10 的其他计数覆盖整个生命周期。hotspots.csv 是四个通信线程的用户态叶函数采样，未知符号保留，perf-stat.csv 可核对计数窗口、IPC 和运行比例。slow-episodes.csv 在长测中按连续序号列出超过 1 ms 的实际发送到 Book 延迟，每段保留最慢那条的分解及所在调度采样区间。

## 接收端实验 V11、V12

[配置](../config/Transport-receive.yaml)固定每秒 10 万条 MBO、100 个品种、随机种子 42。两个进程同机 TCP 回环，使用 XPUB 的订阅就绪确认和 NODROP。实验保留完整的 Feed、Book、Writer、Metrics 和五类 Parquet 读回。跨主机连接方式保持不变，不能据此推断跨机时延或普通 PUB 在任意负载下都不会丢帧。

[构建脚本](../../scripts/build-receive.sh)在独立临时目录复用 V7D128，发送 I/O 线程每轮最多观察发布游标 128 次，接收 I/O 线程零超时查询 epoll，Feed 使用非阻塞接收与 PAUSE。REF 为保留的上一版实验库。D128 和 AA 是同一新库关闭接收优化后的两个名称，前后运行测量短期波动。每轮都核对运行时两进程的共享库及线程身份。下列简称仅用于本实验。

* [V11](../../scripts/rx_handoff.py) 的 B 在专用 SUB 的唯一活动管道读空时保留通道的可读资格，接收端继续观察发布游标。C8、C32、C128 还会在空转期间减少信箱检查，最多连续跳过 7、31、127 次。阈值是次数，不保证墙钟时间。真正消费仍走原来的队列、过滤与流控。查询 ZMQ_FD 后永久退出该 socket 的特殊接收路径。阻塞接收、多个管道、分段消息的后续帧和关闭继续走原流程。
* [V12B](../../scripts/rx_tcp.py) 的 T1、T4 在 epoll 返回空时，对一条已建立的 SUB 连接试读至多 1 或 4 次，成功立即解码，读空复用尚未写入的缓冲区。在控制台上这些名称代表接收试读，和之前 V8 的发送批上限无关。V12C 的 F1、F4 只在成功读完一块并处理后尝试继续读，读空即停，仅在确认突发会涉及多次读取时测试。两种方式互斥。其他连接不接管，暂停读取、断开、重连与错误回到原有事件处理。
* [V12D](../../scripts/rx_interest.py) 是条件诊断。若覆盖帧尾的写调用在写入至读完中占比较大，两组都在处理普通事件后做相同的有界试读。IOn 正常登记 EPOLLIN，IOff 只在稳定的目标连接屏蔽内核可读关注，流控逻辑不变。此处同时影响内核就绪维护和事件返回，不把差异归给单个函数。这组和 [逐笔分段](../../scripts/rx_probe.py)、Perf 都不参加正式排名。

从根目录执行，使用上文相同的 Python 科学计算环境。把已有 NumPy、Matplotlib、Pillow 的路径放在 PYTHONPATH。系统已安装时不需要 build/e2e-python。脚本不会下载依赖或安装字体。

```bash
set -euo pipefail
export OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$PWD/build/e2e-python:$PWD/scripts${PYTHONPATH:+:$PYTHONPATH}"
D=$(mktemp -d /tmp/qrx.XXXXXXXX)
R="$PWD/results/benchmarks/transport/receive-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$R"
bash scripts/build-receive.sh "$D" init
bash scripts/build-receive.sh "$D" rx
python3 tests/check_rx_paths.py --lib "$D/rx/libzmq.so.5" --output "$R/control-checks.csv"
bash scripts/build-receive.sh "$D" parts
python3 scripts/run-receive.py "$D" "$R" smoke D128 C128+T4 B+F4
python3 scripts/run-receive.py "$D" "$R" aa D128 AA REF
python3 scripts/run-receive.py "$D" "$R" parts D128
for b in 100 1000; do
  python3 scripts/run-receive.py "$D" "$R" parts D128 --burst "$b" --reps 1
done
python3 scripts/run-receive.py "$D" "$R" screen D128 B C8 C32 C128 T1 T4
```

短测每组预热 1 秒、测量 4 秒、保护 1 秒，三次独立重启。试跑只测 1 秒。用 `rx_decision.pick` 先按发送至 Book 的 P99.9 中位数是否超过基线 5% 分档，档内选发送至 Book 均值更低的方案。选人不等于验收。下面是本次考察的预算。复现相同组合时保持 H、T 不变。若改为根据新机器选人，请把下面的变量改成脚本在新数据上选出的值，且使用新的结果目录。

```bash
python3 -c 'import sys,pathlib,rx_decision,path_analysis;print(*rx_decision.pick(path_analysis.audit.read(pathlib.Path(sys.argv[1])/"summary.csv")))' "$R"
H=C128
T=T1
bash scripts/build-receive.sh "$D" interest
python3 tests/check_rx_paths.py --interest --lib "$D/interest/libzmq.so.5" --output "$R/interest-checks.csv"
python3 scripts/run-receive.py "$D" "$R" confirm D128 "$H" "$T" "$H+$T"
python3 scripts/run-receive.py "$D" "$R" sustain D128 "$H" "$H+$T"
python3 scripts/run-receive.py "$D" "$R" parts D128 "$H" "$T" "$H+$T" --reps 4 5 6
python3 scripts/run-receive.py "$D" "$R" parts IOn IOff
```

正式对照预热 3 秒、测量 30 秒、保护 2 秒。四个区组轮换出场顺序，令每个版本都占过第一至第四位，且每两种版本都相邻运行过。持续验证正式计时 60 秒，单独列出。诊断均匀输入的第 1 至 3 轮仅定位基线，第 4 至 6 轮交错运行四个版本，分段图只使用后者。突发按整批相同的计划时刻计算，最慢分位对应的行情在不同边界可能不同，不能相加。实际发送起点在调用发送封装之前，Feed 终点在接收完整帧之后、业务解码之前，Book 终点为订单簿操作完成。测量窗口按计划序号选取，晚到也保留；窗口实际完成速率单独计算。

主动试读让下一次取块提早，正式轮观察到解码器新分配明显增多。补充诊断固定 C128+T1，单独开关上次的 R2，允许解码器保留两个备用块，引用尚未释放则回到原分配逻辑。四对短测交替改变先后顺序，不和 30 秒正式成绩合并。每批 100 或 1,000 笔的突发测试保持总速率不变。每档突发各三轮。另将基线、交接优化、组合各复测两轮，第二轮反序。Perf 单独采用 3 秒预热、5 秒统计和 2 秒保护，只给四个通信线程附加计数器和用户态叶函数采样，不计入速度比较。

```bash
python3 tests/check_rx_paths.py --pool --lib "$D/rx/libzmq.so.5" --output "$R/pool-checks.csv"
python3 scripts/run-receive.py "$D" "$R" pool C128+T1 Pool2
for b in 100 1000; do
  python3 scripts/run-receive.py "$D" "$R" burst D128 "$H" "$T" "$H+$T" F1 F4 --burst "$b"
done
python3 scripts/run-receive.py "$D" "$R" repeat D128 "$H" "$H+$T"
python3 scripts/run-receive.py "$D" "$R" perf D128 "$H" "$T" "$H+$T"
```

用单独的临时目录串行跑完，避免同时争抢 CPU。运行时通过两个进程的 maps 核验实际加载的 libzmq。后续检查仍需临时构建，切勿提前删除。Perf 依赖本机已有的 sudo 非交互权限和内核事件支持。无法采集的事件按 N/A 处理。每轮都有 10 万条初始建簿记录，随后是预热、测量和保护。三段及建簿输入全部参与数据校验。正常轮核对完整文件、逐笔排序统计、窗口 CSV 重绘之后移除大文件。发送至 Book 最大值或发送迟到 P99.9 达到 1 ms、速率偏差超过 1% 或非正常轮次，保留证据。原始证据不放进图表压缩包。

```bash
QR_HANDOFF_LIB="$D/rx/libzmq.so.5" QP_LIB="$D/rx/libzmq.so.5" \
  QP_ZMQ_CONFIG="$D/b/third_party/libzmq" python3 -m unittest discover -s tests -p 'test_*.py'
python3 tests/test_path_v7.py "$D/rx/libzmq.so.5" --all-budgets --csv "$R/tx-checks.csv"
python3 scripts/rx_audit.py "$D" "$R"
python3 scripts/plot-receive.py "$R" --font "$D/zh.otf" --bold "$D/zh-bold.otf" --package
```

本次绘图用临时的 [Noto Sans CJK SC Regular](https://github.com/notofonts/noto-cjk/blob/main/Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Regular.otf)，SHA-256 为 `2c76254f6fc379fddfce0a7e84fb5385bb135d3e399294f6eeb6680d0365b74b`。粗体使用[同系列 Bold](https://github.com/notofonts/noto-cjk/blob/main/Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Bold.otf)，SHA-256 为 `b5f0d1a190a7f9b43c310a8850630af12553df32c4c050543f9059732d9b4c0a`。请把上面的字体路径换成本机文件，系统已有支持的中文字体时可以省略 `--font` 和 `--bold`。运行最后一条重绘只需要表格、Python 绘图环境和项目脚本，加上 `--package` 还需保留逐窗图 windows.svg。它在另一空目录只用 CSV 再绘制一遍 PNG 和 HTML，对比字节、检查页面链接、逐项解压核对。解压 charts-and-data.zip 后用浏览器打开 index.html。通过审核后可以清理本次 mktemp 创建的 D 目录，保留 R。

读表时可直接打开面向电子表格的 comparison-zh.csv，或用保留完整精度的 milestones.csv 比较三种时长和轮次，不同阶段不合并。trials.csv 的一行代表一次独立启动。summary.csv 按有效轮数取各项中位数，初步定位的 D128 分段轮另列为 locator。ms_count 是所有有效轮超过 1 ms 的条数之和，worst_send_book_us 和 worst_comm_us 是跨轮最大值。原有 max_us 和 send_book_max_us 为各轮最大值的中位数。paired.csv 先在同阶段、同负载、相同轮次内做对比，changes.csv 对这些变化率取中位数。interaction.csv 展示四个版本中各自减少的微秒数及同时开启后的差异。A/A 短测和相邻 30 秒基线的绝对相对差分别取中位数，两者中较大者是 noise.csv 的波动参考。均值至少在四对中的三对下降且变化中位数超过参考波动才记作 improved，尾部波动超过 5% 标为 noisy，CPU 用绝对百分点比较。这些是本机筛查条件，不能作为置信区间或上线保证。

operations.csv 中激活、信箱、试读、备用块计数覆盖完整生命周期。命中率按试读调用次数计算，覆盖率按字节计算，分配率按取块次数计算。逐帧探针另开进程，reads.csv 的 source 为 -1 时是合计，0 是普通入口，1 是就绪事件，2 是主动试读，3 是读后追读。一个读调用可能对应多条消息，按覆盖帧末字节的调用匹配。detail.csv 的 write_span 和 read_span 可重叠，不能相加。flush_fetch 从接收端开始发布计到 Feed 从内部管道取出，包含发布工作。slow-episodes.csv 按发送到 Book 超过 1 ms 的连续序号分段。stalls.csv 只对同一批慢行情逐条分解耗时，两个阶段各自超过该条总时间 90% 才归到对应一列。incident.csv 保留两个局部窗口，调度采样与异常时间接近只能支持关联。

每轮突发都从计划发送到 Book 完成最慢的千分之一中取相同序号，burst-tail.csv 按其实际条数加权求分段平均。发送前的等待含批内串行发送开销，也可能含发送线程调度与上游背压。CPU 图中控制信箱次数按全生命周期平均，主动上下文切换按正式窗口的线程计数换算，不能用其中一项替代另一项。

### 固定发布端，验证 Qbook 接收优化

本组版本号仅用于本组。每轮都让原版 XPUB 模拟器独立运行，发布进程加载补丁前冻结的 libzmq 4.3.5。双方都使用构建脚本在改动发布器之前冻结的 oldexe。每轮从两个进程的 /proc 映射检查库路径，保留 SHA-256。所有版本使用同机 TCP、完整 MBO 服务、100 品种、种子 42、原生产队列和批大小。监控端点沿用实验框架的独立 IPC 地址。发布端使用 XPUB_NODROP，不能据此保证外部 PUB 不丢消息。

Baseline 用原库和生产阻塞策略。V1 只把 Feed 改成非阻塞接收加 PAUSE。V2 在 V1 上启用接收 I/O 零超时轮询以及单通道读空保持活跃，连续空读最多跳过 127 次控制信箱检查。V3 在 V2 上允许空轮询后对单连接主动试读一次，包括读空时的缓冲复用。V2、V3 需要 libzmq 实验补丁，不能通过只改业务层配置启用。所有性能值都来自带相同基本计时点的实验服务。另开 --queue 诊断时增加计时点，避免混入主表。

```bash
set -euo pipefail
export PYTHONPATH="$PWD/build/e2e-python:$PWD/scripts${PYTHONPATH:+:$PYTHONPATH}"
export OPENBLAS_NUM_THREADS=1 PYTHONDONTWRITEBYTECODE=1
D=$(mktemp -d /tmp/qgate.XXXXXXXX)
R="$PWD/results/benchmarks/transport/gate-$(date -u +%Y%m%dT%H%M%SZ)"
export MPLCONFIGDIR="$D/mpl"
mkdir -p "$R"
bash scripts/build-receive.sh "$D" init
bash scripts/build-receive.sh "$D" rx
python3 scripts/run-gate.py "$D" "$R"
python3 scripts/run-gate.py "$D" "$R" --queue
python3 tests/check_gate_controls.py --original "$D/original/libzmq.so.5" --rx "$D/rx/libzmq.so.5" --output "$R/controls.csv"
python3 scripts/audit-gate.py "$D" "$R"
python3 scripts/gate_storage.py "$D" "$R"
python3 scripts/plot-gate.py "$R" --font "$D/zh.otf" --bold "$D/zh-bold.otf" --package
```

绘图前将上节的两份字体放到示例位置，或改用本机路径。正式测量时避免并行跑其他负载。实验分组、次序、预热、测量与保护秒数在 experiment.json 的 cases 中，每个顺序串的 0 到 3 依次代表 Baseline 到 V3。各轮重启发布与接收进程，10 万条建簿记录单独核验。先看 checks.csv 的状态及超时条数，再对照 trials.csv 各轮和 summary.csv 有效轮次中位数。paired.csv 只匹配同工况、同轮次，延迟改善为正，CPU 增量单位为百分点。低负载每个 100 ms 窗仅 100 条，窗口 P99.9 留空。两轮持续实验不应据此推断长期分布。

mean_us 从调用发送函数前计至 Feed 收齐消息，send_book_mean_us 的终点是订单簿更新完成，plan_bookmean_us 还包含模拟器发送前的等待。receiver_cpu 统计 Qbook 整个进程，total_cpu 还包含模拟器，每个逻辑 CPU 为 100%。slow.csv 保留实际发送至订单簿超过 1 ms 的逐条时间及各轮两种边界的最大值样本，时间相对预热开始。单轮慢表超过一万行时，CSV 仅保留两个极值，packed_slow 标明完整行数。原表保存在 evidence/轮次/slow.delta.zst，使用 latency_compress.restore 及相邻的 JSON 元数据还原后 reshape(-1, 4)，列顺序为序号、发送、接收和订单簿更新时刻。schedule.csv 的线程就绪等待按正式测量开始对齐，采样时间与窗口边界并不完全一致。两个现象同时出现只能表明相关性。queue.csv 独立记录成功入队调用前后两个时间点，真实发布时间落在两者之间，消费者可能早于调用返回就拿到消息。controls.csv 是控制路径测试结果，耗时包含 Python 协调开销。

在五个文件读回和延迟统计复核后，脚本清理有效轮的二进制时间戳和 Parquet。验收与重绘完成后可清理本次新建的临时目录，清理前先另存任何无效或出错轮次的证据。使用保留的 CSV 重绘无需旧构建。
