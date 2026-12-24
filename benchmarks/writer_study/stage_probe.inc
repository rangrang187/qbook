// 只链接到独立实验副本。在后台 WriteTable 的动态范围内记录实际调用。
// 每个列块由一个 Codec::Create 标识，列结构及事件顺序还要由分析脚本核验。
#include <arrow/api.h>
#include <arrow/util/compression.h>
#include <dlfcn.h>
#include <zstd.h>
#include <unistd.h>

namespace qwstage {
using qbook::e2e::Now;
using Ns = long;
struct Column {
  Ns begin, codec, pre_free, post_free, second_z, first_w_end;
  Ns first_z, last_z, compress, first_write, last_write, output, release;
  Ns bytes, input, packed, z1, in1, out1;
  int nwrite, nz, nfree;
};
struct Batch {
  Column cols[12];
  int n, overflow;
  long cpu;
};
static Batch data[42000];
static thread_local Batch* current;
static thread_local bool inside;
static Column* Active() {
  if (!current || inside) return nullptr;
  if (current->n < 1 || current->n > 12) { ++current->overflow; return nullptr; }
  return &current->cols[current->n-1];
}
static long Cpu() {
  timespec t{};
  if (clock_gettime(CLOCK_THREAD_CPUTIME_ID, &t)) std::terminate();
  return t.tv_sec * 1000000000L + t.tv_nsec;
}
static void Begin(size_t index) {
  if (index >= std::size(data)) throw std::runtime_error("stage buffer full");
  current = &data[index];
  current->cpu = Cpu();
}
static void End() {
  current->cpu = Cpu() - current->cpu;
  current = nullptr;
}
static void Save(size_t size) {
  auto f = qbook::e2e::Output("stages_raw.csv");
  f << "batch,col,cpu,start,codec,pre_free,post_free,second_z,first_w_end,first_z,last_z,compress,"
       "first_w,last_w,write,release,bytes,input,packed,z1,in1,out1,nwrite,nz,nfree\n";
  for (size_t i=0; i<size; ++i) {
    const auto& b=data[i];
    if (b.overflow || !b.n) throw std::runtime_error("incomplete stage trace");
    for (int j=0; j<b.n; ++j) {
      const auto& c=b.cols[j];
      f<<i<<','<<j<<','<<b.cpu<<','<<c.begin<<','<<c.codec<<','<<c.pre_free<<','<<c.post_free
       <<','<<c.second_z<<','<<c.first_w_end<<','<<c.first_z<<','<<c.last_z<<','<<c.compress
       <<','<<c.first_write<<','<<c.last_write<<','<<c.output<<','<<c.release<<','<<c.bytes
       <<','<<c.input<<','<<c.packed<<','<<c.z1<<','<<c.in1<<','<<c.out1
       <<','<<c.nwrite<<','<<c.nz<<','<<c.nfree<<'\n';
    }
  }
  f.close();
}
template<class T> T Resolve(const char* name) {
  auto fn = reinterpret_cast<T>(dlsym(RTLD_NEXT, name));
  if (!fn) std::terminate();
  return fn;
}
struct Timer {
  Ns begin;
  Timer() : begin(Now()) { inside = true; }
  ~Timer() { inside = false; }
};
}
namespace arrow::util {
Result<std::unique_ptr<Codec>> Codec::Create(Compression::type type, const CodecOptions& opt) {
  using namespace qwstage;
  using Fn = Result<std::unique_ptr<Codec>> (*)(Compression::type,const CodecOptions&);
  static auto real = Resolve<Fn>("_ZN5arrow4util5Codec6CreateENS_11Compression4typeERKNS0_12CodecOptionsE");
  if (!current || inside) return real(type,opt);
  ++current->n;
  auto c = Active();
  if (!c || type!=Compression::ZSTD) throw std::runtime_error("unexpected codec");
  Timer t;
  auto r=real(type,opt);
  c->begin=t.begin;
  c->codec=Now()-t.begin;
  return r;
}
}
namespace qwstage {
template<class F, class ...Args>
size_t Compress(F fn,ZSTD_CCtx* ctx,void* dst,size_t cap,const void* src,size_t len,Args... args) {
  auto c=Active();
  if (!c) return fn(ctx,dst,cap,src,len,args...);
  Timer t;
  auto r=fn(ctx,dst,cap,src,len,args...);
  c->last_z=Now();
  if (!c->nz++) { c->first_z=t.begin; c->z1=c->last_z-t.begin; c->in1=len; c->out1=r; }
  else c->second_z=t.begin;
  c->compress+=c->last_z-t.begin; c->input+=len; c->packed+=r;
  return r;
}
}
extern "C" size_t ZSTD_compressCCtx(ZSTD_CCtx* ctx,void* dst,size_t cap,const void* src,size_t len,int level) {
  static auto real=qwstage::Resolve<decltype(&ZSTD_compressCCtx)>("ZSTD_compressCCtx");
  return qwstage::Compress(real,ctx,dst,cap,src,len,level);
}
extern "C" size_t ZSTD_compress2(ZSTD_CCtx* ctx,void* dst,size_t cap,const void* src,size_t len) {
  static auto real=qwstage::Resolve<decltype(&ZSTD_compress2)>("ZSTD_compress2");
  return qwstage::Compress(real,ctx,dst,cap,src,len);
}
extern "C" size_t ZSTD_freeCCtx(ZSTD_CCtx* ctx) {
  using namespace qwstage;
  static auto real=Resolve<decltype(&ZSTD_freeCCtx)>("ZSTD_freeCCtx");
  auto c=Active();
  if (!c) return real(ctx);
  Timer t;
  auto r=real(ctx);
  auto elapsed=Now()-t.begin;
  c->release+=elapsed; ++c->nfree;
  (c->nz ? c->post_free : c->pre_free)+=elapsed;
  return r;
}
extern "C" ssize_t write(int fd,const void* buf,size_t n) {
  using namespace qwstage;
  static auto real=Resolve<decltype(&write)>("write");
  auto c=Active();
  if (!c) return real(fd,buf,n);
  Timer t;
  auto r=real(fd,buf,n);
  int err=errno;
  c->last_write=Now();
  if (!c->nwrite++) { c->first_write=t.begin; c->first_w_end=c->last_write; }
  c->output+=c->last_write-t.begin;
  if (r>0) c->bytes+=r;
  errno=err;
  return r;
}
