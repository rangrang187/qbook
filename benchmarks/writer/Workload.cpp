#include "Workload.h"
#include <arrow/util/compression.h>
#include <cstring>
namespace qbook::writerbench {
Workload::Workload(const Trial &t)
    : trial(t), level(kInitial + t.Count() + 1) {}
qlib::record Workload::Next() {
  return std::visit(
      [&](auto v) -> qlib::record {
        using T = decltype(v);
        auto s = v.instrument_id;
        // 使用同一可复现的模拟接收时间，避免 A/B/C
        // 的列压缩输入不同。与计时钟隔离。
        auto i = v.seq;
        v.recv_ns = kEpoch + trial.Due(i) +
                    ((std::uint64_t(i) * 11400714819323198485ULL) >> 56);
        last[s] = v.event_ns;
        receive[s] = v.recv_ns;
        if constexpr (std::is_same_v<T, qlib::order>) {
          auto k = v.order_id;
          auto d = std::abs(v.price - (99 + s) * qlib::price_scale) /
                       (qlib::price_scale / 100) -
                   1;
          if (d < 0 || d >= 20)
            throw std::runtime_error("价格范围");
          bool add = v.action == qlib::order_action::add;
          if (!add)
            qty[s][level[k]] -= v.qty;
          level[k] = int(v.side) * 20 + d;
          qty[s][level[k]] += add ? v.qty : v.new_qty;
        } else if constexpr (std::is_same_v<T, qlib::trade>) {
          qty[s][level[v.buy_order_id ? v.buy_order_id : v.sell_order_id]] -=
              v.qty;
        } else if constexpr (std::is_same_v<T, qlib::cancel>) {
          qty[s][level[v.order_id]] -= v.qty;
        } else
          throw std::runtime_error("L2");
        return v;
      },
      gen.Next());
}
qlib::book Workload::Snapshot(int s) const {
  qlib::book b{};
  b.instrument_id = s;
  b.event_ns = last[s];
  b.recv_ns = receive[s];
  for (int side = 0; side < 2; ++side)
    for (int i = 0; i < 20; ++i) {
      auto q = qty[s][side * 20 + i];
      if (q < 0)
        throw std::runtime_error("快照为负");
      if (!q)
        continue;
      (side ? b.ask_qty : b.bid_qty)[0] = q;
      (side ? b.ask_price : b.bid_price)[0] =
          (99 + s) * qlib::price_scale +
          (side ? 1 : -1) * (i + 1) * (qlib::price_scale / 100);
      break;
    }
  return b;
}
// 五列分别做可逆差分，分块 ZSTD。第一列保存时间原点，第五列高位带有类型。
void Store(const std::vector<Stamp> &sent,
           const std::vector<Completion> &done) {
  auto codec =
      arrow::util::Codec::Create(arrow::Compression::ZSTD, 1).ValueOrDie();
  auto f = Output("times.zst");
  constexpr size_t block = 262144;
  std::vector<Ns> parts(block * 5);
  std::vector<uint8_t> buf(codec->MaxCompressedLen(parts.size() * 8, nullptr));
  for (size_t off = 0; off < sent.size(); off += block) {
    auto n = std::min(block, sent.size() - off);
    for (size_t j = 0; j < n; j++) {
      auto i = off + j;
      auto [a, b, c] = sent[i];
      auto [p, q] = done[i];
      parts[j] = j ? a - sent[i - 1].attempt : a;
      parts[n + j] = b - a;
      parts[2 * n + j] = c - b;
      parts[3 * n + j] = j ? p - done[i - 1].pop : p;
      parts[4 * n + j] = q - p;
    }
    auto input = reinterpret_cast<const uint8_t *>(parts.data());
    auto size = codec->Compress(40 * n, input, buf.size(), buf.data());
    if (!size.ok())
      throw std::runtime_error(size.status().ToString());
    Ns h[] = {Ns(n), *size};
    f.write(reinterpret_cast<char *>(h), 16);
    f.write(reinterpret_cast<char *>(buf.data()), *size);
  }
  f.close();
}
} // namespace qbook::writerbench
