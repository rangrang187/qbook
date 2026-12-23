#pragma once
#include <array>
#include <qlib/common.h>
#include <random>
#include <vector>
namespace qbook::e2e {
// 负载版本固定参数，改变分布时同时更新实验标识和回归断言。
constexpr int kSymbols = 100, kInitial = 100000, kLevels = 20;
constexpr std::int64_t kEpoch = 1700000000000000000LL;
class MarketGenerator {
public:
  qlib::feed_event Next();

private:
  enum Kind { Add, Same, Move, Cancel, Reduce, Trade, Fill };
  struct Step {
    Kind kind;
    unsigned symbol;
  };
  struct Order {
    std::int64_t id, price, qty;
    qlib::side side;
  };
  std::mt19937_64 random_{42};
  std::array<std::vector<Order>, kSymbols> live_;
  std::array<Step, 100> steps_{};
  std::int64_t seq_ = 0;
  void Plan();
};
} // namespace qbook::e2e
