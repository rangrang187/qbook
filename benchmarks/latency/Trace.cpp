// 每个时间点独立数组，只有所在的业务线程写。join 后才合并，避免共享写缓存行。
#include "Probe.h"
#include "e2e/MarketGenerator.h"
#include "e2e/Trial.h"
#ifdef QBOOK_TRANSPORT
#include "transport/Receiver.h"
#include "transport/Native.h"
#endif
#include <array>
#include <cstdlib>
#include <iostream>
#include <string>
#include <vector>

namespace qbook::latency {
namespace {
using namespace e2e;
std::array<std::vector<Ns>, 17> stamp;
std::size_t stride = 0;
std::uint64_t count = 0;
std::vector<std::uint64_t> selected;
}
bool Detail() noexcept { return stride != 0; }
void Mark(std::uint64_t seq, int stage, std::int64_t ns) noexcept {
#ifdef QBOOK_TRANSPORT
  if (stage == 2) {
    if (seq > kInitial && seq <= count + kInitial) retries += pending_retries;
    pending_retries = 0;
  }
  if (stage == 1 && seq > kInitial && seq <= count + kInitial) {
    stamp[1][seq - kInitial - 1] = ns;
    return;
  }
#endif
  if (seq <= kInitial || seq > count + kInitial) return;
  auto i = seq - kInitial - 1;
  if (stage != 2 && stage != 10) {
    if (!stride || selected[i / stride] != i) return;
    i /= stride;
  }
  stamp[stage][i] = ns;
}
void Service(const Trial &t) {
  count = t.Count();
  stride = std::stoul(std::getenv("QL_STRIDE") ? std::getenv("QL_STRIDE") : "0");
  Require(t.Timed() && stride <= 4096, "探针参数无效");
  if (stride) {
    std::mt19937_64 rng(42);
    for (std::uint64_t i = 0; i < count; i += stride)
      selected.push_back(i + rng() % std::min<std::uint64_t>(stride, count-i));
  }
  for (int j : {2,3,4,5,6,7,8,9,10,11,12,15,16})
    stamp[j].resize(j == 2 || j == 10 ? count : selected.size());
#ifdef QBOOK_TRANSPORT
  if (trace_entry) stamp[1].resize(count);
#endif
  Run(t);
#ifdef QBOOK_TRANSPORT
  if (trace_entry) Save("enter.bin", stamp[1]);
  Signal("retries", std::to_string(retries));
#endif
  if (stride) {
    SaveWaits();
    Save("index.bin", selected);
  }
  for (int j = 2; j < 17; ++j)
    if (!stamp[j].empty()) Save("t" + std::to_string(j) + ".bin", stamp[j]);
}
}
int main(int argc, char **argv) {
  using namespace qbook::e2e;
  try {
    Require(argc == 7, "role rate warm seconds guard mode");
    const std::string role = argv[1];
    Trial t{std::stoi(argv[2]),std::stoi(argv[3]),std::stoi(argv[4]),std::stoi(argv[5]),argv[6]};
    Require(t.rate > 0 && t.rate <= 2000000 && t.warm >= 0 && t.seconds > 0 &&
            t.guard >= 0 && t.warm+t.seconds+t.guard <= 300 && t.Count() <= 100000000 &&
            (t.mode == "C" || t.mode == "cal"), "参数超限");
#ifdef QBOOK_TRANSPORT
    qbook::latency::trace_entry = std::getenv("QL_RECV_ENTRY") != nullptr;
    const auto* path = std::getenv("QV_PATH");
    if (path && (std::string_view(path) == "native" || std::string_view(path) == "shm")) {
      Require(role == "receive" || role == "publish", "原生传输角色错误");
      qbook::transport::Native(t, role == "publish", std::string_view(path) == "shm");
      return 0;
    }
    if (role == "receive") {
      qbook::transport::Receive(t, std::getenv("QL_SPIN") != nullptr,
                                qbook::latency::trace_entry);
      return 0;
    }
#endif
    if (role=="service") qbook::latency::Service(t);
    else if (role=="publish") Publish(t);
    else if (role=="verify") Validate(t);
    else if (role=="receive") Receive(t);
    else throw std::invalid_argument("role");
  } catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
  }
}
