#include "Native.h"

#include "Protocol.h"
#include "e2e/MarketGenerator.h"
#include "support/FeedEncoder.h"

#include <array>
#include <atomic>
#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <immintrin.h>
#include <memory>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <system_error>
#include <thread>
#include <unistd.h>

namespace qbook::transport {
namespace {
using namespace e2e;
using namespace std::chrono_literals;
using Frame = testing::EncodedFrame;

int Check(int rc, const char *op) {
  if (rc < 0)
    throw std::system_error(errno, std::generic_category(), op);
  return rc;
}

struct Fd {
  int fd;
  explicit Fd(int value) : fd(value) {}
  Fd(const Fd &) = delete;
  ~Fd() {
    if (fd >= 0)
      close(fd);
  }
};

std::string Endpoint() {
  std::string value;
  Require(bool(std::ifstream("endpoint") >> value), "缺少发布端地址");
  return value;
}

void Wait(const char *name) {
  const auto deadline = Now() + 20'000'000'000LL;
  while (!fs::exists(name)) {
    if (Now() > deadline)
      throw std::runtime_error(std::string("等待超时 ") + name);
    std::this_thread::sleep_for(1ms);
  }
}

class Tcp {
public:
  explicit Tcp(bool publisher)
      : socket_(Check(socket(AF_INET, SOCK_STREAM, 0), "socket")) {
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    auto *raw = reinterpret_cast<sockaddr *>(&addr);
    socklen_t size = sizeof(addr);
    const timeval timeout{10, 0};
    Check(setsockopt(socket_.fd, SOL_SOCKET, SO_RCVTIMEO, &timeout,
                     sizeof timeout),
          "rcvtimeo");
    if (publisher) {
      Check(bind(socket_.fd, raw, size), "bind");
      Check(listen(socket_.fd, 1), "listen");
      Check(getsockname(socket_.fd, raw, &size), "getsockname");
      Signal("endpoint", std::to_string(ntohs(addr.sin_port)));
      const int peer = Check(accept(socket_.fd, nullptr, nullptr), "accept");
      close(socket_.fd);
      socket_.fd = peer;
      const int on = 1;
      Check(setsockopt(peer, IPPROTO_TCP, TCP_NODELAY, &on, sizeof on),
            "TCP_NODELAY");
      Check(setsockopt(peer, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof timeout),
            "sndtimeo");
    } else {
      addr.sin_port = htons(std::stoi(Endpoint()));
      Check(connect(socket_.fd, raw, size), "connect");
    }
  }
  void Send(const Frame &f) {
    for (std::size_t n = 0; n < f.size;) {
      const auto written =
          send(socket_.fd, f.storage.data() + n, f.size - n, MSG_NOSIGNAL);
      if (written < 0 && errno == EINTR)
        continue;
      if (written <= 0)
        throw std::runtime_error("TCP 发送失败或超时");
      n += written;
    }
  }

  // TCP 无消息边界，缓冲跨 recv 的半帧并保留一次读出的后续帧。
  void Read(Frame &f) {
    if (start_ == end_)
      Fill();
    switch (std::to_integer<unsigned char>(buf_[start_])) {
    case qlib::order_tag:
      f.size = 1 + sizeof(qlib::order);
      break;
    case qlib::trade_tag:
      f.size = 1 + sizeof(qlib::trade);
      break;
    case qlib::cancel_tag:
      f.size = 1 + sizeof(qlib::cancel);
      break;
    default:
      throw std::runtime_error("TCP MBO 标签错误");
    }
    while (end_ - start_ < f.size)
      Fill();
    std::memcpy(f.storage.data(), buf_.data() + start_, f.size);
    start_ += f.size;
  }

private:
  void Fill() {
    if (start_ && end_ > start_)
      std::memmove(buf_.data(), buf_.data() + start_, end_ - start_);
    end_ -= start_;
    start_ = 0;
    ssize_t n;
    do {
      n = recv(socket_.fd, buf_.data() + end_, buf_.size() - end_, 0);
    } while (n < 0 && errno == EINTR);
    if (n <= 0)
      throw std::runtime_error("TCP 断开或接收超时");
    end_ += n;
  }
  Fd socket_;
  std::array<std::byte, 8192> buf_{};
  std::size_t start_ = 0, end_ = 0;
};

// 仅限同机 Linux x86-64 的无锁原子。共享区域使用下标，不能存私有虚拟地址。
constexpr std::uint64_t capacity = 65536;
struct Ring {
  alignas(64) std::atomic<std::uint64_t> head{0};
  alignas(64) std::atomic<std::uint64_t> tail{0};
  alignas(64) Frame slots[capacity];
};
static_assert(std::atomic<std::uint64_t>::is_always_lock_free);

struct Unmap {
  void operator()(Ring *p) const { munmap(p, sizeof(Ring)); }
};

class Shared {
public:
  explicit Shared(bool publisher) {
    // memfd 在最后一个映射和文件描述符释放后自动回收，不留下共享对象名。
    Fd file(publisher ? Check(memfd_create("qbook-ring", MFD_CLOEXEC), "memfd")
                      : Check(open(Endpoint().c_str(), O_RDWR | O_CLOEXEC),
                              "open memfd"));
    if (publisher)
      Check(ftruncate(file.fd, sizeof(Ring)), "ftruncate");
    auto *data = mmap(nullptr, sizeof(Ring), PROT_READ | PROT_WRITE, MAP_SHARED,
                      file.fd, 0);
    if (data == MAP_FAILED)
      throw std::system_error(errno, std::generic_category(), "mmap");
    ring_.reset(static_cast<Ring *>(data));
    if (publisher) {
      std::construct_at(ring_.get());
      Signal("endpoint", "/proc/" + std::to_string(getpid()) + "/fd/" +
                             std::to_string(file.fd));
      Wait("mapped");
    } else
      Signal("mapped");
  }

  void Send(const Frame &f) {
    if (next_ - ring_->head.load(std::memory_order_acquire) == capacity)
      Spin([&] {
        return next_ - ring_->head.load(std::memory_order_acquire) == capacity;
      });
    ring_->slots[next_ % capacity] = f;
    ring_->tail.store(++next_, std::memory_order_release);
  }

  void Read(Frame &f) {
    if (ring_->tail.load(std::memory_order_acquire) == next_)
      Spin(
          [&] { return ring_->tail.load(std::memory_order_acquire) == next_; });
    f = ring_->slots[next_ % capacity];
    ring_->head.store(++next_, std::memory_order_release);
  }

private:
  static void Spin(auto waiting) {
    unsigned spins = 0;
    Ns deadline = 0;
    while (waiting()) {
      _mm_pause();
      if (++spins % 65536 == 0) {
        if (!deadline)
          deadline = Now() + 10'000'000'000LL;
        else if (Now() > deadline)
          throw std::runtime_error("共享环等待超时");
      }
    }
  }
  std::unique_ptr<Ring, Unmap> ring_;
  std::uint64_t next_ = 0;
};

struct Stamp {
  Ns begin, end;
};
static_assert(sizeof(Stamp) == 2 * sizeof(Ns));

void SendTrial(const Trial &t, auto &channel) {
  std::vector<Stamp> stamps(t.Count());
  qlib::single_queue<Frame> frames(65536);
  std::atomic<bool> failed{};
  std::jthread producer([&](std::stop_token stop) {
    try {
      MarketGenerator generator;
      for (Ns i = 0; i < kInitial + t.Count(); ++i) {
        auto frame = testing::EncodeFeedEvent(generator.Next());
        while (!frames.try_push(std::move(frame))) {
          if (stop.stop_requested())
            return;
          std::this_thread::sleep_for(50us);
        }
      }
    } catch (...) {
      failed = true;
    }
  });
  Ns empty = 0;
  auto next = [&] {
    for (;;) {
      if (auto f = frames.try_pop())
        return *f;
      if (failed)
        throw std::runtime_error("生成器异常");
      ++empty;
      std::this_thread::yield();
    }
  };
  for (int i = 0; i < kInitial; ++i)
    channel.Send(next());
  Wait("initialized");
  empty = 0;
  const Ns start = Now() + 100'000'000;
  Signal("origin", std::to_string(start));
  for (Ns i = 0; i < t.Count(); ++i) {
    auto f = next();
    const Ns due = start + t.Due(i);
    while (Now() < due)
      _mm_pause();
    stamps[i].begin = Now();
    channel.Send(f);
    stamps[i].end = Now();
  }
  const Ns last = Now();
  Wait("received");
  auto out = Output("publisher.csv");
  out << "origin,sent,last,empty_polls\n"
      << start << ',' << t.Count() << ',' << last << ',' << empty << '\n';
  out.close();
  Save("send.bin", stamps);
}

void ReceiveTrial(const Trial &t, auto &channel) {
  const Ns count = kInitial + t.Count();
  std::vector<decltype(Frame::storage)> payloads(count);
  const bool entry = std::getenv("QL_RECV_ENTRY") != nullptr;
  std::vector<Ns> entered(entry ? t.Count() : 0), received(t.Count());
  Signal("tid-feed", std::to_string(gettid()));
  Frame f;
  for (Ns i = 0; i < count; ++i) {
    const Ns begin = entry ? Now() : 0;
    channel.Read(f);
    const Ns end = Now();
    auto event = DecodeFrame(f.bytes(), 0, BookMode::Mbo);
    if (!event.event ||
        std::visit([](const auto &e) { return e.seq; }, *event.event) != i + 1)
      throw std::runtime_error("DATA_LOSS: MBO 解码失败或序号错误");
    std::memcpy(payloads[i].data(), f.storage.data(), f.size);
    if (i >= kInitial) {
      if (entry)
        entered[i - kInitial] = begin;
      received[i - kInitial] = end;
    }
    if (i + 1 == kInitial)
      Signal("initialized");
  }
  Signal("received", std::to_string(received.back()));
  MarketGenerator generator;
  for (const auto &bytes : payloads) {
    auto expected = testing::EncodeFeedEvent(generator.Next());
    if (std::memcmp(bytes.data(), expected.storage.data(), expected.size))
      throw std::runtime_error("DATA_LOSS: MBO 字节校验错误");
  }
  if (entry)
    Save("enter.bin", entered);
  Save("t2.bin", received);
  Signal("verified", std::to_string(count));
}
} // namespace

void Native(const e2e::Trial &t, bool publisher, bool shared) {
  e2e::Require(t.mode == "cal", "原生传输仅用于独立通信");
  auto run = [&](auto &channel) {
    if (publisher)
      SendTrial(t, channel);
    else
      ReceiveTrial(t, channel);
  };
  if (shared) {
    Shared channel(publisher);
    run(channel);
  } else {
    Tcp channel(publisher);
    run(channel);
  }
}
} // namespace qbook::transport
