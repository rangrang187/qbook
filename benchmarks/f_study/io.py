"""仅改写 F 实验目录的两个副本，不能改生产文件。"""

from pathlib import Path


def replace(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f"写入实验位置需要复核 {old!r}")
    return source.replace(old, new)


# 固定预留量，避免磁盘不足。只覆盖文件前缀，不改变可见长度。
PREALLOC = r"""
  const auto name = path.filename();
  const off_t mib = name == "orders.parquet" ? 256 :
                    name == "cancels.parquet" ? 128 :
                    name == "trades.parquet" ? 64 : 0;
  if (mib) {
    const auto begin = std::chrono::steady_clock::now();
    int rc;
    do {
      rc = ::fallocate(descriptor.value, FALLOC_FL_KEEP_SIZE, 0, mib << 20);
    } while (rc < 0 && errno == EINTR);
    if (rc < 0) throw std::system_error(errno, std::generic_category(), "fallocate");
    const auto ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::steady_clock::now() - begin).count();
    std::ofstream log;
    log.exceptions(std::ios::badbit | std::ios::failbit);
    log.open("prealloc.csv", std::ios::app);
    log << name.string() << ',' << mib << ',' << ns << '\n';
    log.close();
  }
"""

BUFFER = r"""auto buffered = arrow::io::BufferedOutputStream::Create(
      64 * 1024, arrow::default_memory_pool(), std::move(result).ValueOrDie());
  if (!buffered.ok()) throw std::runtime_error(buffered.status().ToString());
  return std::move(buffered).ValueOrDie();"""

# 每个实验进程只运行一次服务。保留 memfd 引用，直至正常关闭五个文件，
# 再导出到原有路径供独立 verify 进程读取，导出不计入任何一批的延迟。
MEMORY = r"""
namespace {
struct Kept {
  std::filesystem::path path;
  OwnedDescriptor fd{-1};
};
std::array<Kept, 5> kept;
std::size_t count = 0;
}

std::shared_ptr<arrow::io::OutputStream> OpenExclusiveOutput(const std::filesystem::path& path) {
  auto& entry = kept.at(count++);
  entry.path = path;
  entry.fd.value = ::memfd_create(path.filename().c_str(), MFD_CLOEXEC);
  if (entry.fd.value < 0)
    throw std::system_error(errno, std::generic_category(), "memfd_create");
  OwnedDescriptor fd{::fcntl(entry.fd.value, F_DUPFD_CLOEXEC, 0)};
  if (fd.value < 0) throw std::system_error(errno, std::generic_category(), "dup");
  auto result = arrow::io::FileOutputStream::Open(fd.value);
  if (!result.ok()) throw std::runtime_error(result.status().ToString());
  fd.value = -1;
  return std::move(result).ValueOrDie();
}

void ExportMemoryFiles() {
  if (count != kept.size()) throw std::runtime_error("缺少 memfd 文件");
  std::vector<char> buf(1024 * 1024);
  for (auto& entry : kept) {
    auto dest = OpenForExport(entry.path);
    struct stat info{};
    if (::fstat(entry.fd.value, &info) != 0)
      throw std::system_error(errno, std::generic_category(), "fstat");
    if (info.st_size <= 0) throw std::runtime_error("空的 memfd");
    off_t pos = 0;
    while (pos < info.st_size) {
      auto n = ::pread(entry.fd.value, buf.data(), buf.size(), pos);
      if (n < 0 && errno == EINTR) continue;
      if (n < 0) throw std::system_error(errno, std::generic_category(), "pread");
      if (!n || n > info.st_size - pos) throw std::runtime_error("memfd 长度异常");
      auto status = dest->Write(buf.data(), n);
      if (!status.ok()) throw std::runtime_error(status.ToString());
      pos += n;
    }
    auto status = dest->Close();
    if (!status.ok()) throw std::runtime_error(status.ToString());
    if (std::filesystem::file_size(entry.path) != static_cast<std::uintmax_t>(pos))
      throw std::runtime_error("导出文件长度不一致");
    const auto fd = std::exchange(entry.fd.value, -1);
    if (::close(fd) < 0) throw std::system_error(errno, std::generic_category(), "memfd close");
  }
}
"""


def apply(out: Path, mode: str):
    if mode not in {"prealloc", "combine", "both", "memfd"}:
        raise ValueError(mode)
    streams = out / "OutputStreams.cpp"
    writer = out / "ParquetWriter.cpp"
    root = Path(__file__).resolve().parents[2]
    for path in (streams, writer):
        if path.resolve().is_relative_to(root / "src") or path.is_symlink():
            raise ValueError("需在独立实验目录内生成")
    s = streams.read_text()
    w = writer.read_text()
    s = s.replace('#include "OutputStreams.h"', '#include "detail/OutputStreams.h"')
    if mode in ("prealloc", "both"):
        s = "#include <chrono>\n#include <fstream>\n" + s
        marker = "  auto result = arrow::io::FileOutputStream::Open(descriptor.value);"
        s = replace(s, marker, PREALLOC + marker)
    if mode in ("combine", "both"):
        s = "#include <arrow/io/buffered.h>\n#include <arrow/memory_pool.h>\n" + s
        s = replace(s, "return std::move(result).ValueOrDie();", BUFFER)
        line = (
            '  Check(sink.writer->WriteTable(*table, rows), sink.file, "WriteTable");'
        )
        w = replace(
            w, line, line + '\n  Check(sink.output->Flush(), sink.file, "Flush");'
        )
    if mode == "memfd":
        s = (
            "#include <sys/mman.h>\n#include <sys/stat.h>\n#include <array>\n#include <utility>\n#include <vector>\n"
            + s
        )
        s = replace(s, " OpenExclusiveOutput(", " OpenForExport(")
        s = replace(
            s, "}  // namespace qbook::detail", MEMORY + "}  // namespace qbook::detail"
        )
        w = "namespace qbook::detail { void ExportMemoryFiles(); }\n" + w
        w = replace(
            w,
            "    state_ = State::Closed;",
            "    detail::ExportMemoryFiles();\n    state_ = State::Closed;",
        )
    streams.write_text(s)
    writer.write_text(w)


def probe_uring():
    """在 Linux x86-64 用最小空队列探测权限，无提交、无配置修改。"""
    import ctypes
    import os
    import platform
    import re

    header = Path("/usr/include/x86_64-linux-gnu/asm/unistd_64.h")
    if platform.machine() != "x86_64" or not header.exists():
        return "N/A: no matching syscall header"
    match = re.search(r"#define __NR_io_uring_setup\s+(\d+)", header.read_text())
    if not match:
        return "N/A: no syscall number"
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    fd = libc.syscall(int(match[1]), 8, ctypes.create_string_buffer(4096))
    if fd < 0:
        err = ctypes.get_errno()
        return f"N/A: io_uring_setup(8) errno={err} {os.strerror(err)}"
    os.close(fd)
    return "io_uring_setup(8) succeeded"


if __name__ == "__main__":
    print(probe_uring())
