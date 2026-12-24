# Writer 实验从哪里开始看

一条成交等了很久才写进文件，可能是 Writer 没发现它，也可能是那一批还没凑齐，或者后台还在写上一批。我们分别记下从队列取走、追加到 Arrow、交给后台、开始写和写完的时间。要判断这些改动有没有影响交易决策，还要回头看 Feed 收到行情到 Book 更新完成的延迟。Writer Add 成功只表示前台接受了记录，批写回调也不保证数据已经安全落盘。

在仓库根目录用 Linux、C++23、Ninja、Release 和项目固定的 Arrow / Parquet 26.0.0 运行。Python 需要 NumPy、Matplotlib 和 Pillow。部分脚本会在临时目录安装 Excel 工具并下载校验过的中文字体，也可以事先提供依赖和 QW_FONT。每轮会写真实 Parquet 文件，并占用数 GB 临时磁盘和内存。结果留在本机 results/benchmarks 下面，脚本只在构建目录生成插桩副本。

先看 `bash benchmarks/writer_study/reproduce.sh combo`。这里把空队列时休眠或自旋、同步或后台写入交叉组合。自旋让空闲线程更早看到下一条行情，但碰上正在压缩上一批数据的线程，改变空闲时的行为就不够了。无参数运行可以查看最早的拆分实验。把参数换成 `stages` 会深入分析订单批次的 WriteTable，目录里的 stage_history.csv 只保存三个历史对照的汇总值，供没有旧实验目录时绘图。

接着运行 `bash benchmarks/writer_study/codec_reproduce.sh`。序列号和时间戳几乎不重复，每批都为它们创建字典会额外耗费 CPU。先用同一批订单逐列试验，再用真实服务检查收益能否保留下来。V9 指这里选出的订单编码方案，加上前台自旋和单批后台写入。这里的 V9 是实验编号。

最后用 `bash benchmarks/writer_study/next_reproduce.sh --service` 比较撤单和成交的列编码、前后台能交接几批以及什么时候提前交批。新环境从这一命令开始即可。脚本会创建结果目录的父目录，如果本次结果目录已经存在则停止，避免覆盖。省略 --service 的完整回放还需要 next_codec.py 中指定的两份历史积压样本，这些本机原始数据没有上传。用 `bash benchmarks/writer_study/next_reproduce.sh --redraw 结果目录` 可以从带逐轮归档的原目录核验并重绘。

读图时建议把 00 的统计总览和 19 的逐轮比较放在一起。平均写入更快，仍可能有少数批次停顿到足以让队列塞满。11 和 20 分别展示两次长测，21 只在有足够细粒度的队满证据时生成。各版本里的 K 表示已交出、还没处理完的批次数上限，包含正在写的那一批。K 为 0 沿用原来的单批机制，K 为 1 用新机制做单批对照，K 为 2 或 4 仍然只有一个后台线程。

想找出偶尔一次长停顿发生在哪里，可以在仓库根目录运行 `bash benchmarks/writer_study/tail_reproduce.sh`。它会新建结果目录，串行跑同机 Release 服务，结束后清理这次的临时构建。每秒 125 万条的主比较中，A 是 V9，B 把编码和压缩策略扩展到撤单及成交，C 换为计数式单批交接，D 和 E 允许两批和四批在途，F 再对三类行情启用 10 ms 交批检查。每组预热 5 秒，测 60 秒，保护 2 秒，三轮顺序交错。实际分支的默认 Writer 与候选 Writer 另跑，两个模式的 Feed 都用 low_latency。其他诊断分别观察线程 CPU、普通文件与内存文件、同一批记录重新写入时的耗时。有可用的 `sudo -n perf` 时会附加独立的线程计数和热点采样。试验会占用数 GB 临时空间，建议在空闲机器上运行。

已有完整结果目录时，`bash benchmarks/writer_study/tail_reproduce.sh --redraw 结果目录` 会从本地统计表和时序重画图片、生成 Excel 与压缩包。把 `--redraw` 换成 `--audit` 可从归档重新核对批次、队满、慢行情、线程计数和离线回放的统计。重新核对使用保留下来的时间戳和读回结果，每轮完整 Parquet 文件只在第一次实验时读回校验。压缩包用于查看图表和数据，重新核查需要本地结果目录。历史复查默认读取 `results/benchmarks/writer-next`，没有时只分析本次实验。
