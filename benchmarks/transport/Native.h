#pragma once

#include "e2e/Trial.h"

namespace qbook::transport {
// 仅用于独立通信对照。两个进程从同一轮目录运行，shared 选择共享环或 TCP。
// 传输、解码和验证失败均抛异常，不能把部分读回的结果用于正式统计。
void Native(const e2e::Trial &t, bool publisher, bool shared);
} // namespace qbook::transport
