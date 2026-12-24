// 只插入构建目录中的 ParquetWriter 副本。后台独占写入，join 后才导出。
// 按 orders 文件内的物理行组号命中，避免快照、其他文件交批先后改变实验对象。
#include <arrow/api.h>
namespace qstall {
using qbook::e2e::Now;
using qbook::e2e::Ns;
struct Pause {
  size_t order, batch;
  int requested;
  Ns first, last, begin, end;
};
static Pause events[25];
static size_t count;
static size_t orders;
static void BeforeWrite(const std::string& file, const arrow::Table& table, size_t batch) {
  if (file != "orders.parquet" || table.num_rows() != 1024) return;
  ++orders;
  if (count == 25 || orders != 3760 + 394 * count) return;
  // 每五个点一组，轮换各剂量在组内的先后次序。正式段约 0.45 至 14.54 秒。
  constexpr int ms[] = {0, 14, 2, 50, 16};
  const int target = ms[(count + 2 * (count / 5)) % 5];
  const auto& col = static_cast<const arrow::Int64Array&>(*table.column(0)->chunk(0));
  if (col.length() != 1024) throw std::runtime_error("orders 序号列块长度异常");
  auto& p = events[count++];
  p = {orders, batch, target, col.Value(0), col.Value(1023), Now(), 0};
  if (target) {
    const Ns until = p.begin + target * 1000000LL;
    const timespec deadline{until / 1000000000, until % 1000000000};
    int r;
    do {
      r = ::clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &deadline, nullptr);
    } while (r == EINTR);
    if (r) throw std::runtime_error("注入后台停顿失败");
  }
  p.end = Now();
}
static void Save() {
  auto out = qbook::e2e::Output("injection.csv");
  out << "order,batch,target_ms,first_seq,last_seq,begin,end\n";
  for (size_t i=0; i<count; ++i) {
    const auto& p = events[i];
    out << p.order << ',' << p.batch << ',' << p.requested << ',' << p.first << ','
        << p.last << ',' << p.begin << ',' << p.end << '\n';
  }
  out.close();
}
}
