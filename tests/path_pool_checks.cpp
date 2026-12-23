// 单独编译运行的发布池功能检查，不能和性能采样并跑。
// 例：D 是 scripts/build-path.sh init 的仓库外临时目录。
// clang-format off
// g++ -O1 -std=c++23 -pthread -Iinclude -Itests -Ibenchmarks -Ithird_party/qlib/include -Ithird_party/cppzmq -Ithird_party/libzmq/include tests/path_pool_checks.cpp "$D/original/libzmq.so.5" -Wl,-rpath,"$D/original" -o "$D/check-pool"
// env -u QP_DIR timeout 30s "$D/check-pool"
// clang-format on
#include "transport/PathPool.h"
#include <array>
#include <cstring>
#include <iostream>

using qbook::e2e::Require;
using qbook::testing::EncodedFrame;
using qbook::transport::PathPool;

// 交替填充不同长度和内容的二进制帧，捕捉复用后长度或载荷串帧。
EncodedFrame Data(size_t n) {
  EncodedFrame frame;
  frame.size = std::array<unsigned, 3>{49, 65, 81}[n % 3];
  for (size_t i = 0; i < frame.size; ++i)
    frame.storage[i] =
        std::byte{static_cast<unsigned char>((n * 43 + i) % 256)};
  return frame;
}
void Check(zmq::socket_t &sub, size_t n) {
  auto expected = Data(n);
  zmq::message_t m;
  Require(sub.recv(m).has_value() && !m.more() && m.size() == expected.size &&
              !std::memcmp(expected.storage.data(), m.data(), m.size()),
          "接收帧错");
}
void Options(zmq::socket_t &s) {
  s.set(zmq::sockopt::linger, 0);
  s.set(zmq::sockopt::rcvtimeo, 2500);
  s.set(zmq::sockopt::sndtimeo, 2500);
}
// 四个槽多次环绕。第二个订阅者延后读取，或在第六帧前中退。
template <bool Borrow> void Fanout(bool early) {
  PathPool pool(4);
  {
    zmq::context_t ctx(1);
    zmq::socket_t pub(ctx, zmq::socket_type::xpub),
        s1(ctx, zmq::socket_type::sub), s2(ctx, zmq::socket_type::sub);
    Options(pub);
    pub.set(zmq::sockopt::xpub_verbose, 1);
    pub.set(zmq::sockopt::xpub_nodrop, 1);
    pub.bind("tcp://127.0.0.1:*");
    for (auto *s : {&s1, &s2}) {
      Options(*s);
      s->set(zmq::sockopt::subscribe, "");
      s->connect(pub.get(zmq::sockopt::last_endpoint));
      zmq::message_t m;
      Require(pub.recv(m).has_value() && m.size() == 1 &&
                  *static_cast<unsigned char *>(m.data()) == 1,
              "订阅未完成");
    }
    std::atomic<int> ready{};
    std::jthread producer([&](std::stop_token stop) {
      for (int i = 0; i < 64; ++i) {
        if (!pool.Prepare(i, Data(i), stop))
          return;
        ready.store(i + 1);
      }
    });
    for (size_t n = 0; n < 64; ++n) {
      if (early && n == 5)
        s2.close();
      // 与生成的发布者一致，等票期间处理 XPUB 管道终止等命令。
      while (ready.load() <= int(n)) {
        (void)pub.get(zmq::sockopt::events);
        std::this_thread::yield();
      }
      pool.Send<Borrow>(pub, n);
      Check(s1, n);
    }
    if (!early)
      for (size_t n = 0; n < 64; ++n)
        Check(s2, n);
  }
  pool.Finish(Borrow ? 'C' : 'B', 64, 0);
}
// 没有对端时发送超时，两种所有权路径均须归还唯一的槽。
template <bool Borrow> void Error() {
  PathPool pool(1);
  {
    zmq::context_t ctx(1);
    zmq::socket_t pub(ctx, zmq::socket_type::pair);
    Options(pub);
    pub.set(zmq::sockopt::sndtimeo, 1);
    Require(pool.Prepare(0, Data(0), {}), "准备失败");
    bool failed = false;
    try {
      pool.Send<Borrow>(pub, 0);
    } catch (const std::runtime_error &) {
      failed = true;
    }
    Require(failed, "预期发送失败");
  }
  pool.Finish(Borrow ? 'C' : 'B', 1, 0);
}
// inproc 让接收者直接持有外部数据。槽未归还时取消操作应阻止覆盖。
void Hold() {
  PathPool pool(1);
  {
    zmq::context_t ctx(1);
    zmq::socket_t pub(ctx, zmq::socket_type::pair),
        sub(ctx, zmq::socket_type::pair);
    Options(pub);
    Options(sub);
    pub.bind("inproc://hold");
    sub.connect("inproc://hold");
    Require(pool.Prepare(0, Data(0), {}), "准备失败");
    pool.Send<true>(pub, 0);
    zmq::message_t m;
    Require(sub.recv(m).has_value(), "接收失败");
    std::stop_source stop;
    stop.request_stop();
    Require(!pool.Prepare(1, Data(1), stop.get_token()), "过早释放");
    m.rebuild();
    Require(pool.Prepare(1, Data(1), stop.get_token()), "没有及时释放");
    pool.Send<true>(pub, 1);
  }
  pool.Finish('C', 2, 0);
}
int main() {
  Hold();
  Error<true>();
  Error<false>();
  for (bool early : {false, true}) {
    Fanout<true>(early);
    Fanout<false>(early);
  }
  std::cout << "7 cases passed\n";
}
