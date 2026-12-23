#pragma once

#include "e2e/Trial.h"
#include "support/FeedEncoder.h"
#include <atomic>
#include <cstdlib>
#include <memory>
#include <stop_token>
#include <thread>
#include <zmq.hpp>

namespace qbook::transport {

// 只用于发布端实验。唯一生成线程按票号编码，发布线程收到票号后才读。
// callback 可能来自不同线程，且归还次序不保证与票号一致。
class PathPool {
  struct alignas(128) Slot {
    testing::EncodedFrame frame;
    std::atomic<std::uint64_t> returned{0};
  };
  std::size_t capacity_;
  std::unique_ptr<Slot[]> slots_;
  std::uint64_t acquired_ = 0, stalls_ = 0;
  e2e::Ns wait_ns_ = 0;

  static void Release(void *, void *hint) noexcept {
    auto &slot = *static_cast<Slot *>(hint);
    // 此后不可再读写槽。回收回调是最后的持有者，下一代 acquire 后才覆盖。
    slot.returned.fetch_add(1, std::memory_order_release);
  }

public:
  explicit PathPool(std::size_t capacity)
      : capacity_(capacity),
        slots_(capacity ? std::make_unique<Slot[]>(capacity) : nullptr) {}

  static e2e::Ns CpuTime() {
    timespec t{};
    if (::clock_gettime(CLOCK_THREAD_CPUTIME_ID, &t))
      throw std::runtime_error("生成线程 CPU 计时失败");
    return t.tv_sec * 1'000'000'000LL + t.tv_nsec;
  }

  bool Prepare(std::uint64_t ticket, const testing::EncodedFrame &frame,
               std::stop_token stop) {
    using namespace std::chrono_literals;
    if (!capacity_ || ticket != acquired_)
      throw std::logic_error("发布票号不连续");
    auto &slot = slots_[ticket % capacity_];
    const auto expected = ticket / capacity_;
    auto n = slot.returned.load(std::memory_order_acquire);
    if (n < expected) {
      ++stalls_;
      const auto begin = e2e::Now();
      do {
        if (stop.stop_requested())
          return false;
        if (e2e::Now() - begin > 20'000'000'000LL)
          throw std::runtime_error("消息槽长时间未归还");
        std::this_thread::sleep_for(50us);
        n = slot.returned.load(std::memory_order_acquire);
      } while (n < expected);
      wait_ns_ += e2e::Now() - begin;
    }
    if (n != expected)
      throw std::logic_error("消息槽重复归还");
    slot.frame = frame;
    ++acquired_;
    return true;
  }

  // B 复制后立即归还。C 由 ZeroMQ 最后一份引用的释放回调归还。
  // 必须在计时起点之后构造消息，且 send 开始后不能再依赖 frame 的内容。
  template <bool Borrow>
  void Send(zmq::socket_t &socket, std::uint64_t ticket) {
    auto &slot = slots_[ticket % capacity_];
    auto *data = slot.frame.storage.data();
    const auto size = slot.frame.size;
    struct Guard {
      Slot *p;
      ~Guard() {
        if (p)
          Release(nullptr, p);
      }
    } guard{&slot};
    zmq::send_result_t sent;
    if constexpr (Borrow) {
      zmq::message_t message(data, size, &Release, &slot);
      guard.p = nullptr;
      sent = socket.send(message, zmq::send_flags::none);
    } else {
      sent = socket.send(zmq::buffer(data, size), zmq::send_flags::none);
    }
    if (!sent || *sent != size)
      throw std::runtime_error("XPUB send 超时或失败");
  }

  // 只在生成线程、所有 socket 和 Context 都退出后核查。
  void Finish(char mode, std::uint64_t total, e2e::Ns generator_cpu) const {
    std::uint64_t returned = 0;
    if (capacity_) {
      e2e::Require(total == acquired_, "消息生成数错误");
      for (std::size_t i = 0; i < capacity_; ++i) {
        auto n = slots_[i].returned.load(std::memory_order_acquire);
        e2e::Require(n == total / capacity_ + (i < total % capacity_),
                     "槽归还代次不符");
        returned += n;
      }
    }
    if (const char *dir = std::getenv("QP_DIR"); dir && *dir) {
      auto out = e2e::Output(e2e::fs::path(dir) / "v10.csv");
      out << "mode,capacity,total,acquired,returned,slot_stalls,slot_wait_ns,"
             "generator_cpu_ns\n"
          << mode << ',' << capacity_ << ',' << total << ',' << acquired_ << ','
          << returned << ',' << stalls_ << ',' << wait_ns_ << ','
          << generator_cpu << '\n';
      out.close();
    }
  }
};

} // namespace qbook::transport
