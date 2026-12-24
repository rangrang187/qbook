// 单独进程运行。前台使用真正的 RecordQueue 和 WriterThread，后台正常写五种
// Parquet。
#include "Runtime.h"
#include "Threads/MetricsThread.h"
#include "Threads/WriterThread.h"
#include "Trial.h"
#include "detail/WriterHooks.h"
#include "support/ParquetReadback.h"

#include <atomic>
#include <chrono>
#include <cstdlib>
#include <iostream>
#include <thread>

namespace {
using namespace std::chrono_literals;
using qbook::e2e::Now;
using qbook::e2e::Require;
std::atomic<std::int64_t> first_add, closing, callbacks, trade_callbacks;
struct Batch {
  std::string file;
  std::int64_t rows, returned;
};
std::vector<Batch> finished; // 只由后台线程写入。前台和后台均结束后读取。
template <class Check> void Until(Check ok) {
  const auto expires = Now() + 3'000'000'000LL;
  while (!ok()) {
    Require(Now() < expires, "等待 Writer 自测事件超时");
    std::this_thread::sleep_for(20us);
  }
}
} // namespace

namespace qbook::latency {
bool Detail() noexcept { return false; }
void Mark(std::uint64_t, int, std::int64_t) noexcept {}
void SaveWriteTimes();
} // namespace qbook::latency
namespace qbook::e2e {
void Closing(bool done) {
  if (!done)
    closing = Now();
}
void BatchWritten(std::string_view file, std::int64_t rows) {
  finished.push_back({std::string(file), rows, Now()});
  ++callbacks;
  if (file == "trades.parquet")
    ++trade_callbacks;
}
} // namespace qbook::e2e
namespace qbook::testing {
struct WriterThreadInspector {
  static auto Make(RecordQueue &input, std::int64_t rows,
                   const detail::WriterHooks &hooks) {
    return WriterThread(input, "out", rows, hooks);
  }
};
} // namespace qbook::testing

int main(int argc, char **argv) try {
  using namespace qbook;
  Require(argc == 2, "需要一种测试场景");
  const std::string_view kind = argv[1];
  const bool delayed = kind == "busy" || kind == "full_due";
  const bool multi = kind == "only_CT" || kind == "all_OCT";
  RecordQueue input(8192);
  Metrics m;
  RunControl control;
  testing::ExpectedRun expected;
  auto enqueue = [&](auto &dest, auto v) {
    Require(input.try_emplace(v), "测试容量不足");
    dest.push_back(v);
  };
  if (kind != "empty")
    enqueue(expected.trades,
            qlib::trade{1, 22, 0, 350, 200, 1600, 1, qlib::side::buy, 1601});
  if (kind == "busy" || multi) {
    const int n = multi ? 1 : 4096;
    for (int i = 0; i < n; ++i)
      enqueue(expected.cancels,
              qlib::cancel{2 + i, 345 + i, 200, 1, qlib::side::buy, 1610 + i,
                           1611 + i});
  }
  if (multi) {
    enqueue(expected.orders,
            qlib::order{3, 7, 201, 100, 0, nullptr, nullptr, 1,
                        qlib::side::sell, qlib::order_type::limit,
                        qlib::order_action::add, 1630, 1631});
    // 快照不受行情定时规则影响。
    enqueue(expected.books,
            qlib::book{1701, {200}, {300}, {210}, {500}, 1, 1702});
  }
  if (kind == "full_due" || kind == "tail")
    enqueue(expected.trades,
            qlib::trade{2, 87, 0, 250, 100, 1640, 1, qlib::side::buy, 1641});
  if (kind == "tail")
    enqueue(expected.trades,
            qlib::trade{3, 89, 0, 150, 100, 1650, 1, qlib::side::buy, 1651});
  detail::WriterHooks hooks;
  hooks.after_add = [delayed](const qlib::record &) {
    if (!first_add.load()) {
      first_add = Now();
      // 将到期点确定性地放在两次检查之间，后面队列仍有数据。
      if (delayed)
        std::this_thread::sleep_for(12ms);
    }
  };
  auto w = testing::WriterThreadInspector::Make(
      input, kind == "full_due" || kind == "tail" ? 2 : 1024, hooks);
  std::jthread worker([&](std::stop_token stop) {
    try {
      w.Run(m, stop, control);
    } catch (...) {
      control.Fail("writer", std::current_exception());
    }
  });
  if (kind != "empty")
    Until([] { return first_add.load() > 0; });
  if (kind == "off" || kind == "clock") {
    std::this_thread::sleep_for(22ms);
    Require(!callbacks, "对照组不应提前提交");
  } else if (kind == "edge") {
    // 在 5ms 阈值两侧停止，不假定系统一定准时调度。
    const auto goal =
        first_add.load() + std::stoll(std::getenv("STOP_AFTER_NS"));
    while (Now() < goal)
      std::this_thread::yield();
  } else if (kind == "empty") {
    std::this_thread::sleep_for(15ms);
  } else if (multi) {
    Until([&] { return callbacks.load() >= (kind == "only_CT" ? 2 : 3); });
  } else {
    Until([] { return trade_callbacks.load() > 0; });
    if (kind == "silent" || kind == "full_due") {
      std::this_thread::sleep_for(20ms);
      Require(trade_callbacks == 1, "静默期间出现重复提交");
    }
  }
  worker.request_stop();
  worker.join();
  if (control.Error())
    std::rethrow_exception(control.Error());
  Require(closing > 0 && input.empty(), "缺少 Close 或输入未排空");
  const auto out = std::filesystem::directory_iterator("out")->path();
  testing::CheckExpectedFiles(testing::ReadRunDirectory(out, 8192), expected);
  latency::SaveWriteTimes();
  auto f = e2e::Output("returned.csv");
  f << "file,rows,returned,closing\n";
  for (const auto &batch : finished)
    f << batch.file << ',' << batch.rows << ',' << batch.returned << ','
      << closing.load() << '\n';
  f.close();
} catch (const std::exception &e) {
  std::cerr << e.what() << '\n';
  return 1;
}
