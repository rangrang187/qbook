# Qbook 版本记录

## 0.6.0 · 2026-12-23

在 [config/config.yaml](config/config.yaml) 增加 `receive_mode`，仅控制行情接收端。省略时仍使用 `standard`。切换模式后重启服务，在 `service_start` 日志中核对版本和模式。两个模式共用同一个服务程序，切换无需重新编译。

`standard` 保留阻塞接收。`low_latency` 引入接收实验 V3 的策略，Feed 与独立的 ZeroMQ I/O 线程持续轮询，单管道读空时观察发布游标，满足条件的 TCP 连接在空轮询后主动试读一次。Feed 在每次读空后检查停止和故障。空闲时需要额外预留约两个逻辑 CPU。延迟收益随负载和调度变化，高负载、突发流量和跨机环境仍需分别验证。

原有的 ZeroMQ PUB/SUB 协议、发布端、Book 的 PAUSE 自旋、队列和 Parquet 写入策略均保留。流水线构建新增 GNU patch 工具要求，[接收端补丁](cmake/libzmq-4.3.5-qbook-v3.patch) 只用于构建目录内的 libzmq 4.3.5 副本。部署时携带配套的 `libqbook_zmq.so.5`。更新上游版本时须重新审查补丁和回归接收行为。

要回到原接收策略，将配置改回 `receive_mode: standard` 并重启。若要回退整个程序到 0.5.0，应同时恢复旧版本的动态库与配置或移除新键，旧版会拒绝未知配置项。

## 0.5.0 · 本次改动前的工作区

Feed 以阻塞方式接收行情，Book 已使用 PAUSE 自旋。该基线含此前未提交的改动，单独检出当时的 Git HEAD 无法还原完整基线。版本号取自 CMake，接收实验中的 V1 至 V3 仅用于区别策略。
