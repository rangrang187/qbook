#pragma once

// 只在 Writer 实验副本中使用。每次打开 orders.parquet 时固定策略，生产库不引用。
#include <arrow/util/compression.h>
#include <arrow/result.h>
#include <parquet/properties.h>
#include <array>
#include <stdexcept>
#include <string>
#include <string_view>

namespace qwcodec {
inline constexpr std::array<const char*, 11> Fields{
    "seq", "order_id", "price", "qty", "new_qty", "event_ns", "recv_ns",
    "instrument_id", "side", "type", "action"};

inline int DefaultLevel() {
  return arrow::util::Codec::DefaultCompressionLevel(arrow::Compression::ZSTD).ValueOrDie();
}
inline int FastLevel() {
  return DefaultLevel() == 1 ? -1 : 1;
}

inline arrow::Compression::type Compression(std::string_view codec) {
  if (codec == "default" || codec == "fast") return arrow::Compression::ZSTD;
  if (codec == "snappy") return arrow::Compression::SNAPPY;
  if (codec == "none") return arrow::Compression::UNCOMPRESSED;
  throw std::invalid_argument("未知压缩策略");
}

// 返回数据页编码。字典页自身仍为 PLAIN，不能据此判断整列编码。
inline parquet::Encoding::type Encoding(std::string_view v, std::string_view field) {
  using E = parquet::Encoding;
  if (v != "V3" && v != "V4" && v != "V5" && v != "V6" && v != "V7" &&
      v != "V8" && v != "V9" && v != "V10") throw std::invalid_argument("未知编码策略");
  if (field == "price") {
    if (v == "V8" || v == "V9") return E::BYTE_STREAM_SPLIT;
    if (v == "V7" || v == "V10") return E::PLAIN;
  }
  const bool delta3 = v == "V6" || v == "V9" || v == "V10";
  if (delta3 || v == "V4" || v == "V5") {
    if (field == "seq" || field == "event_ns")
      return v == "V4" ? E::PLAIN : E::DELTA_BINARY_PACKED;
    if (field == "recv_ns") return delta3 ? E::DELTA_BINARY_PACKED : E::PLAIN;
    if (field == "order_id") return E::PLAIN;
  }
  return E::RLE_DICTIONARY;
}

inline void Configure(parquet::WriterProperties::Builder& properties,
                      std::string_view variant, std::string_view codec) {
  properties.compression(Compression(codec));
  if (codec == "fast") properties.compression_level(FastLevel());
  for (const auto field : Fields) {
    const auto encoding = Encoding(variant, field);
    if (encoding != parquet::Encoding::RLE_DICTIONARY)
      properties.disable_dictionary(field)->encoding(field, encoding);
  }
}
}  // namespace qwcodec
