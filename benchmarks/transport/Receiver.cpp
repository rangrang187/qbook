#include "Receiver.h"
#include "Variant.h"

#include "Protocol.h"
#include "e2e/MarketGenerator.h"
#include "support/FeedEncoder.h"

#include <array>
#include <cstring>
#include <future>
#include <immintrin.h>
#include <thread>
#include <unistd.h>
#include <zmq.hpp>

namespace qbook::transport {
namespace {
using namespace e2e;

// 三种 MBO 帧的标签后都是 seq，已逐条校验。其余字节留到计时后复核，
// 连同两个时间戳每条仅需 89 字节，预分配避免在接收循环中扩容。
constexpr std::size_t prefix = 1 + sizeof(Ns);
using Payload = std::array<std::byte, 1 + sizeof(qlib::order) - sizeof(Ns)>;
static_assert(sizeof(Payload) + 2 * sizeof(Ns) <= 96);

void Verify(const std::vector<Payload>& payloads) {
  MarketGenerator generator;
  for (const auto& bytes : payloads) {
    const auto expected = testing::EncodeFeedEvent(generator.Next());
    if (bytes[0] != expected.storage[0] ||
        std::memcmp(bytes.data() + 1, expected.storage.data() + prefix,
                    expected.size - prefix) != 0)
      throw std::runtime_error("独立 SUB 收到的行情内容不符");
  }
}

}  // namespace

void Receive(const e2e::Trial& t, bool spin, bool entry) {
  const ReceivePolicy policy(entry);
  const Ns count = kInitial + t.Count();
  std::vector<Payload> payloads(count);
  std::vector<Ns> received(t.Count()), entered(entry ? t.Count() : 0);
  std::string endpoint;
  Require(bool(std::ifstream("endpoint") >> endpoint), "缺少发布端地址");
  Signal("tid-feed", std::to_string(gettid()));
  std::jthread load;
  if (spin) {
    std::promise<pid_t> tid;
    auto ready = tid.get_future();
    load = std::jthread([id = std::move(tid)](std::stop_token stop) mutable {
      id.set_value(gettid());
      while (!stop.stop_requested()) _mm_pause();
    });
    Signal("tid-spin", std::to_string(ready.get()));
  }

  zmq::context_t context(1);
  zmq::socket_t sub(context, zmq::socket_type::sub);
  sub.set(zmq::sockopt::rcvtimeo, 100);
  sub.set(zmq::sockopt::linger, 0);
  sub.set(zmq::sockopt::subscribe, "");
  sub.connect(endpoint);
  zmq::message_t message;
  Ns retries = 0;
  const auto limit = Now() + (t.warm + t.seconds + t.guard + 30) * 1'000'000'000LL;
  for (Ns i = 0; i < count;) {
    Ns begin = 0;
    if (!policy.Next(sub, message, begin)) {
      if (i >= kInitial) ++retries;
      Require(Now() < limit, "独立 SUB 等待消息超时");
      continue;
    }
    const Ns end = Now();
    if (message.more()) throw std::runtime_error("独立 SUB 收到多段消息");
    const auto* bytes = static_cast<const std::byte*>(message.data());
    const auto event = DecodeFrame({bytes, message.size()}, 0, BookMode::Mbo);
    if (!event.event || std::visit([](const auto& e) { return e.seq; }, *event.event) != i + 1)
      throw std::runtime_error("DATA_LOSS: 独立 SUB 行情解码失败、乱序或缺失");
    auto& data = payloads[i];
    data[0] = bytes[0];
    std::memcpy(data.data() + 1, bytes + prefix, message.size() - prefix);
    if (i >= kInitial) {
      received[i - kInitial] = end;
      if (entry) entered[i - kInitial] = begin;
    }
    if (++i == kInitial) Signal("initialized");
  }
  load.request_stop();
  Signal("received", std::to_string(received.back()));
  Verify(payloads);
  Save("t2.bin", received);
  if (entry) Save("enter.bin", entered);
  Signal("retries", std::to_string(retries));
  Signal("verified", std::to_string(count));
}
}  // namespace qbook::transport
