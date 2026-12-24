#include "Config.h"
#include "MarketGenerator.h"
#include "Probes.h"
#include "Threads/BookThread.h"
#include "Trial.h"
#include "detail/ServiceInternal.h"
#include "detail/WriterHooks.h"
#include "support/OrderbookInspector.h"
#include <algorithm>
#include <array>
#include <csignal>
#include <sstream>
#include <unistd.h>
namespace qbook::testing {
// 仅在四个线程全部 join 后借用各订单簿，核对存储、索引、价位与双向链。
struct BookThreadInspector {
  static void Export(const BookThread &b) {
    auto out = e2e::Output("final.txt");
    for (const auto &[id, book] : b.books_) {
      auto state = OrderbookInspector::SnapshotState(book);
      for (const auto &[key, node] : state.nodes) {
        auto &v = *node.address;
        out << id << ' ' << key << ' ' << int(v.side) << ' ' << v.price << ' '
            << v.qty << ' ' << (v.prev ? v.prev->order_id : 0) << '\n';
      }
    }
    out.close();
  }
};
} // namespace qbook::testing
namespace qbook::e2e {
namespace {
struct Batch {
  Ns time, rows;
  std::string_view file;
};
struct Sample {
  Ns time;
  std::uint64_t feed, decoded, dropped, book, added, snapshots;
};
Sample Read(const Metrics &m) {
  return {Now(),
          m.feed_messages.Read(),
          m.feed_orders.Read() + m.feed_trades.Read(),
          m.feed_dropped.Read(),
          m.book_events.Read(),
          m.writer_orders.Read() + m.writer_trades.Read(),
          m.writer_books.Read()};
}
struct Trace {
  std::vector<std::uint64_t> added;
  std::vector<Batch> batches;
  std::vector<Sample> samples;
  std::array<Ns, 5> lifecycle{};
  Ns begin_close = 0, end_close = 0, joined = 0, last_add = 0;
  Ns seq = 0, inspected = 0;
  Sample final{};
};
// 每个 worker 仅启动一次服务。写入线程独占 added / batches，协调线程独占
// samples。
Trace trace;
Ns ProcessTime() {
  timespec ts{};
  Require(clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &ts) == 0, "进程时钟不可用");
  return ts.tv_sec * 1000000000LL + ts.tv_nsec;
}
using Phase = detail::ServicePhase;
void Observe(void *, Phase phase) noexcept {
  trace.lifecycle.at(static_cast<size_t>(phase)) = Now();
}
void Added(const qlib::record &record) {
  if (std::holds_alternative<qlib::book>(record))
    return;
  const auto time = Now();
  auto seq = std::visit(
      [](const auto &r) -> Ns {
        if constexpr (requires { r.seq; })
          return r.seq;
        else
          return 0;
      },
      record);
  if (++trace.seq != seq)
    throw std::runtime_error("DATA_LOSS: 原始事件序号跳跃、乱序或重复");
  if (seq <= kInitial)
    return;
  // 高两位标记订单、成交或撤单。每类文件的行号独立累计，初始化订单也占用批次。
  const auto kind = std::holds_alternative<qlib::order>(record)   ? 0ULL
                    : std::holds_alternative<qlib::trade>(record) ? 1ULL
                                                                  : 2ULL;
  trace.added.at(seq - kInitial - 1) = (kind << 62) | std::uint64_t(time);
  trace.last_add = time;
}
} // namespace
void RegisterThread(std::string_view stage) {
  Signal("tid-" + std::string(stage), std::to_string(gettid()));
}
void Closing(bool done) {
  (done ? trace.end_close : trace.begin_close) = Now();
}
void BatchWritten(std::string_view file, Ns rows) {
  if (trace.added.empty())
    return;
  // 文件名来自 sink，在销毁前转换成静态字符串。
  const auto time = Now();
  for (auto name : {"orders.parquet", "trades.parquet", "cancels.parquet",
                    "levels.parquet", "books.parquet"}) {
    if (file == name) {
      if (trace.batches.size() == trace.batches.capacity())
        throw std::runtime_error("批次缓冲区已满");
      trace.batches.push_back({time, rows, name});
      return;
    }
  }
  throw std::runtime_error("未知记录类型");
}
void InspectAfterJoin(const BookThread &book, const Metrics &metrics) {
  trace.joined = Now();
  trace.final = Read(metrics);
  testing::BookThreadInspector::Export(book);
  trace.inspected = Now();
}
void Run(const Trial &t) {
  Require(fs::is_regular_file("production.yaml"), "缺少生产配置");
  auto c = LoadConfig("production.yaml");
  Require(!c.l2 && c.batch_rows == 1024 && c.feed_queue_capacity == 16384 &&
              c.record_queue_capacity == 16384 &&
              c.snapshot_period.count() == 3000 &&
              c.sample_period.count() == 100,
          "生产参数已变化，请重新审查");
  std::ifstream("endpoint") >> c.feed_endpoint;
  c.metrics_endpoint = "ipc://@qbook-e2e-" + std::to_string(getpid());
  c.out_dir = "parquet";
  ValidateConfig(c);
  if (t.Timed()) {
    trace.added.resize(t.Count());
    // 低速时同一文件可多次提前交批。按服务期限预留空间，避免热路径扩容。
    Ns slots = (kInitial + t.Count()) / c.batch_rows + 4096;
    for (auto age : {c.writer.order_flush, c.writer.cancel_flush, c.writer.trade_flush})
      if (age.count()) slots += (t.warm + t.seconds + t.guard + 35) * 1000 / age.count();
    trace.batches.reserve(slots);
  }
  trace.samples.reserve(4096);
  detail::WriterHooks writer;
  if (t.Timed())
    writer.after_add = Added;
  detail::ServiceHooks hooks;
  hooks.on_lifecycle = Observe;
  hooks.writer_hooks = t.Timed() ? &writer : nullptr;
  bool initialized = false, stopping = false;
  Ns next = 0, cpu_start = 0, cpu_end = 0, received = 0;
  const auto start = Wall();
  const auto deadline =
      Now() + (t.warm + t.seconds + t.guard + 35) * 1000000000LL;
  hooks.coordinator_poll = [&](const Metrics &m) {
    auto s = Read(m);
    if (s.time > deadline)
      throw std::runtime_error("等待原始事件超时");
    if (t.Monitor() && s.time >= next) {
      trace.samples.push_back(s);
      next = s.time + 100000000;
    }
    if (!initialized && s.added == kInitial) {
      cpu_start = ProcessTime();
      Signal("initialized");
      initialized = true;
    }
    if (!stopping && s.added == std::uint64_t(kInitial + t.Count())) {
      cpu_end = ProcessTime();
      stopping = true;
      received = s.time;
      Require(raise(SIGTERM) == 0, "无法发送停止信号");
    }
  };
  int status = detail::RunServiceImpl(c, &hooks);
  auto returned = Now();
  // 保持发送器连接至服务关闭，再允许其写大块时间戳，避免与 Close 争用磁盘。
  if (received)
    Signal("received", std::to_string(received));
  auto out = Output("service.csv");
  out << "wall_start,wall_end,last_add,stop,feed_join,book_join,writer_join,"
         "metrics_join,close_start,close_end,joined,returned,inspection_ns,cpu_"
         "ns,order_flush_ms,trade_flush_ms,cancel_flush_ms\n"
      << start << ',' << Wall() << ',' << trace.last_add;
  for (auto t0 : trace.lifecycle)
    out << ',' << t0;
  out << ',' << trace.begin_close << ',' << trace.end_close << ','
      << trace.joined << ',' << returned << ','
      << trace.inspected - trace.joined << ',' << cpu_end - cpu_start << ','
      << c.writer.order_flush.count() << ',' << c.writer.trade_flush.count() << ','
      << c.writer.cancel_flush.count() << '\n';
  out.close();
  auto samples = Output("metrics.csv");
  samples << "time,feed,decoded,dropped,book,added,snapshots\n";
  trace.samples.push_back(trace.final);
  for (auto s : trace.samples)
    samples << s.time << ',' << s.feed << ',' << s.decoded << ',' << s.dropped
            << ',' << s.book << ',' << s.added << ',' << s.snapshots << '\n';
  samples.close();
  if (t.Timed()) {
    Save("add.bin", trace.added);
    auto batches = Output("batches.csv");
    batches << "time,rows,file\n";
    for (auto b : trace.batches)
      batches << b.time << ',' << b.rows << ',' << b.file << '\n';
    batches.close();
  }
  Require(status == 0 && stopping, "服务未正常完成");
  const auto expected = std::uint64_t(kInitial + t.Count());
  const auto &m = trace.final;
  Require(m.feed == expected && m.decoded == expected && !m.dropped &&
              m.book == expected && m.added == expected,
          "DATA_LOSS: 阶段计数不一致");
}
} // namespace qbook::e2e
