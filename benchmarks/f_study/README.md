# Writer F 的三组完整服务对照

从仓库根目录运行，基准是 3b07bed 的 config/config.yaml。每组共用同一份带时间戳的服务副本和同机 TCP 发送器。只在 build/f-research 生成变体。文件合并使用 64 KiB 缓冲并在每一批完成前 Flush。pair2 把 Book 放在 CPU 2，Writer 两个线程避开 2 和 6，依赖本机的拓扑。lookup 在原订单簿内部复用查找结果。线程位置、定时周期、处理内容都可以从每轮配置和 sched.csv.gz 复核。

已有数据保存在 results/benchmarks/f-study，重新测量应先选用干净工作区，避免同名轮次被当成断点跳过。依赖与 benchmarks/latency 相同，绘图另需 openpyxl 和 Pillow。setup.sh 显式选择本机已有的 Arrow 和 Parquet 26.0.0。以下命令按顺序执行，运行期间不要在同一台机器上启动另一组测量。

```bash
set -eu
s=benchmarks/f_study
d=results/benchmarks/f-study
test ! -e "$d"
mkdir -p "$d/book"
export OPENBLAS_NUM_THREADS=1 PYTHONPATH="$PWD/build/e2e-python"
bash "$s/setup.sh"
python3 -B "$s/build.py"
work=$(mktemp -d)
for stage in compile test run report; do python3 -B "$s/book.py" "$stage" "$work" "$d/book"; done
rm -rf -- "$work"
{ git rev-parse HEAD; uname -a; lscpu; ldd build/f-research/variants/F/service; python3 -B "$s/io.py"; } > "$d/environment.txt"
python3 -Bu "$s/run.py" smoke screen
python3 -Bu "$s/follow.py" combine+lookup+pair2 1250000 matrix contrast diagnose
python3 -Bu "$s/gaps.py" &
observer=$!
python3 -Bu "$s/follow.py" combine+lookup+pair2 1250000 long
touch build/f-research/monitor-done
wait "$observer"
python3 -Bu "$s/queues.py"
rm -f build/f-research/monitor-done
bash "$s/repeat.sh"
bash "$s/render.sh"
```

每轮按正式窗口内的计划序号追踪到对应批次完成，保护窗口不截断慢行情。正式读回还覆盖建簿、预热、保护窗口、快照和最终状态。临时逐笔数组用 memfd 存储，进程意外退出时会丢失，须隔离未完成目录并重跑。配对先比较逐秒发送和全窗口各阶段速率与目标的误差是否在 1% 内，再检查末秒发送迟到中位数相对首秒是否增长超过 1 ms。每秒都达标仍可能有短时停顿。实验后用 comparison.csv 同时查看达标配对和全部配对，避免单独剔除较慢一边。若有异常，原轮次仍在 trials.csv。详细探针、Perf 及内存文件仅用于诊断。实际首轮筛查只保存整条路径统计，按文件的逐笔拆分和慢行情的前序在途量自 matrix 起保留。gaps.py 在服务退出后的 verify 阶段读取长测时间戳，只有更早的序号均已完成且本条已经到达的部分，才计入相邻两次更新的停顿。

重绘时只需要 Python 依赖和结果目录，运行 bash benchmarks/f_study/render.sh。图里的整体延迟终点是对应批次成功交给操作系统，不含 fsync 或文件关闭。各阶段单独计算分位数。
