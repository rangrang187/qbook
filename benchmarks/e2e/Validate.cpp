#include "MarketGenerator.h"
#include "Trial.h"
#include "support/ParquetReadback.h"
#include <algorithm>
#include <arrow/api.h>
#include <map>
#include <parquet/file_reader.h>
#include <set>
#include <tuple>
#include <unordered_map>

namespace qbook::e2e {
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
struct Node {
  unsigned id;
  int side;
  Ns price, qty, priority;
};
using Top = std::array<Ns, 6>;
// 独立模型只使用标准容器维护数量和优先级，不调用生产 Orderbook 的业务方法。
class Model {
  std::unordered_map<Ns, Node> nodes;
  std::array<std::array<std::map<Ns, Ns>, 2>, kSymbols + 1> depth;
  void Change(const Node &n, Ns qty) {
    auto &levels = depth.at(n.id).at(n.side);
    auto &v = levels[n.price];
    v += qty;
    if (v == 0)
      levels.erase(n.price);
  }
  void Reduce(Ns key, unsigned id, int side, Ns qty, Ns price = 0) {
    auto &n = nodes.at(key);
    if (n.id != id || n.side != side || qty <= 0 || qty > n.qty ||
        (price && n.price != price))
      throw std::runtime_error("无效扣减");
    Change(n, -qty);
    n.qty -= qty;
    if (!n.qty)
      nodes.erase(key);
  }

public:
  void Apply(const qlib::order &e) {
    if (e.action == qlib::order_action::add) {
      Node n{e.instrument_id, int(e.side), e.price, e.qty, e.seq};
      if (e.qty <= 0 || !nodes.emplace(e.order_id, n).second)
        throw std::runtime_error("无效新增");
      Change(n, n.qty);
    } else {
      auto &n = nodes.at(e.order_id);
      if (n.id != e.instrument_id || n.side != int(e.side) || e.new_qty <= 0 ||
          (n.price == e.price && n.qty == e.new_qty))
        throw std::runtime_error("无效修改");
      Change(n, -n.qty);
      if (n.price != e.price)
        n.priority = e.seq;
      n.price = e.price;
      n.qty = e.new_qty;
      Change(n, n.qty);
    }
  }
  void Apply(const qlib::cancel &e) {
    Reduce(e.order_id, e.instrument_id, int(e.side), e.qty);
  }
  void Apply(const qlib::trade &e) {
    Reduce(e.buy_order_id ? e.buy_order_id : e.sell_order_id, e.instrument_id,
           e.buy_order_id ? 0 : 1, e.qty, e.price);
  }
  Top Snapshot(unsigned id, Ns recv) {
    auto &[b, a] = depth.at(id);
    return {id,
            recv,
            b.empty() ? 0 : b.rbegin()->first,
            b.empty() ? 0 : b.rbegin()->second,
            a.empty() ? 0 : a.begin()->first,
            a.empty() ? 0 : a.begin()->second};
  }
  void Final() {
    std::map<std::tuple<unsigned, int, Ns, Ns>, Ns> ordered;
    for (auto &[key, n] : nodes)
      ordered[{n.id, n.side, n.price, n.priority}] = key;
    std::unordered_map<Ns, Ns> prev;
    Ns last = 0;
    for (auto &[unused, key] : ordered) {
      auto &n = nodes.at(key);
      if (last &&
          (nodes.at(last).id != n.id || nodes.at(last).price != n.price ||
           nodes.at(last).side != n.side))
        last = 0;
      prev[key] = last;
      last = key;
    }
    std::ifstream in("final.txt");
    unsigned id;
    int side;
    Ns price, qty, key, p;
    while (in >> id >> key >> side >> price >> qty >> p) {
      const auto &n = nodes.at(key);
      if (n.id != id || n.side != side || n.price != price || n.qty != qty ||
          prev.at(key) != p)
        throw std::runtime_error("订单或 FIFO 不符");
      prev.erase(key);
    }
    Require(in.eof() && prev.empty(), "缺少最终订单");
  }
};
} // namespace
void Validate(const Trial &t) {
  auto runs = fs::directory_iterator("parquet");
  Require(runs != fs::directory_iterator{}, "无输出");
  auto path = runs->path();
  Require(++runs == fs::directory_iterator{}, "输出目录不唯一");
  const Ns count = kInitial + t.Count();
  auto tables = testing::ReadRunDirectory(path, count);
  Cursor orders(tables.orders), trades(tables.trades), cancels(tables.cancels),
      books(tables.books);
  Require(tables.levels->num_rows() == 0, "误写 L2");
  std::unordered_multimap<Ns, Top> observed;
  for (Ns row = 0; row < tables.books->num_rows(); ++row) {
    auto time = books.Next(0);
    auto recv = books.Next(1);
    auto id = books.Next(2);
    observed.emplace(time, Top{id, recv, books.Next(3), books.Next(4),
                               books.Next(5), books.Next(6)});
  }
  std::ifstream meta("service.csv");
  std::string header;
  std::getline(meta, header);
  Ns lo, hi;
  char comma;
  Require(bool(meta >> lo >> comma >> hi) && lo > 0 && hi >= lo, "时钟异常");
  MarketGenerator gen;
  Model model;
  std::ifstream adds("add.bin", std::ios::binary);
  for (Ns i = 1; i <= count; ++i) {
    auto ev = gen.Next();
    Ns recv = 0;
    unsigned id = 0, kind = 0;
    std::visit(
        [&](auto &e) {
          using E = std::decay_t<decltype(e)>;
          id = e.instrument_id;
          if constexpr (std::is_same_v<E, qlib::order>) {
            recv = orders.Check({i, e.order_id, e.price, e.qty, e.new_qty,
                                 e.event_ns, 0, id, int(e.side), int(e.type),
                                 int(e.action)},
                                6);
          } else if constexpr (std::is_same_v<E, qlib::trade>) {
            kind = 1;
            recv = trades.Check({i, e.buy_order_id, e.sell_order_id, e.price,
                                 e.qty, e.event_ns, 0, id, int(e.side)},
                                6);
          } else if constexpr (std::is_same_v<E, qlib::cancel>) {
            kind = 2;
            recv = cancels.Check(
                {i, e.order_id, e.qty, e.event_ns, 0, id, int(e.side)}, 4);
          }
          if constexpr (!std::is_same_v<E, qlib::level>)
            model.Apply(e);
        },
        ev);
    if (recv < lo || recv > hi)
      throw std::runtime_error("本机接收时间越界");
    if (t.Timed() && i > kInitial) {
      std::uint64_t x;
      if (!adds.read(reinterpret_cast<char *>(&x), 8) || (x >> 62) != kind)
        throw std::runtime_error("Add 序号关联错误");
    }
    auto [first, end] = observed.equal_range(kEpoch + i);
    for (auto k = first; k != end; ++k)
      if (k->second != model.Snapshot(id, recv))
        throw std::runtime_error("快照不符");
    observed.erase(first, end);
  }
  Require(observed.empty() && orders.rows == orders.table.num_rows() &&
              trades.rows == trades.table.num_rows() &&
              cancels.rows == cancels.table.num_rows(),
          "多余记录");
  model.Final();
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
} // namespace qbook::e2e
