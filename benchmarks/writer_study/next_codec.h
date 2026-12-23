#pragma once

// 仅实验副本读取 QN_CODEC。撤单和成交分开，例 DPF:DPBF。
// 第一位控制 seq/event_ns/recv_ns，第二位控制订单号，成交第三位控制价格。
// K 保留字典，P 直接写，D 差分，B 字节拆分。末位 F 为 ZSTD -1，Z 为默认。
#include <cstdlib>
#include <parquet/properties.h>
#include <stdexcept>
#include <string>
#include <string_view>

namespace nextcodec {
using Builder = parquet::WriterProperties::Builder;
using E = parquet::Encoding;

inline E::type Encoding(std::string_view policy, std::string_view field,
                        std::string_view revert = {}) {
  if (revert == field)
    return E::RLE_DICTIONARY;
  char code = 'K';
  if (field == "seq" || field == "event_ns" || field == "recv_ns")
    code = policy[0];
  if (field == "order_id" || field == "buy_order_id" ||
      field == "sell_order_id")
    code = policy[1];
  if (field == "price")
    code = policy[2];
  switch (code) {
  case 'D':
    return E::DELTA_BINARY_PACKED;
  case 'P':
    return E::PLAIN;
  case 'B':
    return E::BYTE_STREAM_SPLIT;
  default:
    return E::RLE_DICTIONARY;
  }
}

inline void Apply(Builder &builder, bool trades, std::string_view p,
                  std::string_view revert = {}) {
  if (p.size() != (trades ? 4 : 3) ||
      std::string_view("KDP").find(p[0]) == p.npos ||
      std::string_view("KP").find(p[1]) == p.npos ||
      (trades && std::string_view("KPB").find(p[2]) == p.npos) ||
      std::string_view("ZF").find(p.back()) == p.npos)
    throw std::invalid_argument("QN_CODEC 格式错误");
  if (p.back() == 'F')
    builder.compression_level(-1);
  auto set = [&](const char *field) {
    const auto encoding = Encoding(p, field, revert);
    if (encoding != E::RLE_DICTIONARY)
      builder.disable_dictionary(field)->encoding(field, encoding);
  };
  for (auto f : {"seq", "event_ns", "recv_ns"})
    set(f);
  if (trades) {
    for (auto f : {"buy_order_id", "sell_order_id", "price"})
      set(f);
  } else {
    set("order_id");
  }
}

inline void Configure(Builder &builder, std::string_view file) {
  const char *raw = std::getenv("QN_CODEC");
  if (!raw || !*raw || std::string_view(raw) == "V9")
    return;
  std::string_view code(raw);
  auto split = code.find(':');
  if (split == code.npos)
    throw std::invalid_argument("QN_CODEC 需要两种策略");
  if (file == "trades.parquet")
    Apply(builder, true, code.substr(split + 1));
  if (file == "cancels.parquet")
    Apply(builder, false, code.substr(0, split));
}
} // namespace nextcodec
