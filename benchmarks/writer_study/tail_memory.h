#pragma once

// 仅供 tail_memory.py 生成的 ServiceTrial 副本使用，无生产配置入口。
// 五个 Parquet 文件沿用相同的 Arrow FileOutputStream、编码、交接、正常关闭。
// memfd 的保留描述符只在 RunServiceImpl 正常返回、测量完成后才读。
#include "Trial.h"
#include "detail/OutputStreams.h"
#include <arrow/io/file.h>
#include <array>
#include <cerrno>
#include <cstdlib>
#include <fcntl.h>
#include <memory>
#include <string>
#include <sys/mman.h>
#include <sys/stat.h>
#include <system_error>
#include <unistd.h>
#include <vector>

namespace qbook::e2e::tail_memory {
inline void CheckSystem(bool ok, const char *what) {
  if (!ok) throw std::system_error(errno, std::generic_category(), what);
}

struct Descriptor {
  int value = -1;
  Descriptor() = default;
  Descriptor(const Descriptor &) = delete;
  Descriptor &operator=(const Descriptor &) = delete;
  ~Descriptor() {
    if (value >= 0) ::close(value);
  }
  void Close() {
    int fd = value;
    value = -1;
    CheckSystem(::close(fd) == 0, "close memfd");
  }
};
class Storage {
  struct File {
    fs::path path;
    Descriptor keep;
  };
  std::array<File, 5> files_;
  size_t next_ = 0;
  bool ram_ = false;

public:
  Storage() {
    const auto *mode = std::getenv("QN_STORAGE");
    Require(mode && (std::string_view(mode) == "ram" || std::string_view(mode) == "disk"),
            "指定 QN_STORAGE=disk 或 ram");
    ram_ = std::string_view(mode) == "ram";
  }

  // 两组都走同一条试验 hook。盘组直接调用原来的独占创建函数。
  std::shared_ptr<arrow::io::OutputStream> Open(const fs::path& path) {
    Require(next_ < files_.size(), "重复打开文件");
    auto& file = files_[next_++];
    file.path = path;
    if (!ram_) return detail::OpenExclusiveOutput(path);
    file.keep.value = ::memfd_create(path.filename().c_str(), MFD_CLOEXEC);
    CheckSystem(file.keep.value >= 0, "memfd_create");
    Descriptor fd;
    fd.value = ::fcntl(file.keep.value, F_DUPFD_CLOEXEC, 0);
    CheckSystem(fd.value >= 0, "dup memfd");
    auto opened = arrow::io::FileOutputStream::Open(fd.value);
    if (!opened.ok()) throw std::runtime_error(opened.status().ToString());
    fd.value = -1; // Arrow 成功取得所有权，Close 仍按原始路径执行。
    return std::move(opened).ValueOrDie();
  }

  void Export(Ns returned) {
    Require(next_ == files_.size(), "没有打开五个文件");
    auto log = Output("storage.csv");
    log << "mode,file,source_bytes,output_bytes,returned_ns,copy_begin_ns,copy_end_ns\n";
    std::vector<char> buffer(ram_ ? 1024*1024 : 0);
    for (auto& file : files_) {
      Ns begin = 0, end = 0;
      uintmax_t bytes;
      if (ram_) {
        struct stat info{};
        CheckSystem(::fstat(file.keep.value, &info) == 0, "fstat memfd");
        Require(info.st_size > 0, "空的 memfd 文件");
        bytes = info.st_size;
        begin = Now();
        auto out = detail::OpenExclusiveOutput(file.path);
        off_t offset = 0;
        while (offset < info.st_size) {
          auto n = ::pread(file.keep.value, buffer.data(), buffer.size(), offset);
          if (n < 0 && errno == EINTR) continue;
          CheckSystem(n >= 0, "pread memfd");
          Require(n > 0 && n <= info.st_size-offset, "复制时出现意外 EOF 或长度变化");
          auto status = out->Write(buffer.data(), n);
          if (!status.ok()) throw std::runtime_error(status.ToString());
          offset += n;
        }
        auto status = out->Close();
        if (!status.ok()) throw std::runtime_error(status.ToString());
        file.keep.Close();
        end = Now();
      } else {
        bytes = fs::file_size(file.path);
      }
      const auto actual = fs::file_size(file.path);
      Require(bytes == actual && actual > 0, "复制前后 Parquet 字节数不符");
      log << (ram_ ? "ram" : "disk") << ',' << file.path.filename().string() << ','
          << bytes << ',' << actual << ',' << returned << ',' << begin << ',' << end << '\n';
    }
    log.close();
  }
};
} // namespace qbook::e2e::tail_memory
