#pragma once

#include <cstdint>
#include <ctime>
#include <fstream>
#include <stdexcept>
#include <variant>

// 只由 latency 专用目标使用。运行参数在线程创建之前设定，join 后才能导出。
namespace qbook::latency {
#ifdef QBOOK_TRANSPORT
// 单个 Feed 写入，主线程只在 join 后读取。仅统计首尾实验帧之间的接收重试。
inline bool trace_entry = false;
inline std::uint64_t retries = 0, pending_retries = 0;
inline std::int64_t entry_ns = 0;
#endif
void Mark(std::uint64_t seq, int stage, std::int64_t ns) noexcept;
bool Detail() noexcept;

inline std::uint64_t Now() noexcept {
  timespec ts{};
  if (::clock_gettime(CLOCK_MONOTONIC, &ts)) return 0; // 分析时拒绝缺失时间点
  return ts.tv_sec * 1'000'000'000ULL + ts.tv_nsec;
}

template <typename Event>
std::uint64_t Seq(const Event& event) noexcept {
  return std::visit([](const auto& value) -> std::uint64_t {
    if constexpr (requires { value.seq; }) return value.seq;
    return 0;  // 独立的簿快照没有对应原始事件。
  }, event);
}

// 记录等待的墙钟区间，便于按真实的排队时间重叠分析。每个槽只有一个线程写。
// Book 的 Snapshot 可能包含向 RecordQueue 转发快照时的 book_full。
enum WaitKind { FeedFull, BookFull, Snapshot, WriterIdle, WaitCount };
struct WaitSpan { std::uint64_t begin, end; };
struct alignas(64) WaitTrace {
  static constexpr std::size_t capacity = 1U << 20;
  std::size_t size;
  WaitSpan spans[capacity];
};
inline WaitTrace waits[WaitCount];

inline void Waited(WaitKind kind, std::uint64_t begin) noexcept {
  auto& w = waits[kind];
  auto i = w.size++;
  if (i < WaitTrace::capacity) w.spans[i] = {begin, Now()};
}

inline void SaveWaits() {
  if (!Detail()) return;
  constexpr const char* names[WaitCount]{
    "feed_full", "book_full", "snapshot", "writer_idle"
  };
  std::ofstream out;
  out.exceptions(std::ios::failbit | std::ios::badbit);
  out.open("waits.csv");
  out << "kind,begin,end\n";
  for (int k = 0; k < WaitCount; ++k) {
    const auto& w = waits[k];
    if (w.size > WaitTrace::capacity) throw std::runtime_error("等待区间容量不足");
    for (std::size_t i = 0; i < w.size; ++i) {
      auto [a, b] = w.spans[i];
      if (!a || b < a) throw std::runtime_error("等待区间计时异常");
      out << names[k] << ',' << a << ',' << b << '\n';
    }
  }
  out.close();
}
} // namespace qbook::latency
