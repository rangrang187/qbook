// 仅用于实验进程。前台、后台独占各自的记录，join 后按 FIFO 序号输出。
#include "Trial.h"
#include <cerrno>
#include <cstdlib>
#include <ctime>
#include <dlfcn.h>
#include <unistd.h>
#include <zstd.h>

namespace qtail {
using Ns = std::int64_t;
using qbook::e2e::Now;
inline const int level = [] {
  const char* s = std::getenv("QN_TAIL");
  return s ? std::atoi(s) : 0;
}();
struct Signal { Ns begin, store, notify; };
struct Front {
  Ns wait_begin, wait_return, calls, cpu;
  Signal pub;
};
struct Part {
  Ns count, sum, maximum, cpu, start;
};
struct Back {
  Ns pick, cpu, callback;
  Signal done;
  Ns bytes;
  Part io, z;
};
static Front front[200000];
static Back back[200000];
static thread_local Front* f;
static thread_local Back* b;
static thread_local bool inside;
static thread_local bool active;
static Ns Cpu() noexcept {
  timespec t{};
  if (::clock_gettime(CLOCK_THREAD_CPUTIME_ID, &t)) std::terminate();
  return t.tv_sec * 1000000000LL + t.tv_nsec;
}
static void WaitBegin() {
  if (f && !f->calls++) f->wait_begin = Now();
}
static void WaitEnd() {
  if (f) f->wait_return = Now();
}
static void Save(size_t n) {
  if (!level) return;
  auto out = qbook::e2e::Output("tail.csv");
  out << "batch,wait_begin,wait_return,wait_calls,acquire_cpu,publish_begin,publish_store,publish_notify,"
         "pick,write_cpu,callback_end,release_begin,release_store,release_notify,"
         "nwrite,bytes,io,io_max,io_cpu,io_start,nz,compress,z_max,z_cpu,z_start\n";
  for (size_t i=0; i<n; ++i) {
    const auto& a = front[i];
    const auto& x = back[i];
    out << i << ',' << a.wait_begin << ',' << a.wait_return << ',' << a.calls << ',' << a.cpu
        << ',' << a.pub.begin << ',' << a.pub.store << ',' << a.pub.notify
        << ',' << x.pick << ',' << x.cpu << ',' << x.callback
        << ',' << x.done.begin << ',' << x.done.store << ',' << x.done.notify
        << ',' << x.io.count << ',' << x.bytes << ',' << x.io.sum << ',' << x.io.maximum
        << ',' << x.io.cpu << ',' << x.io.start << ',' << x.z.count << ',' << x.z.sum
        << ',' << x.z.maximum << ',' << x.z.cpu << ',' << x.z.start << '\n';
  }
  out.close();
}
template<class Fn> static Fn Lookup(const char* symbol) {
  auto p = reinterpret_cast<Fn>(dlsym(RTLD_NEXT, symbol));
  if (!p) std::terminate();
  return p;
}
struct Timer {
  Part& p;
  Ns cpu, begin;
  explicit Timer(Part& x) : p(x) {
    inside = true;
    cpu = level >= 3 ? Cpu() : 0;
    begin = Now();
  }
  ~Timer() {
    int saved = errno;
    Ns dt = Now() - begin;
    if (level >= 3) p.cpu += Cpu() - cpu;
    ++p.count;
    p.sum += dt;
    if (dt > p.maximum) { p.maximum = dt; p.start = begin; }
    inside = false;
    errno = saved;
  }
};
template<class Fn, class... Args>
static size_t Compress(Fn fn, Args... args) {
  if (!active || inside) return fn(args...);
  Timer t(b->z);
  return fn(args...);
}
}
extern "C" ssize_t write(int fd, const void* buf, size_t n) {
  static auto real = qtail::Lookup<decltype(&write)>("write");
  if (!qtail::active || qtail::inside) return real(fd,buf,n);
  qtail::Timer t(qtail::b->io);
  auto r = real(fd,buf,n);
  if (r>0) qtail::b->bytes += r;
  return r;
}
extern "C" size_t ZSTD_compressCCtx(ZSTD_CCtx* ctx,void* dst,size_t cap,const void* src,size_t len,int level) {
  static auto real = qtail::Lookup<decltype(&ZSTD_compressCCtx)>("ZSTD_compressCCtx");
  return qtail::Compress(real,ctx,dst,cap,src,len,level);
}
extern "C" size_t ZSTD_compress2(ZSTD_CCtx* ctx,void* dst,size_t cap,const void* src,size_t len) {
  static auto real = qtail::Lookup<decltype(&ZSTD_compress2)>("ZSTD_compress2");
  return qtail::Compress(real,ctx,dst,cap,src,len);
}
