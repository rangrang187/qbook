#pragma once
#include "e2e/MarketGenerator.h"
#include "e2e/Trial.h"
namespace qbook::writerbench {
using namespace e2e;
constexpr Ns second = 1000000000;
struct Workload {
  explicit Workload(const Trial &);
  qlib::record Next();
  qlib::book Snapshot(int symbol) const;
  bool Period(Ns completed) const {
    return completed > 0 && completed % (3 * trial.rate) == 0;
  }
  Ns Books() const { return trial.Count() / (3 * trial.rate) * kSymbols; }

private:
  Trial trial;
  MarketGenerator gen;
  // MBO 的价格只落在固定的 40 个价位，保存订单所在价位即可生成深度一快照。
  std::vector<unsigned char> level;
  std::array<std::array<Ns, 40>, 101> qty{};
  std::array<Ns, 101> last{}, receive{};
};
void Verify(const Trial &);
struct Stamp {
  Ns attempt, before, after;
};
struct Completion {
  Ns pop, add;
};
void Store(const std::vector<Stamp> &, const std::vector<Completion> &);
} // namespace qbook::writerbench
