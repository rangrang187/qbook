#include "Threads/WriterThread.h"
#ifdef QBOOK_E2E_PROBES
#include "e2e/Probes.h"
#endif

#include "ParquetWriter.h"
#include "Runtime.h"
#include "Threads/MetricsThread.h"
#include "../detail/RunDirectory.h"
#include "../detail/WriterHooks.h"

#include <spdlog/spdlog.h>
#include <chrono>
#include <immintrin.h>
#include <stdexcept>
#include <thread>
#include <unistd.h>
#include <utility>

namespace qbook {
namespace {
constexpr auto kIdlePause = std::chrono::microseconds(100);
constexpr std::size_t kDirectoryAttempts = 128;
}

WriterThread::WriterThread(RecordQueue& input, std::filesystem::path out_root,
                           std::int64_t batch_rows, WriterOptions options)
    : record_queue_(input), out_root_(std::move(out_root)), batch_rows_(batch_rows),
      options_(options) {
  if (out_root_.empty() || batch_rows_ <= 0)
    throw std::invalid_argument("Writer 输出路径须非空，batch_rows 须为正");
}

WriterThread::WriterThread(RecordQueue& input, std::filesystem::path out_root,
                           std::int64_t batch_rows, const detail::WriterHooks& hooks,
                           WriterOptions options)
    : WriterThread(input, std::move(out_root), batch_rows, options) { hooks_ = &hooks; }

WriterThread::~WriterThread() noexcept = default;

void WriterThread::Open() {
  const auto tick = std::chrono::system_clock::now().time_since_epoch().count();
  const auto seed = std::to_string(tick) + "-" + std::to_string(::getpid());
  run_dir_ = detail::ClaimRunDirectory(out_root_, seed, kDirectoryAttempts);
  if (hooks_ && hooks_->output_factory)
    writer_.reset(new ParquetWriter(run_dir_, batch_rows_, hooks_->output_factory, options_));
  else
    writer_ = std::make_unique<ParquetWriter>(run_dir_, batch_rows_, options_);
  spdlog::info("writer_opened 输出资源已初始化：{} writer_column_encoding={} writer_spin={} "
               "writer_async={} writer_max_inflight_batches={} "
               "order_flush_ms={} cancel_flush_ms={} trade_flush_ms={}",
               run_dir_.string(), options_.column_encoding, options_.spin, options_.background,
               options_.max_inflight_batches, options_.order_flush.count(),
               options_.cancel_flush.count(), options_.trade_flush.count());
}

void WriterThread::Consume(const qlib::record& record, Metrics& metrics) {
  std::visit(qlib::overloaded{
      [&](const qlib::order& value) { writer_->Add(value); metrics.writer_orders.Add(); },
      [&](const qlib::cancel& value) { writer_->Add(value); metrics.writer_orders.Add(); },
      [&](const qlib::trade& value) { writer_->Add(value); metrics.writer_trades.Add(); },
      [&](const qlib::level& value) { writer_->Add(value); metrics.writer_levels.Add(); },
      [&](const qlib::book& value) { writer_->Add(value); metrics.writer_books.Add(); }}, record);
  if (hooks_ && hooks_->after_add) hooks_->after_add(record);
}

void WriterThread::Close() {
  if (!writer_) return;
#ifdef QBOOK_E2E_PROBES
  e2e::Closing(false);
#endif
  writer_->Close();
#ifdef QBOOK_E2E_PROBES
  e2e::Closing(true);
#endif
}

void WriterThread::Run(Metrics& metrics, std::stop_token stop, const RunControl& control) {
  if (started_) throw std::logic_error("Writer 实例不能重复运行");
  started_ = true;
  struct Release {
    std::unique_ptr<ParquetWriter>& writer;
    ~Release() noexcept { writer.reset(); }
  } release{writer_};
  if (control.Failed()) return;
  const bool timed = options_.Timed();
  unsigned ticks = 0;
  Open();
  for (;;) {
    if (control.Failed()) return;
    // stop 来自上游 join 之后；在观察停止后再出队，才可确认最后的发布已排空。
    const bool draining = stop.stop_requested();
    if (timed && (++ticks & 15U) == 0) writer_->FlushDue();
    auto record = record_queue_.try_pop();
    if (record) {
      if (control.Failed()) return;
      Consume(*record, metrics);
    } else if (draining) {
      if (control.Failed()) return;
      Close();
      spdlog::info("Writer 已排空并正常关闭：{}", run_dir_.string());
      return;
    } else {
      // 即使不再有新行情，也必须把后台写入失败传给服务。
      if (options_.background) writer_->PollBackground();
      if (options_.spin) {
        _mm_pause();
        continue;
      }
      if (timed && (ticks & 15U) != 0) writer_->FlushDue();
      std::this_thread::sleep_for(kIdlePause);
    }
  }
}
}  // namespace qbook
