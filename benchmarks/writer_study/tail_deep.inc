// 仅在 level 3 的实验进程中使用。按物理批次记录前台/后台线程自己的内核计数。
// 所有时间为单调钟纳秒。Codec 边界按本项目 Arrow 26.0.0 的调用顺序验证。
#include <sys/resource.h>
#include <arrow/api.h>
#include <arrow/util/compression.h>
#include <algorithm>

namespace qdeep {
using qtail::Ns;
using qtail::Cpu;
using qtail::Now;
struct Counters {
  long vcsw, ivcsw, minor, major, reads, writes;
  void Begin() {
    rusage u{};
    if (getrusage(RUSAGE_THREAD, &u)) throw std::runtime_error("线程资源采样失败");
    *this = {u.ru_nvcsw, u.ru_nivcsw, u.ru_minflt, u.ru_majflt, u.ru_inblock, u.ru_oublock};
  }
  void End() {
    Counters end{};
    end.Begin();
    *this = {end.vcsw-vcsw, end.ivcsw-ivcsw, end.minor-minor, end.major-major,
             end.reads-reads, end.writes-writes};
  }
  void Print(std::ostream& out) const {
    out << ',' << vcsw << ',' << ivcsw << ',' << minor << ',' << major
        << ',' << reads << ',' << writes;
  }
};
struct Batch {
  Counters bg;
  int ncols, codecs, preps;
  bool pending, bad;
  Ns codec, prep, prep_cpu, maximum, col, start, current, cpu;
  Ns pool_alloc, pool_bytes;
  Ns by_col[11];
};
static Counters waits[200000];
static Batch tasks[200000];
static thread_local Batch* current;

static void Begin(size_t i, int cols) {
  auto& x = tasks[i];
  x = {};
  x.ncols = cols;
  x.col = -1;
  current = &x;
  auto* pool = arrow::default_memory_pool();
  x.pool_alloc = pool->num_allocations();
  x.pool_bytes = pool->total_bytes_allocated();
  x.bg.Begin();
}

static void End() {
  auto& x = *current;
  x.bg.End();
  current = nullptr;
  auto* pool = arrow::default_memory_pool();
  x.pool_alloc = pool->num_allocations() - x.pool_alloc;
  x.pool_bytes = pool->total_bytes_allocated() - x.pool_bytes;
}

// 压缩器创建返回到第一次 ZSTD 压缩入口，包含编码、统计、内存和探针成本。
// 一个列的第二份数据页不重复计入。若 write 在首次压缩前出现，标记不可拆分。
static void FirstZ() {
  if (!current || !current->pending) return;
  auto& x = *current;
  Ns dt = Now() - x.current;
  x.prep_cpu += Cpu() - x.cpu;
  x.prep += dt;
  x.pending = false;
  if (x.preps >= 11 || x.preps + 1 != x.codecs) x.bad = true;
  else x.by_col[x.preps] = dt;
  if (dt > x.maximum) {
    x.maximum = dt;
    x.col = x.preps;
    x.start = x.current;
  }
  ++x.preps;
}
template<class Span> static void Save(size_t n, const Span* spans) {
  auto out = qbook::e2e::Output("deep.csv");
  out << "batch,ncols,codec_count,prep_count,valid,codec,prep,prep_cpu,prep_max,prep_col0,prep_start,prep_other,"
         "front_vcsw,front_ivcsw,front_minflt,front_majflt,front_inblock,front_oublock,"
         "bg_vcsw,bg_ivcsw,bg_minflt,bg_majflt,bg_inblock,bg_oublock,pool_alloc,pool_bytes";
  for (int j=0;j<11;++j) out << ",prep" << j;
  out << '\n';
  for (size_t i=0;i<n;++i) {
    const auto& x=tasks[i];
    const auto& b=qtail::back[i];
    Ns rem=spans[i].end-spans[i].start-b.io.sum-b.z.sum-x.codec-x.prep;
    bool valid = !x.bad && !x.pending && x.codecs==x.ncols && x.preps==x.ncols &&
                 x.col>=0 && x.col<x.ncols && rem>=0;
    out << i << ',' << x.ncols << ',' << x.codecs << ',' << x.preps << ',' << valid
        << ',' << x.codec << ',' << x.prep << ',' << x.prep_cpu << ',' << x.maximum
        << ',' << x.col << ',' << x.start << ',' << rem;
    waits[i].Print(out);
    x.bg.Print(out);
    out << ',' << x.pool_alloc << ',' << x.pool_bytes;
    for (Ns v: x.by_col) out << ',' << v;
    out << '\n';
  }
  out.close();
}
}
namespace arrow::util {
Result<std::unique_ptr<Codec>> Codec::Create(Compression::type type, const CodecOptions& opt) {
  using Fn = Result<std::unique_ptr<Codec>> (*)(Compression::type,const CodecOptions&);
  static auto real = qtail::Lookup<Fn>("_ZN5arrow4util5Codec6CreateENS_11Compression4typeERKNS0_12CodecOptionsE");
  if (!qdeep::current || !qtail::active || qtail::inside) return real(type,opt);
  auto& x = *qdeep::current;
  if (x.pending || type != Compression::ZSTD) x.bad = true;
  ++x.codecs;
  const auto start = qtail::Now();
  auto result = real(type,opt);
  x.codec += qtail::Now() - start;
  x.pending = true;
  x.cpu = qtail::Cpu();
  x.current = qtail::Now();
  return result;
}
}
