#pragma once

#include <pthread.h>
#include <sched.h>
#include <cstdlib>
#include <fstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <system_error>

namespace qbook::f_study {
// 仅对本实验进程中的业务线程设置亲和性，不动系统策略。后台继承前台的掩码。
inline void Configure(const char* name, bool book) {
  auto check = [](int rc, const char* op) {
    if (rc) throw std::system_error(rc, std::generic_category(), op);
  };
  auto self = pthread_self();
  check(pthread_setname_np(self, name), "pthread_setname_np");
  const auto* var = std::getenv("F_CPU");
  const std::string_view mode = var ? var : "free";
  if (mode == "free") return;
  if (mode != "pin3" && mode != "avoid3" && mode != "pair3" && mode != "pair2")
    throw std::invalid_argument("F_CPU 实验分组错误");
  const bool pair = mode == "pair3" || mode == "pair2";
  const int cpu = mode == "pair2" ? 2 : 3;
  if (pair && book) {
    std::ifstream topology("/sys/devices/system/cpu/cpu" + std::to_string(cpu) +
                           "/topology/thread_siblings_list");
    std::string siblings;
    if (!(topology >> siblings) ||
        siblings != std::to_string(cpu) + "," + std::to_string(cpu + 4))
      throw std::runtime_error("本机 CPU 拓扑与 F 实验不符");
  }
  cpu_set_t mask{}, applied{};
  check(pthread_getaffinity_np(self, sizeof mask, &mask), "getaffinity");
  if (book) {
    if (!CPU_ISSET(cpu, &mask) || (pair && !CPU_ISSET(cpu + 4, &mask)))
      throw std::runtime_error("Qbook 进程不允许分配实验核心");
    CPU_ZERO(&mask);
    CPU_SET(cpu, &mask);
  } else if (mode != "pin3") {
    CPU_CLR(cpu, &mask);
    if (pair) CPU_CLR(cpu + 4, &mask);
  } else return;
  check(pthread_setaffinity_np(self, sizeof mask, &mask), "setaffinity");
  check(pthread_getaffinity_np(self, sizeof applied, &applied), "getaffinity");
  if (!CPU_EQUAL(&mask, &applied)) throw std::runtime_error("亲和性设置未生效");
}
} // namespace qbook::f_study
