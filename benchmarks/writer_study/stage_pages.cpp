// 独立读回 probe-1 的 orders 文件。批次编号跨文件递增，行组编号只在 orders 内递增。
#include <arrow/io/file.h>
#include <arrow/io/memory.h>
#include <arrow/result.h>
#include <parquet/column_page.h>
#include <parquet/column_reader.h>
#include <parquet/file_reader.h>

#include <array>
#include <charconv>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>

namespace {
using namespace parquet;
constexpr std::array names{"seq", "order_id", "price", "qty", "new_qty", "event_ns",
                           "recv_ns", "instrument_id", "side", "type", "action"};
struct Totals {
  int64_t rows{}, dictionary_values{}, dictionary_bytes{}, data_bytes{}, chunk_bytes{};
  int64_t window_chunks{}, window_rows{}, window_dictionary_values{};
};

void Check(bool ok, const char* reason) {
  if (!ok) throw std::runtime_error(reason);
}

// 两份 CSV 都是实验程序写出的固定字段，不含引号。严格核对列序再取数字。
int64_t Number(std::string_view& line, bool last = false) {
  int64_t n{};
  const auto end = line.data() + line.size();
  const auto [p, ec] = std::from_chars(line.data(), end, n);
  Check(ec == std::errc{} && n >= 0 && (last ? p == end : p != end && *p == ','),
        "CSV 数值格式异常");
  line.remove_prefix(p - line.data() + !last);
  return n;
}

template<class T>
T Take(::arrow::Result<T> result) {
  if (!result.ok()) throw std::runtime_error(result.status().ToString());
  return std::move(result).ValueOrDie();
}

void Audit(const std::filesystem::path& root) {
  auto file = Take(::arrow::io::MemoryMappedFile::Open(
      (root / "probe-1-sample.parquet").string(), ::arrow::io::FileMode::READ));
  auto reader = ParquetFileReader::Open(file);
  auto meta = reader->metadata();
  Check(meta->num_columns() == int(names.size()) && meta->num_row_groups() > 0,
        "orders 列数或行组数异常");
  std::ifstream batches(root / "probe-1/batches.csv"), raw(root / "probe-1/stages_raw.csv");
  std::ifstream writes(root / "probe-1/write.csv"), origin_file(root / "probe-1/origin");
  int64_t origin{};
  Check(bool(origin_file >> origin) && origin > 0, "缺少有效起点");
  std::string line;
  Check(std::getline(writes, line) && line == "start,end", "write.csv 表头异常");
  Check(std::getline(batches, line) && line == "time,rows,file", "batches.csv 表头异常");
  Check(std::getline(raw, line) &&
            line == "batch,col,cpu,start,codec,pre_free,post_free,second_z,first_w_end,first_z,"
                    "last_z,compress,first_w,last_w,write,release,bytes,input,packed,z1,in1,"
                    "out1,nwrite,nz,nfree", "stages_raw.csv 表头异常");
  std::array<Totals, names.size()> totals{};
  int group = 0;
  for (int64_t batch = 0; std::getline(batches, line); ++batch) {
    std::string_view filename(line);
    Number(filename);
    auto rows = Number(filename);
    bool orders = filename == "orders.parquet";
    int columns = orders ? int(names.size()) : filename == "trades.parquet" ? 9 : 7;
    Check(orders || filename == "trades.parquet" || filename == "cancels.parquet" ||
          filename == "levels.parquet" || filename == "books.parquet", "未知文件");
    Check(bool(std::getline(writes, line)), "缺少 WriteTable 时间");
    std::string_view times(line);
    auto start = Number(times);
    Check(Number(times, true) >= start, "WriteTable 时间逆序");
    const bool window = start - origin >= 5'000'000'000 && start - origin < 20'000'000'000;
    if (orders && window) Check(rows == 1024, "正式窗口有非整批 orders");
    if (orders) Check(group < meta->num_row_groups(), "缺少 orders 行组");
    auto rg = orders ? meta->RowGroup(group) : nullptr;
    if (orders) Check(rows > 0 && rows == rg->num_rows(), "行组行数与批次不符");
    for (int col = 0; col < columns; ++col) {
      try {
        Check(bool(std::getline(raw, line)), "缺少列记录");
        std::string_view fields(line);
        std::array<int64_t, 25> v{};
        for (size_t i = 0; i < v.size(); ++i) v[i] = Number(fields, i + 1 == v.size());
        Check(v[0] == batch && v[1] == col, "列记录顺序不符");
        if (!orders) continue;
        auto chunk = rg->ColumnChunk(col);
        auto desc = meta->schema()->Column(col);
        Check(chunk->path_in_schema()->ToDotString() == names[col] &&
              chunk->num_values() == rows && chunk->compression() == Compression::ZSTD &&
              chunk->has_dictionary_page() && v[23] == 2, "列名、值数、压缩或字典异常");
        auto offset = chunk->dictionary_page_offset();
        auto bytes = chunk->total_compressed_size();
        Check(bytes > 0 && bytes == v[16], "列块尺寸与 write 字节数不符");
        // PageReader 达到声明的值数就可能返回 EOF，再检查实际消耗的字节数以排除尾页。
        auto stream = std::make_shared<::arrow::io::BufferReader>(Take(file->ReadAt(offset, bytes)));
        auto pages = PageReader::Open(stream, rows, chunk->compression(),
                                      default_reader_properties(), *desc);
        auto dict = std::dynamic_pointer_cast<DictionaryPage>(pages->NextPage());
        Check(dict && dict->encoding() == Encoding::PLAIN && dict->num_values() > 0 &&
              dict->num_values() <= rows && dict->size() == v[20] &&
              Take(stream->Tell()) == chunk->data_page_offset() - offset,
              "首个压缩输入与 PLAIN 字典页不符");
        auto& t = totals[col];
        t.dictionary_values += dict->num_values();
        t.dictionary_bytes += dict->size();
        if (window) {
          ++t.window_chunks;
          t.window_rows += rows;
          t.window_dictionary_values += dict->num_values();
        }
        auto data = std::dynamic_pointer_cast<DataPageV1>(pages->NextPage());
        Check(data && data->encoding() == Encoding::RLE_DICTIONARY &&
              data->num_values() == rows && data->size() == v[17] - v[20],
              "第二个压缩输入与 RLE_DICTIONARY 数据页不符");
        t.rows += rows;
        t.data_bytes += data->size();
        t.chunk_bytes += bytes;
        Check(Take(stream->Tell()) == bytes && !pages->NextPage(), "列块有额外页面或尾部字节");
      } catch (const std::exception& e) {
        std::cerr << "batch=" << batch << " col=" << col << " ";
        throw;
      }
    }
    group += orders;
  }
  Check(batches.eof() && !std::getline(raw, line) && raw.eof() &&
        !std::getline(writes, line) && writes.eof() && totals[0].window_chunks > 0 &&
        group == meta->num_row_groups() && totals[0].rows == meta->num_rows(),
        "总行数、行组或 CSV 尾部不符");
  std::ofstream out;
  out.exceptions(std::ios::failbit | std::ios::badbit);
  out.open(root / "pages.csv");
  out << "column,rows,chunks,dictionary_pages,data_pages,dictionary_values,dictionary_bytes,"
         "data_bytes,chunk_bytes,codec,dictionary_encoding,data_encoding,"
         "window_chunks,window_rows,window_dictionary_values\n";
  for (size_t col = 0; col < totals.size(); ++col) {
    const auto& t = totals[col];
    out << names[col] << ',' << t.rows << ',' << group << ',' << group << ',' << group << ','
        << t.dictionary_values << ',' << t.dictionary_bytes << ',' << t.data_bytes << ','
        << t.chunk_bytes << ",ZSTD,PLAIN,RLE_DICTIONARY," << t.window_chunks << ','
        << t.window_rows << ',' << t.window_dictionary_values << '\n';
  }
  out.close();
}
}  // namespace

int main(int argc, char** argv) try {
  Check(argc == 2, "用法 stage_pages <结果根目录>");
  Audit(argv[1]);
} catch (const std::exception& e) {
  std::cerr << e.what() << '\n';
  return 1;
}
