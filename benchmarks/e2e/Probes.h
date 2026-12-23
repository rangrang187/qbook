#pragma once
#include <cstdint>
#include <string_view>
namespace qbook {
class BookThread;
struct Metrics;
namespace e2e {
// 仅实验目标调用。线程各自写入，所有跨阶段业务状态在 join 后读取。
void RegisterThread(std::string_view stage);
void BatchWritten(std::string_view file, std::int64_t rows);
void Closing(bool done);
void InspectAfterJoin(const BookThread &, const Metrics &);
} // namespace e2e
} // namespace qbook
