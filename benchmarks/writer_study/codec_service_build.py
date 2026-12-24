"""保留 combo 的同一组对象和 Release 参数，仅在构建目录内替换 ParquetWriter。"""

import json
import shlex
import subprocess
import sys
from pathlib import Path

from combo_drain import instrument
from parallel import _once


def generate(source):
    source = instrument(source)
    source = _once(
        source,
        '#include "Trial.h"',
        """#include "Trial.h"
#include "codec_policy.h"
#include <cstring>
namespace {
std::vector<std::int64_t> order_received;
std::size_t order_count;
}""",
    )
    source = _once(
        source,
        "  properties.compression(parquet::Compression::ZSTD);",
        """  properties.compression(parquet::Compression::ZSTD);
  if (sink->file == "orders.parquet") {
    qwcodec::Configure(properties, std::getenv("QW_VARIANT"), std::getenv("QW_CODEC"));
    const auto* rows = std::getenv("QW_ORDER_ROWS");
    if (!rows) throw std::runtime_error("未提供预期订单总行数");
    // 在 Open 中分配并置零，避免在运行中扩容。
    order_received.resize(std::stoull(rows));
  }""",
    )
    source = _once(
        source,
        "  batch.reset();",
        """  // t2 是单调钟，不能重建 recv_ns。交给后台前保留 Arrow 原值，双方承担相同开销。
  if (sink.file == "orders.parquet") {
    const auto n = static_cast<std::size_t>(rows);
    if (n > order_received.size() - order_count)
      throw std::runtime_error("订单接收时间超出预期行数");
    const auto& col = static_cast<const arrow::Int64Array&>(*batch->column(6));
    std::memcpy(order_received.data() + order_count, col.raw_values(), n * sizeof(std::int64_t));
    order_count += n;
  }
  batch.reset();""",
    )
    return _once(
        source,
        "void SaveWriteTimes() {",
        """void SaveWriteTimes() {
  // 在服务 join 后导出。即使服务失败，也保留已交接的部分。
  order_received.resize(order_count);
  e2e::Save("recv_orders.bin", order_received);""",
    )


def build(b):
    src, out = b / "study", b / "codec/study"
    out.mkdir(parents=True, exist_ok=True)
    if "CMAKE_BUILD_TYPE:STRING=Release" not in (b / "CMakeCache.txt").read_text().splitlines():
        raise ValueError("服务对照需要 Release 构建")
    cmd = subprocess.check_output(
        ["ninja", "-t", "commands", "qbook_latency"], cwd=b, text=True
    ).splitlines()[-1]
    link = shlex.split(cmd.split("&&")[1])
    link[link.index("-o") + 1] = str(out / "study")
    jobs = set()
    for item in json.loads((b / "compile_commands.json").read_text()):
        original = Path(item["file"])
        common = src / original.name
        if "qbook_latency.dir/" not in item["command"] or not common.is_file():
            continue
        jobs.add(original.stem)
        cc = shlex.split(item["command"])
        index = cc.index("-o") + 1
        obj = src / (original.name + ".o")
        if original.name == "ParquetWriter.cpp":
            obj = out / obj.name
            generated = out / original.name
            generated.write_text(generate(common.read_text()))
            cc[cc.index(str(original))] = str(generated)
        link[link.index(cc[index])] = str(obj)
        if obj.parent == out:
            cc[index] = str(obj)
            cc[1:1] = ["-I" + str(src), "-I" + str(Path(__file__).resolve().parent)]
            subprocess.run(cc, cwd=b, check=True)
    if jobs != {"FeedThread", "BookThread", "WriterThread", "ServiceTrial", "ParquetWriter"}:
        raise ValueError(f"实验对象与 build.py 不一致 {jobs}")
    subprocess.run(link, cwd=b, check=True)


if __name__ == "__main__":
    build(Path(sys.argv[1]).resolve())
