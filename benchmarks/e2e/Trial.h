#pragma once
#include <cstdint>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace qbook::e2e {
using Ns = std::int64_t;
namespace fs = std::filesystem;
inline void Require(bool ok, const std::string &why) {
  if (!ok)
    throw std::runtime_error(why);
}
inline Ns Now() {
  timespec t{};
  if (clock_gettime(CLOCK_MONOTONIC, &t))
    throw std::runtime_error("CLOCK_MONOTONIC");
  return t.tv_sec * 1'000'000'000LL + t.tv_nsec;
}
inline Ns Wall() {
  timespec t{};
  if (clock_gettime(CLOCK_REALTIME, &t))
    throw std::runtime_error("CLOCK_REALTIME");
  return t.tv_sec * 1'000'000'000LL + t.tv_nsec;
}
inline std::ofstream Output(const fs::path &path) {
  std::ofstream f;
  f.exceptions(std::ios::failbit | std::ios::badbit);
  f.open(path, std::ios::binary);
  return f;
}
template <class T> void Save(const fs::path &path, const std::vector<T> &v) {
  auto f = Output(path);
  f.write(reinterpret_cast<const char *>(v.data()), v.size() * sizeof(T));
  f.close();
}
inline void Signal(const std::string &name,
                   const std::string &contents = "ok") {
  auto f = Output(name + ".tmp");
  f << contents << '\n';
  f.close();
  fs::rename(name + ".tmp", name);
}
struct Trial {
  Ns rate, warm, seconds, guard;
  std::string mode;
  bool Timed() const { return mode != "A"; }
  bool Monitor() const { return mode == "C"; }
  Ns Count() const { return (warm + seconds + guard) * rate; }
  Ns Due(Ns i) const { return i * 1'000'000'000LL / rate; }
};
void Publish(const Trial &);
void Receive(const Trial &);
void Run(const Trial &);
void Validate(const Trial &);
void CheckGenerator();
} // namespace qbook::e2e
