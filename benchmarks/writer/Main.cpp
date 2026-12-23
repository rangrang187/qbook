#include "Config.h"
#include "Observe.h"
#include "Runtime.h"
#include "Threads/MetricsThread.h"
#include "Workload.h"
#include "support/ParquetWriterTestAccess.h"
#include "support/WriterThreadInspector.h"
#include <arrow/buffer.h>
#include <arrow/io/memory.h>
#include <chrono>
#include <iostream>
#include <map>
#include <thread>
#include <unistd.h>
namespace qbook::writerbench {
using namespace std::chrono_literals;
struct Batch {
  std::string_view file;
  Ns rows;
  std::array<Ns, 5> marks;
};
struct Trace {
  std::vector<Completion> done;
  std::vector<Batch> batches;
  std::array<Ns, 5> marks{};
  Ns pop = 0, last = 0, start = 0, end = 0, seq = 0;
} trace;
void Phase(int i) {
  trace.marks[i] = Now();
  if (i == 4)
    trace.batches.back().marks = trace.marks;
}
void Popped(const qlib::record &) { trace.pop = Now(); }
void Added(const qlib::record &r) {
  const auto when = Now();
  if (std::holds_alternative<qlib::book>(r))
    return;
  auto seq = ++trace.seq;
  if (seq <= kInitial)
    return;
  auto tag = r.index() == 0 ? 0 : r.index() == 1 ? 1 : 2;
  trace.done.at(seq - kInitial - 1) = {trace.pop, when + (Ns(tag) << 60)};
  trace.last = when;
}
Ns Count(const Metrics &m) {
  return m.writer_orders.Read() + m.writer_trades.Read();
}
Ns Cpu(clockid_t c) {
  timespec t{};
  if (clock_gettime(c, &t))
    throw std::runtime_error("thread clock");
  return t.tv_sec * second + t.tv_nsec;
}
void Until(Ns time) {
  auto ns = time - Now();
  if (ns > 0)
    std::this_thread::sleep_for(std::chrono::nanoseconds(ns));
}
struct alignas(64) Progress {
  std::atomic<Ns> accepted{0}, full{0}, wait{0};
};
struct Point {
  Ns t, in, out, books, full, wait, cpu;
};
std::vector<qlib::record> Prepare(Workload &source, const Trial &t) {
  std::vector<qlib::record> records;
  records.reserve(t.Count() + kInitial + source.Books());
  for (Ns i = 1; i <= kInitial + t.Count(); i++) {
    records.push_back(source.Next());
    if (source.Period(i - kInitial))
      for (int id = 1; id <= kSymbols; id++)
        records.emplace_back(source.Snapshot(id));
  }
  return records;
}
void Queue(const Trial &t) {
  const bool cal = t.mode == "cal", burst = t.mode == "burst";
#ifdef QBOOK_E2E_PROBES
  constexpr bool timed = true;
#else
  constexpr bool timed = false;
#endif
  Require(!timed || (!cal && !burst), "目标错误");
  Workload source(t);
  RecordQueue q(16384);
  Metrics m;
  RunControl ctrl;
  Progress progress;
  std::vector<Stamp> sent;
  if (timed) {
    sent.resize(t.Count());
    trace.done.resize(t.Count());
    trace.batches.reserve((kInitial + t.Count()) / 1024 + 100);
  }
  std::vector<qlib::record> prepared;
  if (burst)
    prepared = Prepare(source, t);
  detail::WriterHooks hooks;
  if (timed)
    hooks.after_add = Added;
  auto writer =
      timed ? testing::WriterThreadInspector::Create(q, "parquet", 1024, hooks)
            : std::make_unique<WriterThread>(q, "parquet", 1024);
  std::jthread worker([&](std::stop_token stop) {
    try {
      Signal("tid", std::to_string(gettid()));
      if (!cal) {
        writer->Run(m, stop, ctrl);
        return;
      }
      Ns seq = 0;
      while (!ctrl.Failed()) {
        bool end = stop.stop_requested();
        if (auto rec = q.try_pop()) {
          if (std::holds_alternative<qlib::book>(*rec)) {
            m.writer_books.Add();
            continue;
          }
          auto id = std::visit(
              [](auto &e) -> Ns {
                if constexpr (requires { e.seq; })
                  return e.seq;
                else
                  return 0;
              },
              *rec);
          if (id != ++seq)
            throw std::runtime_error("生产者序号不连续");
          m.writer_orders.Add();
        } else if (end)
          break;
      }
    } catch (...) {
      ctrl.Fail("writer", std::current_exception());
    }
  });
  auto ready = [&] {
    if (ctrl.Failed())
      throw std::runtime_error("工作线程失败");
  };
  std::vector<Point> samples;
  Ns origin = 0, returned = 0, last = 0;
  std::jthread monitor;
  size_t cursor = 0;
  // 成功 push 只定位到
  // [before,after]。发布一旦可见，消费者就可能先于生产者返回。
  auto push = [&](qlib::record rec, Stamp *stamp) {
    auto a = stamp ? Now() : 0, b = a;
    Ns first = 0;
    while (!q.try_push(std::move(rec))) {
      ready();
      if (!first)
        first = Now();
      progress.full.fetch_add(1, std::memory_order_relaxed);
      std::this_thread::sleep_for(50us);
      b = Now();
    }
    if (stamp)
      *stamp = {a, b, Now()};
    if (first)
      progress.wait.fetch_add(Now() - first, std::memory_order_relaxed);
  };
  try {
    for (int i = 0; i < kInitial; i++)
      push(burst ? prepared[cursor++] : source.Next(), nullptr);
    while (Count(m) != kInitial) {
      ready();
      std::this_thread::sleep_for(1ms);
    }
    progress.full = 0;
    progress.wait = 0;
    clockid_t clock;
    Require(!pthread_getcpuclockid(worker.native_handle(), &clock),
            "无法采样线程");
    origin = Now() + 200000000;
    Signal("origin", std::to_string(origin));
    if (!burst)
      monitor = std::jthread([&, clock](std::stop_token stop) {
        try {
          for (Ns i = 0; i <= (t.warm + t.seconds + t.guard) * 10 &&
                         !stop.stop_requested();
               i++) {
            Until(origin + i * 100000000);
            samples.push_back({Now(), progress.accepted.load(),
                               Count(m) - kInitial, Ns(m.writer_books.Read()),
                               progress.full.load(), progress.wait.load(),
                               Cpu(clock)});
          }
        } catch (...) {
          ctrl.Fail("monitor", std::current_exception());
        }
      });
    Until(origin);
    for (Ns i = 0; i < t.Count(); i++) {
      auto rec = burst ? prepared[cursor++] : source.Next();
      if (!burst) {
        const auto due = origin + t.Due(i);
        while (Now() < due) {
        }
      }
      push(std::move(rec), timed ? &sent[i] : nullptr);
      progress.accepted.store(i + 1, std::memory_order_relaxed);
      if (source.Period(i + 1))
        for (int id = 1; id <= kSymbols; id++)
          push(burst ? prepared[cursor++] : qlib::record(source.Snapshot(id)),
               nullptr);
    }
    last = Now();
    while (Count(m) != kInitial + t.Count() ||
           Ns(m.writer_books.Read()) != source.Books()) {
      ready();
      std::this_thread::yield();
    }
    returned = Now();
    if (monitor.joinable())
      monitor.join();
  } catch (...) {
    ctrl.Fail("driver", std::current_exception());
    if (monitor.joinable()) {
      monitor.request_stop();
      monitor.join();
    }
  }
  worker.request_stop();
  worker.join();
  if (ctrl.Failed())
    std::rethrow_exception(ctrl.Error());
  auto end = Now();
  Require(Count(m) == kInitial + t.Count() &&
              Ns(m.writer_books.Read()) == source.Books(),
          "追加数量不一致");
  auto output = Output("points.csv");
  output << "t,in,out,books,full,wait,cpu\n";
  for (auto a : samples)
    output << a.t << ',' << a.in << ',' << a.out << ',' << a.books << ','
           << a.full << ',' << a.wait << ',' << a.cpu << '\n';
  output.close();
  Output("run.csv")
      << "origin,last,added,end,books,full,wait,close_start,close_end\n"
      << origin << ',' << last << ',' << (timed ? trace.last : returned) << ','
      << end << ',' << source.Books() << ',' << progress.full.load() << ','
      << progress.wait.load() << ',' << trace.start << ',' << trace.end << '\n';
  if (timed) {
    Require(trace.seq == kInitial + t.Count() && trace.end >= trace.start &&
                trace.start > 0,
            "时序不完整");
    auto file = Output("batches.csv");
    file << "file,rows,start,finish,table,write,reserve\n";
    for (auto &b : trace.batches) {
      file << b.file << ',' << b.rows;
      for (auto x : b.marks)
        file << ',' << x;
      file << '\n';
    }
    file.close();
    Store(sent, trace.done);
  }
}
void Direct(const Trial &t) {
  Workload source(t);
  auto records = Prepare(source, t);
  using Stream = arrow::io::BufferOutputStream;
  std::map<fs::path, std::shared_ptr<Stream>> data;
  detail::OutputStreamFactory factory;
  if (t.mode == "memory")
    factory = [&](const fs::path &p) {
      auto buf = Stream::Create(4096);
      if (!buf.ok())
        throw std::runtime_error(buf.status().ToString());
      data[p] = *buf;
      return *buf;
    };
  fs::path dir = "parquet/direct";
  Require(fs::create_directories(dir), "输出已存在");
  auto writer =
      factory ? testing::ParquetWriterTestAccess::Create(dir, 1024, factory)
              : std::make_unique<ParquetWriter>(dir, 1024);
  auto add = [&](auto &r) { std::visit([&](auto &v) { writer->Add(v); }, r); };
  for (int i = 0; i < kInitial; i++)
    add(records[i]);
  Ns start = Now();
  for (size_t i = kInitial; i < records.size(); i++)
    add(records[i]);
  Ns added = Now();
  writer->Close();
  Ns end = Now();
  Output("run.csv")
      << "origin,last,added,end,books,full,wait,close_start,close_end\n"
      << start << ',' << added << ',' << added << ',' << end << ','
      << source.Books() << ",0,0," << added << ',' << end << '\n';
  // 内存组在计时结束后才导出原样字节，与文件组使用相同读回器。
  for (auto &[path, stream] : data) {
    auto buf = stream->Finish();
    if (!buf.ok())
      throw std::runtime_error(buf.status().ToString());
    auto f = Output(path);
    f.write(reinterpret_cast<const char *>((*buf)->data()), (*buf)->size());
    f.close();
  }
}
} // namespace qbook::writerbench
namespace qbook::e2e {
void BatchWritten(std::string_view file, Ns rows) {
  using namespace writerbench;
  Phase(3);
  trace.batches.push_back({file == "orders.parquet"    ? "orders"
                           : file == "trades.parquet"  ? "trades"
                           : file == "cancels.parquet" ? "cancels"
                                                       : "books",
                           rows,
                           {}});
}
void Closing(bool done) {
  (done ? writerbench::trace.end : writerbench::trace.start) = Now();
}
} // namespace qbook::e2e
int main(int argc, char **argv) {
  using namespace qbook::writerbench;
  try {
    Require(argc == 6, "mode rate warm seconds guard");
    Trial t{std::stoll(argv[2]), std::stoll(argv[3]), std::stoll(argv[4]),
            std::stoll(argv[5]), argv[1]};
    auto cfg = qbook::LoadConfig("production.yaml");
    Require(fs::exists("production.yaml") && !cfg.l2 &&
                cfg.record_queue_capacity == 16384 && cfg.batch_rows == 1024 &&
                cfg.snapshot_period.count() == 3000 &&
                cfg.sample_period.count() == 100,
            "生产配置变化");
    Require(t.rate >= 1000 && t.rate <= 3000000 && t.seconds > 0 &&
                t.seconds <= 60 && t.guard >= 0 && t.guard <= 5 &&
                t.warm >= 0 && t.warm <= 5 && t.Count() <= 140000000,
            "输入超出实验范围");
    if (t.mode == "verify")
      Verify(t);
    else if (t.mode == "file" || t.mode == "memory" || t.mode == "burst") {
      Require(t.Count() <= 6000000, "对照输入过大");
      if (t.mode == "burst")
        Queue(t);
      else
        Direct(t);
    } else {
      Require(t.mode == "cal" || t.mode == "queue", "未知模式");
      Queue(t);
    }
  } catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
  }
}
