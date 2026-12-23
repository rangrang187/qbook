// 独立回放同一组 orders 列数组。生成、读回、校验和 CSV 均在 WriteTable 计时之外。
#include "codec_policy.h"
#include "codec_pages.h"
#include "detail/OutputStreams.h"

#include <arrow/api.h>
#include <arrow/io/file.h>
#include <arrow/io/memory.h>
#include <parquet/arrow/reader.h>
#include <parquet/arrow/writer.h>

#include <array>
#include <cstdint>
#include <cstring>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <random>
#include <stdexcept>
#include <string>
#include <vector>

namespace {
namespace fs = std::filesystem;
using Tables = std::vector<std::shared_ptr<arrow::Table>>;
using Input = std::shared_ptr<arrow::io::RandomAccessFile>;
constexpr int kRows = 1024;
static_assert(ARROW_VERSION_MAJOR == 26 && ARROW_VERSION_MINOR == 0 && ARROW_VERSION_PATCH == 0);

void Require(bool ok, const std::string& why) {
  if (!ok) throw std::runtime_error(why);
}

void Check(const arrow::Status& status) {
  if (!status.ok()) throw std::runtime_error(status.ToString());
}

template<class T>
T Take(arrow::Result<T> result) {
  Check(result.status());
  return std::move(result).ValueOrDie();
}

std::ofstream Output(const fs::path& path) {
  std::ofstream f;
  f.exceptions(std::ios::failbit | std::ios::badbit);
  f.open(path);
  return f;
}

Input Map(const fs::path& path) {
  return Take(arrow::io::MemoryMappedFile::Open(path.string(), arrow::io::FileMode::READ));
}

auto OrdersSchema() {
  arrow::FieldVector fields;
  for (auto name : {"seq", "order_id", "price", "qty", "new_qty", "event_ns", "recv_ns"})
    fields.push_back(arrow::field(name, arrow::int64(), false));
  fields.push_back(arrow::field("instrument_id", arrow::uint32(), false));
  for (auto name : {"side", "type", "action"})
    fields.push_back(arrow::field(name, arrow::uint8(), false));
  return arrow::schema(std::move(fields), arrow::key_value_metadata(
      {"qbook.format_version", "qbook.price_scale", "qbook.qty_scale", "qbook.time_unit",
       "qbook.snapshot_depth", "qbook.side", "qbook.order_type", "qbook.order_action"},
      {"1", "10000000000", "100000000", "unix_epoch_ns", "1", "0:buy,1:sell",
       "0:limit,1:market", "0:add,1:modify"}));
}

// 仅观察编码对分布变化的敏感性。两个时钟分别产生重复值、抖动与偶发跳跃。
// 正 ID 乘奇数后保留低 63 位，仍是一一映射，同一个订单的 ID 始终相同。
struct Stress {
  std::mt19937_64 random{20261223};
  int64_t event = 1'700'000'000'000'000'000;
  int64_t recv = event + 50'000'000;

  int64_t Gap() {
    const auto n = random();
    if (n % 8 == 0) return 0;
    if (n % 512 == 1) return 50'000 + (n >> 9) % 1'000'000;
    return 1 + (n >> 9) % 3000;
  }

  void Change(std::shared_ptr<arrow::Table>& table) {
    std::array<arrow::Int64Builder, 4> changed;
    for (auto& b : changed) Check(b.Reserve(kRows));
    const auto ids = std::static_pointer_cast<arrow::Int64Array>(table->column(1)->chunk(0));
    for (int row = 0; row < kRows; ++row) {
      const int64_t id = ids->Value(row);
      Require(id > 0, "原始 ID 必须为正");
      event += Gap();
      recv = std::max(event, recv + Gap());
      changed[0].UnsafeAppend((uint64_t(id) * 0x9e3779b97f4a7c15ULL) & INT64_MAX);
      changed[1].UnsafeAppend((10'000 + random() % 4096) * 100'000'000);
      changed[2].UnsafeAppend(event);
      changed[3].UnsafeAppend(recv);
    }
    auto cols = table->columns();
    int index = 0;
    for (int col : {1, 2, 5, 6})
      cols[col] = std::make_shared<arrow::ChunkedArray>(Take(changed[index++].Finish()));
    table = arrow::Table::Make(table->schema(), std::move(cols));
    Check(table->ValidateFull());
  }
};

Tables Load(const fs::path& path, int first, int count, bool stress) {
  auto reader = Take(parquet::arrow::OpenFile(Map(path), arrow::default_memory_pool()));
  reader->set_use_threads(false);
  Require(first >= 0 && count > 0 && first <= reader->num_row_groups() - count,
          "采集文件的完整行组不足");
  const auto schema = OrdersSchema();
  Tables result(count);
  Stress generator;
  for (int i = 0; i < count; ++i) {
    auto& table = result[i];
    table = Take(reader->ReadRowGroup(first + i));
    Check(table->ValidateFull());
    Require(table->schema()->Equals(*schema, true) && table->num_rows() == kRows,
            "orders schema、元数据或行数不符");
    for (const auto& col : table->columns())
      Require(col->num_chunks() == 1 && col->null_count() == 0, "列含空值或跨块");
    if (stress) generator.Change(table);
    // 管道只传有效数值，按行组、列、行顺序由 Python 计算本阶段输入的 SHA-256。
    for (const auto& col : table->columns()) {
      const auto& array = col->chunk(0);
      auto width = array->type()->byte_width();
      const auto* values = array->data()->buffers[1]->data() + array->offset() * width;
      std::cout.write(reinterpret_cast<const char*>(values), kRows * width);
    }
  }
  std::cout.flush();
  return result;
}

int64_t Now(clockid_t clock) {
  timespec t{};
  if (clock_gettime(clock, &t) != 0) throw std::runtime_error("读取时钟失败");
  return t.tv_sec * 1'000'000'000LL + t.tv_nsec;
}

struct Timing {
  int64_t wall, cpu, bytes;
};

Timing Measure(auto operation) {
  const auto cpu = Now(CLOCK_THREAD_CPUTIME_ID);
  const auto wall = Now(CLOCK_MONOTONIC_RAW);
  auto status = operation();
  const auto elapsed = Now(CLOCK_MONOTONIC_RAW) - wall;
  const auto busy = Now(CLOCK_THREAD_CPUTIME_ID) - cpu;
  Check(status);
  return {elapsed, busy, 0};
}

struct Job {
  int trial;
  std::string sink, variant, codec;
};

void Verify(const Input& file, const Tables& tables, const Job& job) {
  auto reader = Take(parquet::arrow::OpenFile(file, arrow::default_memory_pool()));
  reader->set_use_threads(false);
  Require(reader->num_row_groups() == int(tables.size()), "输出行组数错误");
  for (int i = 0; i < reader->num_row_groups(); ++i) {
    auto saved = Take(reader->ReadRowGroup(i));
    Check(saved->ValidateFull());
    Require(saved->Equals(*tables[i], true), "第 " + std::to_string(i) + " 组读回不符");
  }
  auto pages = Output(fs::path("pages") / (std::to_string(job.trial) + ".csv"));
  qwcodec::CheckPages(file, job.variant, job.codec, pages);
  pages.close();
}

void Run(const Job& job, const Tables& tables, int first, int warm,
         std::ofstream& batches, std::ofstream& closes) {
  const auto path = "orders-" + std::to_string(job.trial) + ".parquet";
  std::shared_ptr<arrow::io::OutputStream> output;
  std::shared_ptr<arrow::io::BufferOutputStream> memory;
  if (job.sink == "memory") {
    // 在计时前为每组留 128 KiB，并实际触碰所有页，避免扩容及首次写入缺页。
    std::shared_ptr<arrow::ResizableBuffer> buf =
        Take(arrow::AllocateResizableBuffer(tables.size() * 131072));
    std::memset(buf->mutable_data(), 0, buf->size());
    memory = std::make_shared<arrow::io::BufferOutputStream>(buf);
    output = memory;
  } else {
    Require(job.sink == "file", "未知输出模式");
    output = qbook::detail::OpenExclusiveOutput(path);
  }
  parquet::WriterProperties::Builder properties;
  qwcodec::Configure(properties, job.variant, job.codec);
  parquet::ArrowWriterProperties::Builder arrow_properties;
  arrow_properties.store_schema()->set_use_threads(false);
  auto writer = Take(parquet::arrow::FileWriter::Open(*tables.front()->schema(),
      arrow::default_memory_pool(), output, properties.build(), arrow_properties.build()));
  std::vector<Timing> times(tables.size());
  const int64_t header = Take(output->Tell());
  int64_t pos = header;
  for (size_t i = 0; i < tables.size(); ++i) {
    const auto& table = *tables[i];
    times[i] = Measure([&] { return writer->WriteTable(table, kRows); });
    const auto end = Take(output->Tell());
    times[i].bytes = end - pos;
    pos = end;
  }
  const auto close = Measure([&] {
    ARROW_RETURN_NOT_OK(writer->Close());
    return output->closed() ? arrow::Status::OK() : output->Close();
  });
  for (int i = 0; i < int(times.size()); ++i) {
    const auto& t = times[i];
    batches << job.trial << ',' << i << ',' << first + i << ',' << (i < warm)
            << ',' << t.wall << ',' << t.cpu << ',' << t.bytes << '\n';
  }
  batches.flush();
  Input file;
  if (memory) {
    auto buffer = Take(memory->Finish());
    Require(buffer->size() <= int64_t(tables.size() * 131072), "内存输出超出预分配");
    file = std::make_shared<arrow::io::BufferReader>(std::move(buffer));
  } else {
    file = Map(path);
  }
  const auto total = Take(file->GetSize());
  Require(header == 4 && total > pos, "文件头或尾部大小错误");
  Verify(file, tables, job);
  Check(file->Close());
  closes << job.trial << ',' << job.sink << ',' << job.variant << ',' << job.codec
         << ',' << close.wall << ',' << close.cpu << ',' << header << ',' << total - pos
         << ',' << total << ",1\n" << std::flush;
  if (!memory) Require(fs::remove(path), "已核对的回放文件清理失败");
}
}  // namespace

int main(int argc, char** argv) try {
  Require(argc == 6, "用法 codec_replay orders.parquet 起始行组 预热组数 正式组数 captured|stress");
  const int first = std::stoi(argv[2]), warm = std::stoi(argv[3]), count = std::stoi(argv[4]);
  const std::string input = argv[5];
  Require(warm > 0 && warm <= 128 && count > 0 && count <= 2048 &&
          (input == "captured" || input == "stress"), "实验规模或输入类型错误");
  std::cout.exceptions(std::ios::failbit | std::ios::badbit);
  const auto tables = Load(argv[1], first, warm + count, input == "stress");
  Require(fs::create_directory("pages"), "已存在回放结果");
  auto batches = Output("batches.csv");
  auto closes = Output("closes.csv");
  batches << "trial,batch,group,warmup,wall_ns,cpu_ns,bytes\n";
  closes << "trial,sink,variant,codec,close_wall_ns,close_cpu_ns,open_bytes,close_bytes,total_bytes,verified\n";
  Job job{};
  int n = 0;
  while (std::cin >> job.trial >> job.sink >> job.variant >> job.codec) {
    Require(job.trial == ++n, "轮次编号不连续");
    std::cerr << n << ' ' << job.sink << ' ' << job.variant << ' ' << job.codec << '\n';
    Run(job, tables, first, warm, batches, closes);
  }
  Require(n > 0 && std::cin.eof(), "实验计划无效");
  batches.close();
  closes.close();
} catch (const std::exception& e) {
  std::cerr << e.what() << '\n';
  return 1;
}
