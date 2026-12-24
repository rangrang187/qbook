"""用受控异常验证满额时等待者能收到后台失败。传入实验副本的 ParquetWriter.cpp。
这里只测试交接协议；真实文件错误另用 check_failure.check 校验。
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from parallel import _once


def verify(src):
    body = src[
        src.index("struct ParquetWriter::Study {") : src.index("bool ParquetWriter::StudyIdle")
    ]
    begin = body.index("  static void Write(")
    end = body.index("  void Poll()", begin)
    # 后台拿走第一项但不放行，直至前台已完成 K 次提交并进入等待分支。
    body = (
        body[:begin]
        + """
  static void Write(Sink&, const std::shared_ptr<arrow::Table>&, std::int64_t) {
    armed.wait(false);
    std::this_thread::sleep_for(std::chrono::milliseconds(2));
    throw std::runtime_error("simulated");
  }
"""
        + body[end:]
    )
    body = _once(
        body,
        "      completed_.wait(n, std::memory_order_acquire);",
        """
      armed.store(true);
      armed.notify_one();
      completed_.wait(n, std::memory_order_acquire);""",
    )
    program = (
        """
#include <qlib/single_queue.h>
#include <cstdlib>
#include <iostream>
#include <fstream>
#include <memory>
#include <thread>
#include <unistd.h>

std::atomic<bool> armed;
namespace arrow { struct Table {}; }
struct ParquetWriter { struct Sink {}; struct Study; };
namespace e2e { long long Now() { return 1; } }
long long posted[16];
size_t posted_count;
"""
        + body
        + """
int main() {
  ParquetWriter::Sink sink;
  auto worker = ParquetWriter::Study::Create();
  auto k = std::stoul(std::getenv("QN_K"));
  for (size_t i = 0; i < k; ++i) {
    worker->AcquireSlot();
    worker->Submit(sink, std::make_shared<arrow::Table>(), 1024);
  }
  try { worker->AcquireSlot(); }
  catch (const std::runtime_error& e) {
    if (std::string_view(e.what()) == "simulated" && posted_count == k) return 0;
  }
  return 1;
}
"""
    )
    with tempfile.TemporaryDirectory() as tmp:
        exe = Path(tmp) / "fail"
        include = Path(__file__).resolve().parents[2] / "third_party/qlib/include"
        subprocess.run(
            ["c++", "-std=c++23", "-O2", "-pthread", "-I", include, "-x", "c++", "-", "-o", exe],
            cwd=tmp,
            check=True,
            text=True,
            input=program,
        )
        print("K,capacity_reached,foreground_failure_propagated,joined")
        for k in ("1", "2", "4"):
            subprocess.run(
                [exe], cwd=tmp, timeout=3, check=True, env=dict(os.environ, QN_K=k, QW_KIND="combo")
            )
            print(f"{k},true,true,true")


if __name__ == "__main__":
    verify(Path(sys.argv[1]).read_text())
