// 固定首个行组，从同一份 Arrow 输入回放；只测量各组 WriteTable。
// 运行前按 next_codec.py 编译并选择计时策略。输入每一列另输出到 stdout
// 计算摘要。
#include "next_codec.h"
#include "detail/OutputStreams.h"
#include <arrow/api.h>
#include <arrow/io/file.h>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <parquet/arrow/reader.h>
#include <parquet/arrow/writer.h>
#include <parquet/column_page.h>
#include <parquet/column_reader.h>
#include <parquet/file_reader.h>
#include <set>
#include <vector>

namespace {
static_assert(ARROW_VERSION_MAJOR == 26 && ARROW_VERSION_MINOR == 0 &&
              ARROW_VERSION_PATCH == 0);
constexpr int rows = 1024;
namespace fs = std::filesystem;
using Tables = std::vector<std::shared_ptr<arrow::Table>>;
using File = std::shared_ptr<arrow::io::RandomAccessFile>;

void Ensure(bool ok, const std::string &what) {
  if (!ok)
    throw std::runtime_error(what);
}
void Check(arrow::Status v) { Ensure(v.ok(), v.ToString()); }
template <class T> T Take(arrow::Result<T> v) {
  Check(v.status());
  return std::move(v).ValueOrDie();
}
std::ofstream Log(std::string name) {
  std::ofstream out;
  out.exceptions(std::ios::failbit | std::ios::badbit);
  out.open(name);
  return out;
}
File Map(const fs::path &path) {
  return Take(
      arrow::io::MemoryMappedFile::Open(path, arrow::io::FileMode::READ));
}
auto Reader(File file) {
  auto r = Take(parquet::arrow::OpenFile(file, arrow::default_memory_pool()));
  r->set_use_threads(false);
  return r;
}
int64_t Ns(clockid_t clock) {
  timespec t{};
  Ensure(clock_gettime(clock, &t) == 0, "时钟失败");
  return t.tv_sec * 1'000'000'000LL + t.tv_nsec;
}
struct Timing {
  int64_t wall, cpu;
};
Timing Measure(auto fn) {
  auto cpu = Ns(CLOCK_THREAD_CPUTIME_ID), start = Ns(CLOCK_MONOTONIC_RAW);
  auto status = fn();
  auto wall = Ns(CLOCK_MONOTONIC_RAW) - start,
       busy = Ns(CLOCK_THREAD_CPUTIME_ID) - cpu;
  Check(status);
  return {wall, busy};
}

template <class T> void Stats(const arrow::Array &data, std::ofstream &out) {
  auto &array = static_cast<const T &>(data);
  auto begin = array.raw_values();
  std::set<int64_t> distinct;
  int zeros = 0;
  int64_t delta = 0;
  for (int i = 0; i < rows; ++i) {
    const int64_t x = begin[i];
    distinct.insert(x);
    zeros += x == 0;
    if (i)
      delta += std::abs(x - int64_t(begin[i - 1]));
  }
  out << distinct.size() << ',' << zeros << ',' << delta << '\n';
  std::cout.write(reinterpret_cast<const char *>(begin), rows * sizeof(*begin));
}

Tables Load(const fs::path &path, int first, int n, bool trades) {
  auto r = Reader(Map(path));
  Tables data;
  auto profile = Log("fields.csv");
  profile << "batch,name,distinct,zeros,sum_abs_adjacent_delta\n";
  const std::vector<std::string> names =
      trades ? std::vector<std::string>{"seq",           "buy_order_id",
                                        "sell_order_id", "price",
                                        "qty",           "event_ns",
                                        "recv_ns",       "instrument_id",
                                        "side"}
             : std::vector<std::string>{"seq",      "order_id", "qty",
                                        "event_ns", "recv_ns",  "instrument_id",
                                        "side"};
  for (int i = 0; i < n; i++) {
    auto t = Take(r->ReadRowGroup(first + i));
    Check(t->ValidateFull());
    Ensure(t->num_rows() == rows && t->ColumnNames() == names,
           "输入行数或列名");
    for (int j = 0; j < t->num_columns(); j++) {
      auto col = t->column(j);
      Ensure(col->num_chunks() == 1 && !col->null_count(), "输入空值或跨块");
      auto &a = *col->chunk(0);
      profile << i << ',' << names[j] << ',';
      if (a.type_id() == arrow::Type::INT64)
        Stats<arrow::Int64Array>(a, profile);
      else if (a.type_id() == arrow::Type::UINT32)
        Stats<arrow::UInt32Array>(a, profile);
      else if (a.type_id() == arrow::Type::UINT8)
        Stats<arrow::UInt8Array>(a, profile);
      else
        throw std::runtime_error("输入类型");
    }
    data.push_back(t);
  }
  std::cout.flush();
  profile.close();
  return data;
}
void Verify(File f, const Tables &data, const std::string &policy,
            const std::string &revert) {
  auto r = Reader(f);
  auto reader = parquet::ParquetFileReader::Open(f);
  Ensure(r->num_row_groups() == int(data.size()), "输出组数");
  for (int i = 0; i < r->num_row_groups(); ++i) {
    auto t = Take(r->ReadRowGroup(i));
    Check(t->ValidateFull());
    Ensure(t->Equals(*data[i], true), "逐值或 Schema 元数据错误");
    auto rg = reader->RowGroup(i);
    for (int j = 0; j < t->num_columns(); ++j) {
      auto enc =
          nextcodec::Encoding(policy, t->schema()->field(j)->name(), revert);
      auto meta = rg->metadata()->ColumnChunk(j);
      const bool dict = enc == parquet::Encoding::RLE_DICTIONARY;
      Ensure(meta->compression() == parquet::Compression::ZSTD &&
                 dict == meta->has_dictionary_page(),
             "列编码");
      auto pages = rg->GetColumnPageReader(j);
      if (dict) {
        auto page = std::dynamic_pointer_cast<parquet::DictionaryPage>(
            pages->NextPage());
        Ensure(page && page->num_values() > 0 && page->num_values() <= rows,
               "字典页");
      }
      auto page =
          std::dynamic_pointer_cast<parquet::DataPageV1>(pages->NextPage());
      Ensure(page && page->encoding() == enc && page->num_values() == rows &&
                 !pages->NextPage(),
             "数据页");
    }
  }
}
void Run(const Tables &data, bool trades, const std::string &policy,
         const std::string &revert, int trial, std::ofstream &log,
         std::ofstream &checks) {
  auto path = "trial-" + std::to_string(trial) + ".parquet";
  auto out = qbook::detail::OpenExclusiveOutput(path);
  nextcodec::Builder p;
  p.compression(parquet::Compression::ZSTD);
  nextcodec::Apply(p, trades, policy, revert);
  parquet::ArrowWriterProperties::Builder a;
  a.store_schema()->set_use_threads(false);
  auto w = Take(parquet::arrow::FileWriter::Open(*data[0]->schema(),
                                                 arrow::default_memory_pool(),
                                                 out, p.build(), a.build()));
  std::vector<Timing> times(data.size());
  std::vector<int64_t> bytes(data.size());
  auto pos = Take(out->Tell());
  for (size_t i = 0; i < data.size(); i++) {
    times[i] = Measure([&] { return w->WriteTable(*data[i], rows); });
    auto end = Take(out->Tell());
    bytes[i] = end - pos;
    pos = end;
  }
  auto close = Measure([&] {
    ARROW_RETURN_NOT_OK(w->Close());
    return out->closed() ? arrow::Status::OK() : out->Close();
  });
  Verify(Map(path), data, policy, revert);
  for (size_t i = 0; i < data.size(); i++)
    log << trial << ',' << i << ',' << times[i].cpu << ',' << times[i].wall
        << ',' << bytes[i] << '\n';
  checks << trial << ',' << policy << ',' << revert << ','
         << fs::file_size(path) << ',' << close.cpu << ',' << close.wall << ','
         << data.size() * rows << '\n';
  log.flush();
  checks.flush();
  Ensure(fs::remove(path), "已核对回放文件清理失败");
}
} // namespace

int main(int argc, char **argv) try {
  Ensure(argc == 4, "用法 capture.parquet 起始组 组数");
  std::cout.exceptions(std::ios::badbit | std::ios::failbit);
  fs::path file(argv[1]);
  bool trades = file.filename() == "trades.parquet";
  Ensure(trades || file.filename() == "cancels.parquet", "输入表名");
  auto data = Load(file, std::stoi(argv[2]), std::stoi(argv[3]), trades);
  auto log = Log("batches.csv"), checks = Log("check.csv");
  log << "trial,batch,cpu_ns,wall_ns,bytes\n";
  checks << "trial,policy,revert,file_bytes,close_cpu_ns,close_wall_ns,checked_"
            "rows\n";
  std::string p, r;
  int n = 0;
  while (std::cin >> p >> r)
    Run(data, trades, p, r, ++n, log, checks);
  Ensure(n > 0 && std::cin.eof(), "未提供实验计划");
  log.close();
  checks.close();
} catch (const std::exception &e) {
  std::cerr << e.what() << '\n';
  return 1;
}
