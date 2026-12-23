#pragma once

#include "e2e/Trial.h"

#include <cerrno>
#include <cstdlib>
#include <immintrin.h>
#include <string_view>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
#include <zmq.hpp>

namespace qbook::transport {

// 独立 SUB 与完整服务使用同一个接收循环。每次调用最多等待约一个
// RCVTIMEO 周期，返回外层检查服务停止标志或实验期限。
class ReceivePolicy {
 public:
  explicit ReceivePolicy(bool trace_entry) : trace_entry_(trace_entry) {
    const auto* env = std::getenv("QV_WAIT");
    const std::string_view wait = env ? env : "block";
    if (wait == "spin") mode_ = Mode::Spin;
    else if (wait == "hybrid" || wait == "hybrid12") {
      mode_ = Mode::Hybrid;
      if (wait == "hybrid12") budget_ = 12'000;
    }
    else if (wait != "block") throw std::invalid_argument("QV_WAIT 必须为 block、spin、hybrid 或 hybrid12");
  }

  // entry 只保留成功的那一次 recv 的入口。DONTWAIT 空轮询不算超时。
  bool Next(zmq::socket_t& sub, zmq::message_t& message, e2e::Ns& entry) const {
    try {
      if (mode_ == Mode::Block) {
        if (trace_entry_) entry = e2e::Now();
        return sub.recv(message, zmq::recv_flags::none).has_value();
      }
      const bool hybrid = mode_ == Mode::Hybrid;
      auto start = (hybrid || trace_entry_) ? e2e::Now() : 0;
      auto now = start;
      unsigned polls = 0;
      for (;;) {
        const bool block = hybrid && now - start >= budget_;
        const auto flags = block ? zmq::recv_flags::none : zmq::recv_flags::dontwait;
        if (trace_entry_) entry = now;
        if (sub.recv(message, flags)) return true;
        if (block) return false;
        _mm_pause();
        // hybrid 的截止检查与入口探针复用一次读钟。关闭入口探针的纯
        // 自旋对照仅每 256 次空轮询检查超时，避免每次额外读钟。
        if (trace_entry_ || hybrid || (++polls & 255u) == 0) {
          now = e2e::Now();
          if (!start) start = now;
          if (now - start >= 100'000'000) return false;
        }
      }
    } catch (const zmq::error_t& error) {
      if (error.num() == EINTR) return false;
      throw;
    }
  }

 private:
  enum class Mode { Block, Spin, Hybrid };
  Mode mode_ = Mode::Block;
  e2e::Ns budget_ = 5'000;
  bool trace_entry_;
};

// 在 XPUB 的 context 之前创建，确保 socket 关闭后才清理临时路径。
class PublisherEndpoint {
 public:
  PublisherEndpoint() = default;
  PublisherEndpoint(const PublisherEndpoint&) = delete;
  PublisherEndpoint& operator=(const PublisherEndpoint&) = delete;

  void Bind(zmq::socket_t& socket) {
    const auto* env = std::getenv("QV_PATH");
    const std::string_view path = env ? env : "tcp";
    if (path == "tcp") return socket.bind("tcp://127.0.0.1:*");
    if (path != "ipc") throw std::invalid_argument("QV_PATH 必须为 tcp 或 ipc");
    if (const auto* name = std::getenv("QV_IPC")) {
      file_ = name;
    } else {
      if (!::mkdtemp(dir_)) throw std::runtime_error("无法创建临时 IPC 目录");
      own_dir_ = true;
      file_ = std::string(dir_) + "/feed";
    }
    // libzmq bind 会尝试 unlink 同名文件。禁止覆盖已有文件或符号链接。
    struct stat info{};
    if (!file_.starts_with('/') || file_.size() >= sizeof(sockaddr_un::sun_path) ||
        file_.find_first_of(" \t\r\n\f\v") != std::string::npos ||
        ::lstat(file_.c_str(), &info) == 0 || errno != ENOENT)
      throw std::invalid_argument("QV_IPC 需要未占用的短绝对路径且不能含空白");
    socket.bind("ipc://" + file_);
    if (::lstat(file_.c_str(), &bound_) != 0 || !S_ISSOCK(bound_.st_mode))
      throw std::runtime_error("无法确认 IPC socket 路径");
  }

  ~PublisherEndpoint() {
    struct stat info{};
    if (S_ISSOCK(bound_.st_mode) && ::lstat(file_.c_str(), &info) == 0 &&
        info.st_dev == bound_.st_dev && info.st_ino == bound_.st_ino)
      ::unlink(file_.c_str());
    if (own_dir_) ::rmdir(dir_);
  }

 private:
  char dir_[32] = "/tmp/qbook-zmq-XXXXXX";
  bool own_dir_ = false;
  std::string file_;
  struct stat bound_{};
};
}  // namespace qbook::transport
