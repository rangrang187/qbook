# qbook MBO 端到端实验

先打开 [实验配置](config/E2E-baseline.yaml)，再看 [编排器](../scripts/run-e2e-benchmarks.py) 的 `run()`。一次调用只跑指定阶段。每轮启动两个进程，使用独立目录，退出后再启动校验进程，避免读回与正式计时抢 CPU。历史 V5 的参数、入口和结果保持独立。

## 从一条订单读懂实验

| 顺序 | 源码和入口 | 这一步记录什么 |
|---|---|---|
| 1 | [MarketGenerator.cpp](e2e/MarketGenerator.cpp) 的 `Plan/Next` | 从固定种子生成有效的 MBO 事件。实际帧编码复用 [FeedEncoder.h](../tests/support/FeedEncoder.h)。 |
| 2 | [Publisher.cpp](e2e/Publisher.cpp) 的 `Publish` | XPUB 监听本机随机 TCP 端口，确认订阅后发初态，等服务追平后按绝对时刻发送。每次记录进入和离开 send 的时间。 |
| 3 | [ServiceTrial.cpp](e2e/ServiceTrial.cpp) 的 `Run` | 从生产 YAML 副本加载参数，仅替换网络端点与输出目录。调用真实 [RunServiceImpl](../src/Service.cpp)，启动 Metrics、Writer、Book、Feed。 |
| 4 | [WriterThread.cpp](../src/Threads/WriterThread.cpp) 的 `Consume` | 复用已有的 after_add，在 Add 及计数更新后记录事件序号和时间。快照不占原始行情序号。 |
| 5 | [ParquetWriter.cpp](../src/ParquetWriter.cpp) 的 `Flush` | 每次 WriteTable 成功返回后记录所属文件、行数和时间，包含 Close 触发的尾批。 |
| 6 | [ServiceTrial.cpp](e2e/ServiceTrial.cpp) 的 `InspectAfterJoin` | 所有线程结束后检查存储、索引、价位和链表，导出最终订单与前驱。先关闭服务再允许发送器保存时序，避免干扰 Close。 |
| 7 | [Validate.cpp](e2e/Validate.cpp) | 重生成行情，用独立的标准容器模型计算价位、优先级和快照，核对最终订单及 FIFO。复用 V5 五文件 schema、ZSTD 和字段检查，逐行核对序号和全部业务字段。 |
| 8 | [离线统计](../scripts/analyse-e2e-benchmarks.py) 和 [绘图](../scripts/plot-e2e-benchmarks.py) | 关联时间戳、校验批次、计算分位数，保留每轮统计与原始证据。 |

### 保持生产路径

新目标 `qbook_e2e_bench` 使用真实的协议、Feed、Book、Metrics 和订单簿库。CMake 只对这个目标的 Service、Writer 和 Parquet 实现启用 `QBOOK_E2E_PROBES`，生产入口没有额外的事件字段、排序或探针。配置固定为两队列各 16384、batch_rows 1024、快照 3000 ms、指标 100 ms。保持默认调度，不绑核。服务侧是进程内四阶段组装，发送器在同一虚拟机上单独运行，结果不包含外部网卡和交易所网络。

生成器用 mt19937_64 和种子 42。每品种双侧各 20 档、每档 25 张限价单，共 100 个品种、10 万张初始订单。按 100 条一组打乱，每组 35 条新增，15 条同价修改，5 条改价，30 条全撤，5 条部分撤，5 条单侧全成和 5 条单侧部分成交。每次完全移除与一次同品种新增配平，热度按概率给前 20 品种约 80% 流量。成交由外部行情指明单侧活订单，另一 ID 为 0。该合成负载没有拟合某个交易所的历史分布，也不自行撮合。修改这组冻结参数需要同时更新生成器、配置身份和检查。

### 复现准备

从仓库根目录运行。本机复用已有 Release 缓存。干净构建时先按 [V5 构建说明](README.md) 配置四项能力、BUILD_TESTING 和 Release。Arrow 和 Parquet 的 CMake 路径要指向实际 26.0.0 安装位置。本机缓存使用 .deps/arrow-26.0.0/usr/lib/x86_64-linux-gnu/cmake 下的两个包。

```bash
cmake --build build/release --parallel 4
ctest --test-dir build/release --output-on-failure --no-tests=error -j 4
build/release/qbook_e2e_bench check
# 本机已安装在下述独立目录，首次在干净环境复现时才执行安装。
python3 -m pip install --only-binary=:all: --target build/e2e-python -r benchmarks/e2e/requirements.txt
export PYTHONPATH="$PWD/build/e2e-python" OPENBLAS_NUM_THREADS=1 MPLCONFIGDIR="$PWD/build/e2e-mpl"
python3 -m unittest discover -s tests -p 'test_analyse*.py'
```

### 只做校准、短试跑与开销对照

每次运行创建新目录。分析和绘图也拒绝覆盖同名输出。执行时不要并发编译、采集 perf 或启动其他负载。

```bash
set -euo pipefail
r=results/benchmarks/e2e/$(date -u +%Y%m%dT%H%M%SZ)
for phase in calibrate smoke pilot overhead; do
  python3 scripts/run-e2e-benchmarks.py "$phase" --output "$r/$phase"
  python3 scripts/analyse-e2e-benchmarks.py "$r/$phase" --output "$r/$phase.json"
done
python3 scripts/plot-e2e-benchmarks.py "$r/pilot" "$r/pilot.json" --output "$r/plots"
```

| 阶段 | 负载和目的 |
|---|---|
| calibrate | 轻量 SUB 逐条解码、核对序号。1 秒预热、3 秒测量，六档加 120 万条/秒。只证明短窗内生成和接收能力。 |
| smoke | 1 万条/秒，1 秒预热、2 秒测量、1 秒保护。检查真实服务、文件和统计。 |
| pilot | 1 万、10 万、50 万条/秒，各 1 秒预热、4 秒测量、2 秒保护。估算空间和检查时钟。 |
| overhead | 50 万条/秒，1 秒预热、2 秒测量、1 秒保护。三轮按 ABC、BCA、CAB 轮换。A 不记录逐笔时间，B 记录时间，C 再采资源。三组都做服务启动、结束观察、文件和状态校验。 |

正式阶段必须单独选择 `formal`，不会从上述脚本自动进入。负载为 1 万、5 万、10 万、20 万、50 万、100 万条/秒，各 5 轮，每轮 10 秒预热、60 秒测量、另加 2 秒同速保护窗。保护窗使窗口末尾未凑满的批次继续按原速写入。所有测量窗内事件都会追踪至完成，若有等到 Close 的事件，在 tail_after_close 中单列。相邻稳定档与过载档之间使用独立的 `refine --rates` 指定速率。正式前先核实总容量和测量标准，逐轮磁盘检查不能代替全程容量规划。

### 轻量基线和空间管理

完成复现准备后，在仓库根目录执行下列命令。配置文件 [E2E-baseline.yaml](config/E2E-baseline.yaml) 中的 `light` 保留六档负载，每档独立运行三次。每轮 5 秒预热、15 秒测量、2 秒同速保护。18 轮共测量 8370 万条事件。短窗口适合比较同机版本表现，不能据此确定长期稳定容量。

```bash
set -euo pipefail
r=results/benchmarks/e2e/light-$(date -u +%Y%m%dT%H%M%SZ)
python3 scripts/run-e2e-benchmarks.py light --compact --output "$r"
python3 scripts/analyse-e2e-benchmarks.py "$r" --output "$r/analysis.json"
python3 scripts/plot-e2e-benchmarks.py "$r" "$r/analysis.json" --output "$r/plots"
```

默认保留原始文件。显式传入 `--compact` 后，[清理脚本](../scripts/compact-e2e.py) 在每轮结束并通过校验后计算统计量，保存直方图、500 个绘图分位点和 SHA-256 校验和到 `compact.json`。C 模式还会在独立临时目录重绘单轮曲线。确认成功后仅清理该轮的 `send.bin`、`add.bin`、`final.txt` 和五个 Parquet 文件，名称和大小写入 `cleanup.json`。异常轮保留原始数据。分析或清理出错时先检查日志和目录，勿覆盖原轮次。

分析器会自动校验并读取精简结果。用新的输出文件名和绘图目录重复最后两条命令即可重绘。查看 `plots/overview.png` 和 `plots/trials.csv` 时注意，图表展示全部可测轮次，`analysis.json` 的 summary 只包含所有重复均有效的档位。删除逐笔数据后无法重新核对 Parquet 内容、重新划分测量窗口或精确计算未保留的分位数。

### 对照原始数据阅读结果

每个阶段的 environment.json 保存命令、CPU、内核、亲和性和哈希，changes.patch 保留本地跟踪文件的差异，仅在本机留存。每轮目录命名为“速率-重复编号-模式”，含生产配置副本、日志、trial.json 和五个 Parquet 文件。CHECKED 表示运行与数据检查结束，实验有效性另看分析 JSON。

* 关联键为全局 seq。预置的 100000 条初始订单参与文件写入和正确性验证，不纳入时延。二进制数组下标 i 对应 seq = 100001 + i。计划发送时刻是 origin + floor(i × 10⁹ / rate)，同机 CLOCK_MONOTONIC 纳秒。协议 event_ns 是合成交易所时间，recv_ns 使用系统时间，不参与测量相减。
* send.bin 每条两个小端有符号 64 位数，分别是 send 开始与返回。add.bin 每条一个小端无符号 64 位数，高两位 0、1、2 分别表示订单、成交、撤单，低 62 位为 Writer 添加完成时间。按各文件内的行序展开 batches.csv，再跳过 orders 的 100000 行初态。先关联全部事件，再截取测量窗。同步模式的满批触发者在 Add 内部执行 WriteTable，异步模式由后台按顺序写入。定时交批可使中间行组不足 1024 行，分析器按 service.csv 的三项时限逐文件检查，旧记录仍按满批规则校验。两种延迟都从实际 send 开始算，scheduled_us 另计发送迟到。WriteTable 返回不保证断电持久性。
* metrics.csv 约每 100 ms 从原子指标估算 decoded−book 和 book−added。差值含在途事件、排除快照，偶尔可能为负。另查 sent−added 了解网络侧在途压力。资源脚本每约 500 ms 采 /proc 和块设备计数，统计时只选起止均位于测量窗口的区间。CPU 100% 表示一个逻辑 CPU。进程写入归账与设备实际写入分别展示，共享设备及页缓存会影响短窗口。
* service.csv 包含停止、各阶段 join、Close、返回时间和导出检查耗时。shutdown_ms 从观察停止到返回扣除单独计量的检查耗时，drain_ms 为最后 Send 返回后等待最后 Add 的时间，下限 0。对照的 cpu_ns_per_event 为初态追平到全部 Add 被协调线程观察到的进程 CPU 时间除以预热、测量和保护总事件数，不包含发送器 CPU。total_s 含协调线程约 10 ms 轮询误差，不可当作单条延迟。
* compression.csv 的比率为 Parquet 列块编码后未压缩字节除以压缩字节。实际磁盘预算使用 bytes 列，加二进制时序、校验和日志，另留余量。在线生成缓冲为 65536 帧，时间戳按轮预分配。离线读回复用 V5，整轮 Arrow 表会驻留内存。最高档正式实验的内存峰值仍须留出余量。
* 分位数使用最近秩，保留每轮 mean、P50、P95、P99、P99.9、max 以及各轮统计的中位数、均值、范围、标准差和 CV。吞吐按固定时间窗计算，可能因边界在途事件略高或略低于输入速率。逐秒发出偏差超过 1% 或末秒相对首秒发送迟到中位数增长超过 1 ms 时标记 INVALID 或 OFF_TARGET。对 C 组，输出偏差超过 1% 或首尾五个样本的积压中位数增量超过 max(128, 目标速率 × 0.01 秒) 标记 SATURATED。这些是试验筛查阈值。结合各轮曲线检查持续漂移，不能用单轮 VALID 宣称最大可持续容量。异常退出保留原目录和日志。

