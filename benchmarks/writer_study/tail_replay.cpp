// 落盘后的离线工具。抽取时按物理行组累计行数交叉核对，回放时逐行读回。
#include "codec_policy.h"
#include "next_codec.h"
#include "detail/OutputStreams.h"
#include <arrow/api.h>
#include <arrow/io/file.h>
#include <arrow/io/memory.h>
#include <parquet/arrow/reader.h>
#include <parquet/arrow/writer.h>
#include <parquet/file_reader.h>
#include <ctime>
#include <filesystem>
#include <iostream>
#include <vector>

namespace {
namespace fs = std::filesystem;
using Table = std::shared_ptr<arrow::Table>;
using Input = std::shared_ptr<arrow::io::RandomAccessFile>;
using Output = std::shared_ptr<arrow::io::OutputStream>;
static_assert(ARROW_VERSION_MAJOR == 26 && ARROW_VERSION_MINOR == 0 && ARROW_VERSION_PATCH == 0);

void Need(bool ok, const char* message) {
  if (!ok) throw std::runtime_error(message);
}
void Check(arrow::Status s) {
  if (!s.ok()) throw std::runtime_error(s.ToString());
}
template<typename T> T Take(arrow::Result<T> r) {
  Check(r.status());
  return std::move(r).ValueOrDie();
}
Input Map(const fs::path& path) {
  return Take(arrow::io::MemoryMappedFile::Open(path, arrow::io::FileMode::READ));
}
auto Reader(Input f) {
  auto reader = Take(parquet::arrow::OpenFile(f, arrow::default_memory_pool()));
  reader->set_use_threads(false);
  return reader;
}
auto Writer(Output out, const Table& data, const std::string& kind) {
  parquet::WriterProperties::Builder p;
  p.compression(parquet::Compression::ZSTD);
  if (kind == "orders") qwcodec::Configure(p, std::getenv("QW_VARIANT"), std::getenv("QW_CODEC"));
  nextcodec::Configure(p, kind + ".parquet");
  parquet::ArrowWriterProperties::Builder a;
  a.store_schema()->set_use_threads(false);
  return Take(parquet::arrow::FileWriter::Open(*data->schema(), arrow::default_memory_pool(),
                                               out, p.build(), a.build()));
}
void Verify(Input f, const std::vector<Table>& data) {
  auto r = Reader(f);
  Need(r->num_row_groups() == int(data.size()), "回放行组数不符");
  for (int i = 0; i < r->num_row_groups(); ++i) {
    auto check = Take(r->ReadRowGroup(i));
    Check(check->ValidateFull());
    Need(data[i]->Equals(*check, true), "Schema、元数据或记录不一致");
  }
}
void Extract(const fs::path& input, const std::string& kind, const fs::path& path) {
  auto r = Reader(Map(input));
  auto meta = r->parquet_reader()->metadata();
  std::vector<Table> data;
  int64_t total = 0;
  for (int i = 0; i < r->num_row_groups(); ++i) {
    int64_t offset, rows;
    int take;
    Need(bool(std::cin >> offset >> rows >> take), "缺少行组范围");
    Need(offset == total && rows == meta->RowGroup(i)->num_rows(), "行组范围不符");
    total += rows;
    if (take) {
      auto table = Take(r->ReadRowGroup(i));
      Check(table->ValidateFull());
      Need(table->num_rows() == rows, "读回行数不符");
      data.push_back(std::move(table));
    }
  }
  std::string excess;
  Need(!(std::cin >> excess) && total == meta->num_rows(), "行组总数不符");
  if (data.empty()) return;
  auto out = qbook::detail::OpenExclusiveOutput(path);
  auto w = Writer(out, data[0], kind);
  for (const auto& t : data) Check(w->WriteTable(*t, t->num_rows()));
  Check(w->Close());
  if (!out->closed()) Check(out->Close());
  Verify(Map(path), data);
}
int64_t Now(clockid_t c) {
  timespec t{};
  Need(clock_gettime(c, &t) == 0, "计时失败");
  return t.tv_sec * 1000000000LL + t.tv_nsec;
}
// 每个目标和对照在同一个文件内轮换次序。预热、创建和关闭不计入单批耗时。
void Replay(const fs::path& input, const std::string& kind, const fs::path& scratch) {
  auto r = Reader(Map(input));
  std::vector<Table> data;
  for (int i = 0; i < r->num_row_groups(); ++i) data.push_back(Take(r->ReadRowGroup(i)));
  int target, control, pair, rounds;
  while (std::cin >> target >> control >> pair >> rounds) {
    Need(target >= 0 && control >= 0 && target != control &&
             std::max(target, control) < int(data.size()) && rounds > 0, "无效对照");
    for (int pass = 0; pass < 2; ++pass) {
      bool disk = (pass + pair) % 2;
      auto path = scratch / ("replay-" + kind + "-" + std::to_string(pair) + ".parquet");
      std::shared_ptr<arrow::io::BufferOutputStream> mem;
      Output out;
      if (disk) out = qbook::detail::OpenExclusiveOutput(path);
      else out = mem = Take(arrow::io::BufferOutputStream::Create((rounds+2)*2*131072));
      auto w = Writer(out, data[target], kind);
      std::vector<Table> order;
      for (int i = -2; i < rounds; ++i) {
        for (int j = 0; j < 2; ++j) {
          const int idx = (i + j + pair) % 2 ? target : control;
          const auto& t = data[idx];
          order.push_back(t);
          auto pos = Take(out->Tell());
          auto cpu = Now(CLOCK_THREAD_CPUTIME_ID);
          auto begin = Now(CLOCK_MONOTONIC);
          auto status = w->WriteTable(*t, t->num_rows());
          auto wall = Now(CLOCK_MONOTONIC) - begin;
          auto busy = Now(CLOCK_THREAD_CPUTIME_ID) - cpu;
          Check(status);
          if (i >= 0)
            std::cout << pair << ',' << i << ',' << j << ',' << (disk ? "file" : "memory")
                      << ',' << (idx == target ? "case" : "normal") << ',' << wall << ','
                      << busy << ',' << Take(out->Tell()) - pos << '\n';
        }
      }
      Check(w->Close());
      if (disk) {
        if (!out->closed()) Check(out->Close());
        Verify(Map(path), order);
        Need(fs::remove(path), "清理已核验的临时文件失败");
      } else Verify(std::make_shared<arrow::io::BufferReader>(Take(mem->Finish())), order);
    }
  }
}
}
int main(int argc, char** argv) {
  try {
    Need(argc == 5 && std::getenv("QW_VARIANT") && std::getenv("QW_CODEC") &&
             std::getenv("QN_CODEC"), "缺少参数");
    if (std::string_view(argv[1]) == "extract") Extract(argv[2], argv[3], argv[4]);
    else if (std::string_view(argv[1]) == "replay") Replay(argv[2], argv[3], argv[4]);
    else throw std::invalid_argument("未知操作");
  } catch (const std::exception& e) {
    std::cerr << e.what() << '\n';
    return 1;
  }
}
