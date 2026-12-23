#include "MarketGenerator.h"
#include "Trial.h"
#include "support/FeedEncoder.h"
#include <algorithm>
namespace qbook::e2e {
namespace {
std::int64_t Price(unsigned symbol, qlib::side side, int level) {
  const auto mid = (100 + symbol) * qlib::price_scale;
  return mid + (side == qlib::side::buy ? -1 : 1) * (level + 1) *
                   (qlib::price_scale / 100);
}
} // namespace
// 一组内按品种配平新增和完全移除，避免慢品种长时间随机游走至空簿。
// 自行做 Fisher-Yates，固定种子在不同标准库下也不依赖 shuffle 的实现。
void MarketGenerator::Plan() {
  auto symbol = [&]() {
    return unsigned(random_() % 5 == 0 ? 20 + random_() % 80 : random_() % 20);
  };
  for (int i = 0; i < 35; ++i) {
    unsigned s = symbol();
    steps_[i] = {Add, s};
    steps_[35 + i] = {i < 30 ? Cancel : Trade, s};
  }
  for (int i = 70; i < 100; ++i)
    steps_[i] = {i < 85   ? Same
                 : i < 90 ? Move
                 : i < 95 ? Reduce
                          : Fill,
                 symbol()};
  for (int i = 99; i > 0; --i)
    std::swap(steps_[i], steps_[random_() % (i + 1)]);
}
qlib::feed_event MarketGenerator::Next() {
  const auto index = seq_++;
  const auto seq = seq_, time = kEpoch + seq;
  const bool init = index < kInitial;
  if (!init && index % 100 == 0)
    Plan();
  const auto [kind, s] =
      init ? Step{Add, unsigned(index % kSymbols)} : steps_[index % 100];
  auto &live = live_[s];
  if (kind == Add) {
    const int pos = init ? index / kSymbols : random_() % (2 * kLevels);
    const auto side = pos % 2 ? qlib::side::sell : qlib::side::buy;
    Order o{seq, Price(s, side, (pos / 2) % kLevels),
            std::int64_t(10 + random_() % 91) * qlib::qty_scale, side};
    live.push_back(o);
    return qlib::order{seq,
                       seq,
                       o.price,
                       o.qty,
                       0,
                       nullptr,
                       nullptr,
                       s + 1,
                       side,
                       qlib::order_type::limit,
                       qlib::order_action::add,
                       time,
                       0};
  }
  if (live.empty())
    throw std::logic_error("空簿");
  auto &o = live[random_() % live.size()];
  if (kind == Same || kind == Move) {
    const auto old = o.qty;
    if (kind == Move) {
      std::int64_t price;
      do {
        price = Price(s, o.side, random_() % kLevels);
      } while (price == o.price);
      o.price = price;
    } else
      o.qty = (10 + std::int64_t(random_() % 91)) * qlib::qty_scale +
              (old % qlib::qty_scale == 0 ? 1 : 0);
    return qlib::order{seq,
                       o.id,
                       o.price,
                       old,
                       o.qty,
                       nullptr,
                       nullptr,
                       s + 1,
                       o.side,
                       qlib::order_type::limit,
                       qlib::order_action::modify,
                       time,
                       0};
  }
  const auto copy = o;
  const bool full = kind == Cancel || kind == Trade;
  auto qty = full ? o.qty : o.qty / 2;
  if (qty <= 0)
    throw std::logic_error("部分扣减量无效");
  if (full) {
    o = live.back();
    live.pop_back();
  } else
    o.qty -= qty;
  if (kind == Cancel || kind == Reduce)
    return qlib::cancel{seq, copy.id, qty, s + 1, copy.side, time, 0};
  const bool buy = copy.side == qlib::side::buy;
  return qlib::trade{seq,
                     buy ? copy.id : 0,
                     buy ? 0 : copy.id,
                     copy.price,
                     qty,
                     time,
                     s + 1,
                     copy.side,
                     0};
}
void CheckGenerator() {
  MarketGenerator a, b;
  std::array<int, 4> counts{};
  for (int i = 0; i < kInitial + 100000; ++i) {
    auto e = a.Next();
    auto x = testing::EncodeFeedEvent(e),
         y = testing::EncodeFeedEvent(b.Next());
    Require(x.storage == y.storage && x.size == y.size, "不可复现");
    if (i >= kInitial)
      ++counts[std::holds_alternative<qlib::order>(e)
                   ? int(std::get<qlib::order>(e).action)
               : std::holds_alternative<qlib::cancel>(e) ? 2
                                                         : 3];
  }
  Require(counts == std::array{35000, 20000, 35000, 10000}, "事件比例错误");
}
} // namespace qbook::e2e
