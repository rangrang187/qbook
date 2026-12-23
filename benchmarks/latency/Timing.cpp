// x86-64 Linux，独立校准计时边界。裸 TSC 只用作乱序敏感性对照。
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cpuid.h>
#include <cstdint>
#include <cstdlib>
#include <ctime>
#include <iomanip>
#include <iostream>
#include <numeric>
#include <sched.h>
#include <string_view>
#include <thread>
#include <vector>
#include <x86intrin.h>

namespace {
using Tick = std::int64_t;
using namespace std::chrono;
struct Stamp {
  Tick ticks;
  unsigned aux = 0;
};

Tick Mono() {
  timespec t{};
  if (clock_gettime(CLOCK_MONOTONIC, &t) != 0) {
    std::cerr << "CLOCK_MONOTONIC 读取失败\n";
    std::exit(2);
  }
  return t.tv_sec * 1000000000LL + t.tv_nsec;
}

template<bool Serial, bool WithAux>
Stamp Tsc() {
  unsigned aux = 0;
  if constexpr (Serial) _mm_lfence();
  const auto t = WithAux ? __rdtscp(&aux) : __rdtsc();
  if constexpr (Serial) _mm_lfence();
  return {static_cast<Tick>(t), aux};
}

// 只把 TSC tick 换算成时间，不能将其视为 PMU 的 CPU cycles。
double Calibrate() {
  std::vector<double> rates;
  for (int i = 0; i < 5; ++i) {
    const auto begin = Mono();
    const auto a = Tsc<true, false>();
    std::this_thread::sleep_for(milliseconds(20));
    const auto b = Tsc<true, false>();
    const auto end = Mono();
    if (end <= begin || b.ticks <= a.ticks) std::exit(2);
    rates.push_back(double(b.ticks - a.ticks) / (end - begin));
    std::cerr << "TSC ticks/ns " << rates.back() << '\n';
  }
  std::sort(rates.begin(), rates.end());
  return rates[2];
}

struct Distribution {
  std::vector<double> ns;
  int zero = 0, backwards = 0, migrations = 0, cross_cpu = 0;
  void Emit(std::string_view name, std::string_view test, double rate,
            bool aux = false, bool handshake = false) {
    std::sort(ns.begin(), ns.end());
    const auto n = ns.size();
    auto quantile = [&](std::size_t rank) {
      return ns[(n * rank + 9999) / 10000 - 1];
    };
    std::cout << name << ',' << test << ',' << n << ',' << ns.front() << ','
              << quantile(100) << ',' << quantile(500) << ','
              << std::accumulate(ns.begin(), ns.end(), 0.0) / n << ','
              << quantile(5000);
    for (const int rank : {9000, 9500, 9900, 9990, 9999}) {
      std::cout << ',';
      if (n * (10000 - rank) >= 10000) std::cout << quantile(rank);
    }
    std::cout << ',' << ns.back() << ',' << zero << ',' << backwards << ',';
    if (aux) std::cout << migrations;
    std::cout << ',';
    if (handshake) std::cout << cross_cpu;
    std::cout << ',' << rate << '\n';
  }
};

inline void Work(std::uint64_t &v) {
  // 每步有数据依赖，空汇编约束阻止编译器将整个循环合并成一次乘加。
  for (int i = 0; i < 16; ++i) {
    v = v * 1664525 + 1013904223;
    asm volatile("" : "+r"(v) :: "memory");
  }
}

template<bool Workload, class Read>
void Pair(std::string_view name, Read read, double rate, bool aux) {
  constexpr int n = 200000;
  Distribution d;
  d.ns.resize(n);
  std::uint64_t v = 1;
  for (int i = 0; i < n; ++i) {
    const auto a = read();
    if constexpr (Workload) Work(v);
    const auto b = read();
    const auto delta = b.ticks - a.ticks;
    d.ns[i] = delta / rate;
    d.zero += delta == 0;
    d.backwards += delta < 0;
    d.migrations += a.aux != b.aux;
  }
  d.Emit(name, Workload ? "work16" : "pair", rate, aux);
}

// 外层批计时包含循环与读取，报告每批平均值的分布。
template<class Action>
void Batch(std::string_view name, std::string_view test, Action action) {
  constexpr int length = 4096;
  Distribution d;
  std::uint64_t v = 1;
  for (int batch = 0; batch < 101; ++batch) {
    const auto start = Mono();
    for (int i = 0; i < length; ++i) action(v);
    const auto duration = Mono() - start;
    d.ns.push_back(double(duration) / length);
    d.zero += duration == 0;
    d.backwards += duration < 0;
  }
  d.Emit(name, test, 1);
}

template<class Read>
void Handshake(std::string_view name, Read read, double rate, bool aux) {
  // A 发请求，B 读时，A 收到响应。同步保证 B 的读时理应落在 A 的区间内。
  // 这只能检验观察到的因果顺序，不保证所有 vCPU 同步到纳秒。
  constexpr int n = 20000;
  Distribution d;
  d.ns.resize(n);
  std::atomic<int> turn{0};
  Stamp middle{};
  int cpu = -1;
  std::jthread peer([&] {
    for (int i = 0; i < n; ++i) {
      while (turn.load(std::memory_order_acquire) != 1) _mm_pause();
      cpu = sched_getcpu();
      middle = read();
      turn.store(0, std::memory_order_release);
    }
  });
  for (int i = 0; i < n; ++i) {
    const auto current = sched_getcpu();
    const auto a = read();
    turn.store(1, std::memory_order_release);
    while (turn.load(std::memory_order_acquire) != 0) _mm_pause();
    const auto b = read();
    const auto delta = b.ticks - a.ticks;
    d.ns[i] = delta / rate;
    d.zero += delta == 0;
    d.backwards += a.ticks > middle.ticks || middle.ticks > b.ticks;
    d.migrations += a.aux != b.aux;
    d.cross_cpu += aux ? a.aux != middle.aux :
        current >= 0 && cpu >= 0 && current != cpu;
  }
  peer.join();
  d.Emit(name, "handshake", rate, aux, true);
}

template<class Read>
void Probe(std::string_view name, Read read, double rate = 1, bool aux = false,
           bool ordered = true) {
  Batch(name, "read_loop", [&](std::uint64_t &) {
    const auto t = read();
    asm volatile("" :: "r"(t.ticks) : "memory");
  });
  Pair<false>(name, read, rate, aux);
  Pair<true>(name, read, rate, aux);
  Batch(name, "work16_instrumented_loop", [&](std::uint64_t &v) {
    const auto a = read();
    Work(v);
    const auto b = read();
    asm volatile("" :: "r"(a.ticks), "r"(b.ticks) : "memory");
  });
  if (ordered) Handshake(name, read, rate, aux);
}
} // namespace

int main() {
  std::cout << std::setprecision(10)
            << "clock,test,n,min_ns,p1_ns,p5_ns,mean_ns,p50_ns,p90_ns,p95_ns,"
               "p99_ns,p999_ns,p9999_ns,max_ns,zero,backwards,migrations,cross_cpu,ticks_per_ns\n";
  std::cerr << std::setprecision(10)
            << "pair 是空区间；loop 为 101 个批均值，每批 4096 次，外层均使用 CLOCK_MONOTONIC。\n"
            << "handshake 是往返耗时，backwards 为对端读时落在往返区间外的次数。\n"
            << "migrations 只统计两端 AUX 不同。空列表示未测或尾部不足一条。\n";
  timespec res{};
  if (!clock_getres(CLOCK_MONOTONIC, &res))
    std::cerr << "CLOCK_MONOTONIC 标称分辨率 " << res.tv_sec * 1000000000LL + res.tv_nsec << " ns\n";
  Batch("baseline", "work16_loop", Work);
  Probe("steady_clock", [] {
    return Stamp{duration_cast<nanoseconds>(steady_clock::now().time_since_epoch()).count()};
  });
  Probe("clock_gettime", [] { return Stamp{Mono()}; });
  unsigned a, b, c, d;
  if (!__get_cpuid(1, &a, &b, &c, &d) || !(d & (1u << 4))) {
    std::cerr << "TSC N/A\n";
    return 0;
  }
  const auto rate = Calibrate();
  Probe("rdtsc", [] { return Tsc<false, false>(); }, rate, false, false);
  Probe("rdtsc_lfence", [] { return Tsc<true, false>(); }, rate);
  if (__get_cpuid(0x80000001u, &a, &b, &c, &d) && (d & (1u << 27))) {
    Probe("rdtscp", [] { return Tsc<false, true>(); }, rate, true, false);
    Probe("rdtscp_lfence", [] { return Tsc<true, true>(); }, rate, true);
  } else {
    std::cerr << "RDTSCP N/A\n";
  }
  std::cerr << "结束时再校准\n";
  Calibrate();
}
