#pragma once

#include "e2e/Trial.h"

namespace qbook::transport {
// 使用发布端写出的 endpoint，逐条核验种子 42 的 MBO 流。
// spin 模拟额外的 CPU 竞争，entry 单独控制是否记录成功 recv 的调用起点。
void Receive(const e2e::Trial& t, bool spin, bool entry);
}  // namespace qbook::transport
