#pragma once

#include <chrono>
#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <string>

namespace qbook {

// 仅控制 Feed 的接收等待和专属 ZeroMQ I/O 线程，建簿模式独立选择。
enum class ReceiveMode { Standard, LowLatency };

// Writer 候选特性独立选择，默认沿用现有服务行为。
struct WriterOptions {
  bool column_encoding = false;
  bool spin = false;
  bool background = false;
  // 从各文件的首条记录起算。零表示只在满批或关闭时提交。
  std::chrono::milliseconds order_flush{0}, cancel_flush{0}, trade_flush{0};

  // 五类文件共用的未完成批次数上限，包含正在写入的一批。
  std::size_t max_inflight_batches = 1;

  bool Timed() const noexcept {
    return order_flush.count() || cancel_flush.count() || trade_flush.count();
  }
};

// 保存启动参数；默认构造只初始化值，加载和验证由配套函数完成。
struct Config {
  std::string feed_endpoint = "tcp://127.0.0.1:5555";
  bool l2 = false;
  std::size_t feed_queue_capacity = 16384;
  std::chrono::milliseconds snapshot_period{3000};
  std::size_t record_queue_capacity = 16384;
  std::filesystem::path out_dir = "data_out";
  std::int64_t batch_rows = 1024;
  std::string metrics_endpoint = "tcp://127.0.0.1:5556";
  std::chrono::milliseconds sample_period{100};
  ReceiveMode receive_mode = ReceiveMode::Standard;
  WriterOptions writer{};
};

// 读取平坦 YAML 并返回已验证值；缺文件记录警告，I/O 或配置错误抛异常。
Config LoadConfig(const std::filesystem::path& path);

// 校验字段和后续运算的可表示范围；失败抛 invalid_argument，保留输入值。
void ValidateConfig(const Config& config);

}  // namespace qbook
