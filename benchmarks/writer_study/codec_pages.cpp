// 只供组合实验与独立回放的写后核验使用。独立查询运行时实际压缩能力。
#include "codec_pages.h"
#include <arrow/io/file.h>
#include <parquet/encoding.h>
#include <iostream>

namespace {
void Capabilities() {
  using Codec = arrow::util::Codec;
  using namespace qwcodec;
  auto encodings=parquet::SupportedEncodings(parquet::Type::INT64);
  for (const auto enc : {parquet::Encoding::PLAIN, parquet::Encoding::DELTA_BINARY_PACKED,
                        parquet::Encoding::BYTE_STREAM_SPLIT})
    Require(std::find(encodings.begin(),encodings.end(),enc)!=encodings.end(),
            parquet::EncodingToString(enc)+" 不支持");
  std::cout<<"codec,algorithm,level,min,max,roundtrip\n";
  for (const std::string tag : {"default","fast","snappy"}) {
    auto algo=Compression(tag);
    Require(Codec::IsAvailable(algo),"压缩器不可用 "+tag);
    auto c = tag=="fast"?Unwrap(Codec::Create(algo,FastLevel())):Unwrap(Codec::Create(algo));
    std::array<uint8_t,8192> raw{},decoded{};
    for(size_t i=0;i<raw.size();++i) raw[i]=static_cast<uint8_t>((i*7)^(i>>5));
    std::vector<uint8_t> output(c->MaxCompressedLen(raw.size(),raw.data()));
    auto n=Unwrap(c->Compress(raw.size(),raw.data(),output.size(),output.data()));
    Require(Unwrap(c->Decompress(n,output.data(),decoded.size(),decoded.data()))==int64_t(raw.size())
            && raw==decoded,"压缩往返失败 "+tag);
    std::cout<<tag<<','<<(tag=="snappy"?"SNAPPY":"ZSTD")<<',';
    if(tag=="snappy") std::cout<<"N/A,N/A,N/A";
    else {
      const int level=tag=="fast"?FastLevel():DefaultLevel();
      auto min=Unwrap(Codec::MinimumCompressionLevel(algo));
      auto max=Unwrap(Codec::MaximumCompressionLevel(algo));
      Require(level>=min && level<=max && c->compression_level()==level,"压缩等级未生效");
      std::cout<<level<<','<<min<<','<<max;
    }
    std::cout<<",PASS\n";
  }
}
}
int main(int argc,char** argv) try {
  if (argc==2 && std::string_view(argv[1])=="--capabilities") {
    Capabilities();
    return 0;
  }
  qwcodec::Require(argc==4 || argc==5,"pagecheck FILE VARIANT CODEC [RECV]");
  auto file=qwcodec::Unwrap(arrow::io::MemoryMappedFile::Open(argv[1],arrow::io::FileMode::READ));
  std::ifstream recv;
  if(argc==5) {
    recv.open(argv[4],std::ios::binary);
    qwcodec::Require(bool(recv),"缺少 recv_ns 序列");
  }
  qwcodec::CheckPages(file,argv[2],argv[3],std::cout,argc==5?&recv:nullptr);
} catch(const std::exception& error) {
  std::cerr<<error.what()<<'\n';
  return 1;
}
