#pragma once

#include "codec_policy.h"

#include <arrow/io/memory.h>
#include <parquet/column_page.h>
#include <parquet/column_reader.h>
#include <parquet/file_reader.h>

#include <fstream>
#include <ostream>

namespace qwcodec {
template<typename T>
T Unwrap(arrow::Result<T> result) {
  if (!result.ok()) throw std::runtime_error(result.status().ToString());
  return std::move(result).ValueOrDie();
}
inline void Require(bool valid, const std::string& message) {
  if (!valid) throw std::runtime_error(message);
}

// 与业务的字段逐值读回互补。逐页解码，不能把 PLAIN 字典页当成 PLAIN 数据页。
// 这里的 1024 行固定整型列都应只生成一张数据页，尾批也要逐列核验。
inline void CheckPages(const std::shared_ptr<arrow::io::RandomAccessFile>& input,
                       const std::string& variant, const std::string& codec,
                       std::ostream& out, std::istream* recv = nullptr) {
  auto reader = parquet::ParquetFileReader::Open(input);
  auto meta = reader->metadata();
  Require(meta->num_columns() == int(Fields.size()) && meta->num_row_groups() > 0,
          "orders schema 或行组错误");
  struct Counts {
    int64_t dictionaries{}, entries{}, dict_bytes{}, data_bytes{}, bytes{};
  };
  std::array<Counts, Fields.size()> counts{};
  int64_t total_rows = 0;
  for (int i=0; i<meta->num_row_groups(); ++i) {
    auto group=meta->RowGroup(i);
    const int64_t rows=group->num_rows();
    Require(rows>0 && rows<=1024 && (i+1==meta->num_row_groups() || rows==1024), "行组长度错误");
    total_rows += rows;
    for (int j=0; j<int(Fields.size()); ++j) {
      const std::string field = Fields[j];
      auto& result=counts[j];
      auto col=group->ColumnChunk(j);
      const auto enc=Encoding(variant,field);
      const bool dict=enc==parquet::Encoding::RLE_DICTIONARY;
      Require(col->path_in_schema()->ToDotString()==field && col->num_values()==rows &&
              col->compression()==Compression(codec) && col->has_dictionary_page()==dict,
              "压缩、列名或字典策略未生效 "+field);
      const auto begin=dict?col->dictionary_page_offset():col->data_page_offset();
      const auto bytes=col->total_compressed_size();
      Require(bytes>0 && begin>=4, "列块偏移错误 "+field);
      auto stream=std::make_shared<arrow::io::BufferReader>(Unwrap(input->ReadAt(begin,bytes)));
      auto pages=parquet::PageReader::Open(stream,rows,col->compression(),
                           parquet::default_reader_properties(),*meta->schema()->Column(j));
      if (dict) {
        auto page=std::dynamic_pointer_cast<parquet::DictionaryPage>(pages->NextPage());
        Require(page && page->encoding()==parquet::Encoding::PLAIN && page->num_values()>0 &&
                page->num_values()<=rows && Unwrap(stream->Tell())==col->data_page_offset()-begin,
                "字典页结构异常 "+field);
        ++result.dictionaries;
        result.entries+=page->num_values();
        result.dict_bytes+=page->size();
      }
      auto page=std::dynamic_pointer_cast<parquet::DataPageV1>(pages->NextPage());
      Require(page && page->encoding()==enc && page->num_values()==rows &&
              Unwrap(stream->Tell())==bytes && !pages->NextPage(),"数据页编码或长度错误 "+field);
      result.data_bytes+=page->size();
      result.bytes+=bytes;
      if (recv && field=="recv_ns") {
        std::array<int64_t,1024> recorded{}, decoded{};
        recv->read(reinterpret_cast<char*>(recorded.data()),rows*sizeof(int64_t));
        auto base=reader->RowGroup(i)->Column(j);
        auto column=std::dynamic_pointer_cast<parquet::Int64Reader>(base);
        int64_t read=0;
        Require(bool(*recv) && column && column->ReadBatch(rows,nullptr,nullptr,decoded.data(),&read)==rows &&
                read==rows && recorded==decoded,"recv_ns 逐行不一致");
      }
    }
  }
  Require(total_rows==meta->num_rows() && (!recv || (recv->peek()==EOF && recv->eof())),
          "行数或 recv_ns 长度错误");
  out<<"column,rows,chunks,dictionary_pages,data_pages,dictionary_values,dictionary_bytes,"
        "data_bytes,chunk_bytes,codec,dictionary_encoding,data_encoding,recv_verified\n";
  for (size_t j=0;j<Fields.size();++j) {
    const auto& t=counts[j];
    out<<Fields[j]<<','<<total_rows<<','<<meta->num_row_groups()<<','<<t.dictionaries<<','
       <<meta->num_row_groups()<<','<<t.entries<<','<<t.dict_bytes<<','<<t.data_bytes<<','
       <<t.bytes<<','<<(codec=="none"?"UNCOMPRESSED":codec=="snappy"?"SNAPPY":"ZSTD")
       <<','<<(t.dictionaries?"PLAIN":"NONE")<<','<<parquet::EncodingToString(Encoding(variant,Fields[j]))
       <<','<<(recv && j==6?total_rows:0)<<'\n';
  }
  Require(bool(out),"写页校验结果失败");
}
} // namespace qwcodec
