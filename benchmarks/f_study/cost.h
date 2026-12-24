#pragma once
#include <fstream>
#include <ctime>
#include <string>
#include <array>
#include <stdexcept>
// 只有后台线程写入。到进程正常退出时再导出，避免记录行为干扰文件写入。
namespace f_cost {
inline long now(clockid_t clock) {
  timespec t{};
  if (clock_gettime(clock, &t)) throw std::runtime_error("clock");
  return t.tv_sec * 1000000000L + t.tv_nsec;
}
struct Entry { long start,end,cpu,rows; std::string file; };
struct Log {
  std::array<Entry, 150000> entries;
  size_t count{};
  ~Log() {
    if (!count) return;
    std::ofstream out("batch_cost.csv");
    out<<"start,end,cpu_ns,rows,file\n";
    for(size_t i=0;i<count;++i){
      const auto& e=entries[i];
      out<<e.start<<','<<e.end<<','<<e.cpu<<','<<e.rows<<','<<e.file<<'\n';
    }
  }
};
inline Log log;
inline void save(long start,long cpu,long rows,const std::string& file){
  const long end=now(CLOCK_MONOTONIC), consumed=now(CLOCK_THREAD_CPUTIME_ID)-cpu;
  log.entries.at(log.count++)={start,end,consumed,rows,file};
}
}
