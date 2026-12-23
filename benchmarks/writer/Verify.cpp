#include "Workload.h"
#include "support/ParquetReadback.h"
#include <algorithm>
#include <arrow/api.h>
#include <map>
#include <parquet/file_reader.h>
#include <set>
#include <tuple>
#include <unordered_map>

namespace qbook::writerbench {
namespace {
// 读回时复用 V5 的 schema、元数据、压缩校验。每列独立顺序前进，避免逐行扫描所有
// chunk。
struct Cursor {
  const arrow::Table &table;
  struct Position {
    int chunk = 0;
    Ns index = 0;
  };
  std::array<Position, 11> positions{};
  Ns rows = 0;
  explicit Cursor(const std::shared_ptr<arrow::Table> &t) : table(*t) {}
  Ns Next(int col) {
    auto &p = positions.at(col);
    const auto &c = *table.column(col);
    while (p.chunk < c.num_chunks() && p.index >= c.chunk(p.chunk)->length()) {
      ++p.chunk;
      p.index = 0;
    }
    if (p.chunk == c.num_chunks())
      throw std::runtime_error("DATA_LOSS: 缺少行");
    auto &a = *c.chunk(p.chunk);
    auto i = p.index++;
    switch (a.type_id()) {
    case arrow::Type::UINT8:
      return static_cast<const arrow::UInt8Array &>(a).Value(i);
    case arrow::Type::UINT32:
      return static_cast<const arrow::UInt32Array &>(a).Value(i);
    case arrow::Type::INT64:
      return static_cast<const arrow::Int64Array &>(a).Value(i);
    default: {
      auto &list = static_cast<const arrow::FixedSizeListArray &>(a);
      return static_cast<const arrow::Int64Array &>(*list.values())
          .Value(list.value_offset(i));
    }
    }
  }
  Ns Check(std::initializer_list<Ns> expected, int time) {
    int col = 0;
    Ns recv = 0;
    for (auto value : expected) {
      auto real = Next(col);
      if (col == time)
        recv = real;
      else if (real != value)
        throw std::runtime_error(
            "Parquet 字段不符: row=" + std::to_string(rows) +
            " column=" + table.field(col)->name());
      ++col;
    }
    ++rows;
    return recv;
  }
};
} // namespace
void Verify(const Trial &t) {
  auto runs = fs::directory_iterator("parquet");
  Require(runs != fs::directory_iterator{}, "无输出");
  auto path = runs->path();
  Require(++runs == fs::directory_iterator{}, "输出目录不唯一");
  const Ns count = kInitial + t.Count();
  auto tables = testing::ReadRunDirectory(path, count);
  Cursor orders(tables.orders), trades(tables.trades), cancels(tables.cancels),
      books(tables.books);
  Require(tables.levels->num_rows() == 0, "误写 L2");

  Workload source(t);
  for (Ns i = 1; i <= count; ++i) {
    auto value = source.Next();
    std::visit(
        [&](const auto &e) {
          using E = std::decay_t<decltype(e)>;
          auto id = e.instrument_id;
          if constexpr (std::is_same_v<E, qlib::order>)
            orders.Check({i, e.order_id, e.price, e.qty, e.new_qty, e.event_ns,
                          e.recv_ns, id, int(e.side), int(e.type),
                          int(e.action)},
                         -1);
          else if constexpr (std::is_same_v<E, qlib::trade>)
            trades.Check({i, e.buy_order_id, e.sell_order_id, e.price, e.qty,
                          e.event_ns, e.recv_ns, id, int(e.side)},
                         -1);
          else if constexpr (std::is_same_v<E, qlib::cancel>)
            cancels.Check(
                {i, e.order_id, e.qty, e.event_ns, e.recv_ns, id, int(e.side)},
                -1);
          else
            throw std::runtime_error("未知行情");
        },
        value);
    if (source.Period(i - kInitial))
      for (int id = 1; id <= kSymbols; id++) {
        auto b = source.Snapshot(id);
        books.Check({b.event_ns, b.recv_ns, id, b.bid_price[0], b.bid_qty[0],
                     b.ask_price[0], b.ask_qty[0]},
                    -1);
      }
  }
  for (auto c : {&orders, &cancels, &trades, &books})
    Require(c->rows == c->table.num_rows(), "多余记录");
  // 分离列块压缩率和实际文件大小，后者还包含文件头、页索引和 footer。
  auto sizes = Output("compression.csv");
  sizes << "file,rows,uncompressed,compressed,bytes\n";
  for (auto name : {"orders.parquet", "trades.parquet", "cancels.parquet",
                    "levels.parquet", "books.parquet"}) {
    auto file = path / name;
    auto reader = parquet::ParquetFileReader::OpenFile(file.string(), false);
    auto meta = reader->metadata();
    Ns raw = 0, compressed = 0;
    for (int i = 0; i < meta->num_row_groups(); ++i) {
      auto group = meta->RowGroup(i);
      for (int j = 0; j < group->num_columns(); ++j) {
        auto col = group->ColumnChunk(j);
        raw += col->total_uncompressed_size();
        compressed += col->total_compressed_size();
      }
    }
    sizes << name << ',' << meta->num_rows() << ',' << raw << ',' << compressed
          << ',' << fs::file_size(file) << '\n';
  }
  sizes.close();
  Signal("verified", std::to_string(count));
}
} // namespace qbook::writerbench
