# Qbook 行情延迟实验

从仓库根目录执行，沿用 benchmarks/E2E.md 的 Release 环境和 Python 绘图依赖。生产库不改动，generate.py 只在构建目录写实验副本。原始配置见 benchmarks/config/Latency-baseline.yaml 和 E2E-baseline.yaml。周期、容量、压缩和默认调度不变。

```bash
cmake -S . -B build/release -G Ninja -DCMAKE_BUILD_TYPE=Release -DQBOOK_BUILD_PIPELINE=ON -DQBOOK_BUILD_PERSISTENCE=ON -DQBOOK_BUILD_SERVICE=ON -DQBOOK_BUILD_BENCHMARKS=ON
cmake --build build/release -j 7 --target qbook_e2e_bench qbook_latency_timing qbook_latency_component qbook_latency
export PYTHONPATH="$PWD/build/e2e-python:$PWD/scripts" OPENBLAS_NUM_THREADS=1 MPLCONFIGDIR="$PWD/build/e2e-mpl"
r=results/benchmarks/latency/pilot-$(date -u +%Y%m%dT%H%M%SZ)
for phase in micro pilot diagnose check explore narrow repeat; do
  python3 scripts/run-latency.py "$r" "$phase" || exit 1
done
python3 scripts/latency_analysis.py "$r"
python3 scripts/latency_microplot.py "$r"
python3 scripts/latency_plot.py "$r"
python3 scripts/latency_report.py "$r"
ninja -C build/release -t clean
```

最后三个绘图命令只需要摘要、微测 CSV 和已导出的调用栈资料。diagnose 单独附加到 Book TID，依赖可用的 sudo perf。正式轮使用独立新目录执行 formal，拐点细测用 refine --rates，长窗复核用 confirm --rates，每个阶段使用新目录，先确认容量和输入上限。短测与长测分开解释。最慢档样本不足时高分位留空，即使有值也要检查尾部样本数。

Trace.cpp 中 T2 为 Receive 返回，T10 为 Apply 返回。market 是 T10−T2，排除 ZeroMQ 和 Writer。入队发布时间在最后一次成功尝试的两个探针之间，分解图取等待下界，余量归入 other。详细模式采集等待区间。Book 空队列时沿用生产版本的 PAUSE 轮询，不逐次记录自旋，只有旧版休眠数据会显示 book_idle 关联统计。sampled 在每 16 条中随机保留一条详细路径，仍有逐条读时开销。触发 Flush 的 Add 可晚于对应 WriteTable 返回，文件关闭和断电持久性另论。burst 是每组同一计划发送时间，统计追平时间，不能推断持续高峰后的稳态恢复。

本次试跑先读取所有时序再逐轮精简。后续脚本将自动核对摘要并重绘预览后清理正常大文件。异常轮保留原始证据。latency_compress.py 可对过载时序无损压缩，逐项调用 restore(path,meta) 返回原始 uint64 数组，meta 是相应 delta.json 解析结果。首轮 125 万及 135 万通过吞吐筛查后已精简，后续增加 P99 超过 1 ms 的保留规则，并各补跑一轮。overlap 目录为作废的首批校准与组件数据，不参与结果。
