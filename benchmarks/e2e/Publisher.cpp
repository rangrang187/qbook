#include "MarketGenerator.h"
#include "Protocol.h"
#include "Trial.h"
#include "support/FeedEncoder.h"
#include <atomic>
#include <thread>
#include <zmq.hpp>

namespace qbook::e2e {
using namespace std::chrono_literals;
namespace {
void Wait(const char *flag) {
  const auto until = Now() + 20000000000LL;
  while (!fs::exists(flag)) {
    Require(Now() < until, std::string("等待超时 ") + flag);
    std::this_thread::sleep_for(1ms);
  }
}
struct Sent {
  Ns begin, end;
};
static_assert(sizeof(Sent) == 16);
} // namespace
void Publish(const Trial &t) {
  zmq::context_t ctx(1);
  zmq::socket_t socket(ctx, zmq::socket_type::xpub);
  socket.set(zmq::sockopt::xpub_nodrop, 1);
  socket.set(zmq::sockopt::sndhwm, 65536);
  socket.set(zmq::sockopt::sndtimeo, 2000);
  socket.set(zmq::sockopt::rcvtimeo, 15000);
  socket.set(zmq::sockopt::linger, 0);
  socket.bind("tcp://127.0.0.1:*");
  Signal("endpoint", socket.get(zmq::sockopt::last_endpoint));
  zmq::message_t subscription;
  Require(socket.recv(subscription).has_value() && subscription.size() == 1 &&
              *static_cast<unsigned char *>(subscription.data()) == 1,
          "订阅未就绪");
  std::vector<Sent> stamps(t.Timed() ? t.Count() : 0);
  // 预编码有界块。发送进程内单独生成，等待空位时不占用业务线程。
  qlib::single_queue<testing::EncodedFrame> frames(65536);
  std::atomic<bool> failed{};
  std::jthread producer([&](std::stop_token stop) {
    try {
      MarketGenerator g;
      for (Ns i = 0; i < kInitial + t.Count(); ++i) {
        auto frame = testing::EncodeFeedEvent(g.Next());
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
      if (auto frame = frames.try_pop())
        return *frame;
      if (failed)
        throw std::runtime_error("生成器异常");
      ++empty;
      std::this_thread::yield();
    }
  };
  auto send = [&](const testing::EncodedFrame &frame) {
    auto sent = socket.send(zmq::buffer(frame.storage.data(), frame.size),
                            zmq::send_flags::none);
    if (!sent || *sent != frame.size)
      throw std::runtime_error("XPUB send 超时或失败");
  };
  for (int i = 0; i < kInitial; ++i)
    send(next());
  Wait("initialized");
  empty = 0;
  const Ns start = Now() + 100000000;
  Signal("origin", std::to_string(start));
  Ns sent = 0, last = 0;
  auto report = [&] {
    auto out = Output("publisher.csv");
    out << "origin,sent,last,empty_polls\n"
        << start << ',' << sent << ',' << last << ',' << empty << '\n';
    out.close();
    if (t.Timed()) {
      stamps.resize(sent);
      Save("send.bin", stamps);
    }
  };
  try {
    for (; sent < t.Count(); ++sent) {
      auto f = next();
      const Ns due = start + t.Due(sent);
      // 绝对期限随序号推进，发送迟到不会把后续计划整体平移。
      while (Now() < due)
        __builtin_ia32_pause();
      if (t.Timed())
        stamps[sent].begin = Now();
      send(f);
      if (t.Timed())
        stamps[sent].end = Now();
    }
    last = Now();
    Wait("received");
  } catch (...) {
    report();
    throw;
  }
  report();
}
// 校准使用同样的 TCP SUB 路径，核对所有帧的序号和解码结果。
void Receive(const Trial &t) {
  zmq::context_t ctx(1);
  zmq::socket_t sub(ctx, zmq::socket_type::sub);
  sub.set(zmq::sockopt::subscribe, "");
  sub.set(zmq::sockopt::rcvtimeo, 10000);
  std::string endpoint;
  std::ifstream("endpoint") >> endpoint;
  sub.connect(endpoint);
  zmq::message_t m;
  for (Ns i = 1; i <= kInitial + t.Count(); ++i) {
    if (!sub.recv(m) || m.more())
      throw std::runtime_error("接收超时或多帧");
    auto e = DecodeFrame({static_cast<const std::byte *>(m.data()), m.size()},
                         0, BookMode::Mbo);
    if (!e.event ||
        std::visit([](const auto &v) { return v.seq; }, *e.event) != i)
      throw std::runtime_error("校准序号或解码异常");
    if (i == kInitial)
      Signal("initialized");
  }
  Signal("received", std::to_string(Now()));
}
} // namespace qbook::e2e
