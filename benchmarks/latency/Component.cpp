// 将核心计算与流水线分开测量。计时包含读钟开销，不逐样本扣减。
// 每次运行生成完全相同的有效 MBO 流，先建簿，再回放独立的预热和测量区间。
#include "Protocol.h"
#include "Threads/BookThread.h"
#include "e2e/MarketGenerator.h"
#include "e2e/Trial.h"
#include "support/FeedEncoder.h"
#include "support/OrderbookInspector.h"
#include <algorithm>
#include <array>
#include <atomic>
#include <iomanip>
#include <iostream>
#include <numeric>
#include <thread>

namespace qbook::testing {
// 专用进程里仅主线程持有 Book，不调用 Run，不与其他测试驱动链接。
struct BookThreadInspector {
  static ApplyResult Apply(BookThread &s, const qlib::feed_event &v) {
    return s.Apply(v);
  }
  static Orderbook &At(BookThread &s, unsigned id) { return s.books_.at(id); }
};
} // namespace qbook::testing

namespace {
using namespace qbook;
using e2e::Now;
using e2e::Ns;
using Stage = testing::BookThreadInspector;
using Event = qlib::feed_event;
using Times = std::vector<Ns>;
constexpr int warm = 20000, count = 400000;
constexpr int start = e2e::kInitial + warm;

void Check(bool ok) {
  if (!ok)
    throw std::runtime_error("组件测量输入、业务结果或时间检查失败");
}
void Report(std::string_view name, Times &values, double batch = -1) {
  std::sort(values.begin(), values.end());
  const auto n = values.size();
  Check(n && values.front() >= 0);
  auto p = [&](size_t num) { return values.at((num * n + 9999) / 10000 - 1); };
  std::cout << name << ',' << n << ',' << values.front() << ',' << p(100) << ','
            << p(500) << ','
            << std::accumulate(values.begin(), values.end(), 0.0) / n;
  for (auto num : {5000, 9000, 9500, 9900, 9990, 9999})
    std::cout << ',' << p(num);
  std::cout << ',' << values.back() << ',';
  if (batch >= 0)
    std::cout << batch;
  std::cout << '\n';
}
template <class F> double Batch(F fn) {
  const auto t = Now();
  for (int i = start; i < start + count; ++i)
    fn(i);
  return double(Now() - t) / count;
}
template <class E> auto Seq(const E &e) {
  return std::visit(
      [](auto &v) -> Ns {
        if constexpr (requires { v.seq; })
          return v.seq;
        else
          return -1;
      },
      e);
}
enum Kind { Add, Same, Move, Cancel, Reduce, Trade, Fill };
constexpr std::array names{"Add",         "ModifySame",    "ModifyPrice",
                           "CancelFull",  "CancelPartial", "TradeFull",
                           "TradePartial"};
struct Expected {
  Ns price{}, qty{};
};
struct Input {
  std::vector<Event> events;
  std::vector<Kind> kinds;
  std::vector<Expected> orders;
  Input() : orders(start + count + 1) {
    e2e::MarketGenerator g;
    events.reserve(start + count);
    kinds.reserve(start + count);
    for (int i = 0; i < start + count; ++i) {
      const auto &event = events.emplace_back(g.Next());
      Check(Seq(event) == i + 1);
      // 在计时前用独立的订单数量和价格数组区分全量、部分扣减及改价。
      const auto kind = std::visit(
          [&](const auto &v) -> Kind {
            using T = std::remove_cvref_t<decltype(v)>;
            if constexpr (std::is_same_v<T, qlib::order>) {
              auto &o = orders.at(v.order_id);
              if (v.action == qlib::order_action::add) {
                Check(!o.qty);
                o = {v.price, v.qty};
                return Add;
              }
              Check(o.qty == v.qty);
              const auto k = o.price == v.price ? Same : Move;
              o = {v.price, v.new_qty};
              return k;
            } else if constexpr (std::is_same_v<T, qlib::cancel>) {
              auto &o = orders.at(v.order_id);
              Check(o.qty >= v.qty);
              o.qty -= v.qty;
              return o.qty ? Reduce : Cancel;
            } else if constexpr (std::is_same_v<T, qlib::trade>) {
              auto &o = orders.at(v.buy_order_id + v.sell_order_id);
              Check(o.qty >= v.qty && o.price == v.price);
              o.qty -= v.qty;
              return o.qty ? Fill : Trade;
            } else
              throw std::logic_error("MBO 中出现了 L2");
          },
          event);
      kinds.push_back(kind);
    }
  }
};
void Decode(const Input &in) {
  std::vector<testing::EncodedFrame> frames;
  frames.reserve(start + count);
  for (auto &e : in.events)
    frames.push_back(testing::EncodeFeedEvent(e));
  auto decode = [&](int i) {
    return DecodeFrame(frames[i].bytes(), 0, BookMode::Mbo);
  };
  Times times(count);
  std::array<Times, 3> per;
  for (int i = start - warm; i < start + count; ++i) {
    const auto begin = Now();
    auto decoded = decode(i);
    const auto end = Now();
    Check(decoded.event && testing::EncodeFeedEvent(*decoded.event).storage ==
                               frames[i].storage);
    if (i >= start) {
      times[i - start] = end - begin;
      per[in.kinds[i] <= Move     ? 0
          : in.kinds[i] <= Reduce ? 1
                                  : 2]
          .push_back(end - begin);
    }
  }
  const auto batch = Batch([&](int i) {
    auto r = decode(i);
    Check(r.event && Seq(*r.event) == i + 1);
  });
  Report("Decode", times, batch);
  Report("DecodeOrder", per[0]);
  Report("DecodeCancel", per[1]);
  Report("DecodeTrade", per[2]);
}
void CheckBooks(BookThread &book, const Input &in) {
  size_t live = 0;
  for (unsigned id = 1; id <= e2e::kSymbols; ++id) {
    const auto state =
        testing::OrderbookInspector::SnapshotState(Stage::At(book, id));
    for (auto [order_id, o] : state.index) {
      const auto &expect = in.orders.at(order_id);
      Check(o->qty == expect.qty && o->price == expect.price);
      ++live;
    }
  }
  Check(live == e2e::kInitial);
}
void Books(const Input &in) {
  FeedQueue fq(16384);
  RecordQueue rq(16384);
  Times times(count);
  std::array<Times, 7> paths;
  // 每次重建相同订单簿，分别测原 Apply、单个业务函数及无逐笔探针的批平均。
  for (int pass = 0; pass < 3; ++pass) {
    BookThread book(fq, rq, BookMode::Mbo, std::chrono::milliseconds(3000));
    auto apply = [&](int i) {
      Check(Stage::Apply(book, in.events[i]).status == ApplyStatus::Applied);
    };
    for (int i = 0; i < start; ++i)
      apply(i);
    if (pass == 0) {
      for (int i = start; i < start + count; ++i) {
        const auto begin = Now();
        auto result = Stage::Apply(book, in.events[i]);
        times[i - start] = Now() - begin;
        Check(result.status == ApplyStatus::Applied);
      }
    } else if (pass == 1) {
      for (int i = start; i < start + count; ++i) {
        std::visit(
            [&](const auto &v) {
              auto &b = Stage::At(book, v.instrument_id);
              const auto begin = Now();
              const auto result = [&] {
                using T = std::remove_cvref_t<decltype(v)>;
                if constexpr (std::is_same_v<T, qlib::order>)
                  return b.OnOrder(v);
                else if constexpr (std::is_same_v<T, qlib::trade>)
                  return b.OnTrade(v);
                else if constexpr (std::is_same_v<T, qlib::cancel>)
                  return b.OnCancel(v);
                else
                  return b.OnLevel(v);
              }();
              const auto elapsed = Now() - begin;
              Check(result.status == ApplyStatus::Applied);
              paths[in.kinds[i]].push_back(elapsed);
            },
            in.events[i]);
      }
      for (size_t i = 0; i < paths.size(); ++i)
        Report(names[i], paths[i]);
    } else {
      Report("Apply", times, Batch(apply));
      std::array<Orderbook *, e2e::kSymbols> ready{};
      for (unsigned j = 0; j < ready.size(); ++j)
        ready[j] = &Stage::At(book, j + 1);
      for (int i = 0; i < count; ++i) {
        auto &b = *ready[i % ready.size()];
        auto t = Now();
        auto snap = b.OnSnapshot();
        times[i] = Now() - t;
        Check(snap.instrument_id == i % ready.size() + 1);
      }
      Report("Snapshot", times, Batch([&](int i) {
               auto id = i % ready.size();
               Check(ready[id]->OnSnapshot().instrument_id == id + 1);
             }));
    }
    CheckBooks(book, in);
  }
}
template <class Queue> void Queues(const Input &in, std::string prefix) {
  Queue q(16384);
  using V = typename Queue::value_type;
  auto source = [&](int i) {
    return std::visit([](auto &v) -> V { return v; }, in.events[i]);
  };
  Times push(count), pop(count), pair(count);
  for (int i = start - warm; i < start + count; ++i) {
    auto v = source(i);
    const auto a = Now();
    auto ok = q.try_push(std::move(v));
    const auto b = Now();
    auto out = q.try_pop();
    const auto c = Now();
    Check(ok && out && Seq(*out) == i + 1);
    if (i >= start) {
      push[i - start] = b - a;
      pop[i - start] = c - b;
      pair[i - start] = c - a;
    }
  }
  const auto batch = Batch([&](int i) {
    Check(q.try_push(source(i)));
    auto out = q.try_pop();
    Check(out && Seq(*out) == i + 1);
  });
  Report(prefix + "Push", push);
  Report(prefix + "Pop", pop);
  Report(prefix + "Pair", pair, batch);
  // 保持一条在途，消费者出队后才确认。确认本身不计入单次延迟。
  // 双线程主动轮询，只表示独立交接成本，不代替业务线程的休眠/调度测量。
  alignas(64) std::atomic<int> done{start - warm};
  bool valid = true;
  std::jthread reader([&] {
    for (int i = start - warm; i < start + count; ++i) {
      auto out = q.try_pop();
      while (!out) {
        __builtin_ia32_pause();
        out = q.try_pop();
      }
      auto end = Now();
      if (i >= start)
        pop[i - start] = end;
      valid &= Seq(*out) == i + 1;
      done.store(i + 1, std::memory_order_release);
    }
  });
  for (int i = start - warm; i < start + count; ++i) {
    auto v = source(i);
    const auto begin = Now();
    while (!q.try_push(std::move(v)))
      __builtin_ia32_pause();
    if (i >= start)
      push[i - start] = begin;
    while (done.load(std::memory_order_acquire) != i + 1)
      __builtin_ia32_pause();
  }
  reader.join();
  Check(valid && q.empty());
  for (int i = 0; i < count; ++i)
    pair[i] = pop[i] - push[i];
  Report(prefix + "Handoff", pair);
}
} // namespace
int main() try {
  std::cout << std::fixed << std::setprecision(4)
            << "name,n,min,p1,p5,avg,p50,p90,p95,p99,p999,p9999,max,batch_ns\n";
  const Input input;
  Decode(input);
  Books(input);
  Queues<FeedQueue>(input, "Feed");
  Queues<RecordQueue>(input, "Record");
  return 0;
} catch (const std::exception &e) {
  std::cerr << e.what() << '\n';
  return 1;
}
