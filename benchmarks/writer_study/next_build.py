"""复用 V9 副本和 Release 参数。所有注入都只写入独立的构建目录。"""

import concurrent.futures
import json
import shlex
import subprocess as sp
import sys
from pathlib import Path

import next_slots
import next_timeout
from codec_service_build import generate
from parallel import _once

HERE = Path(__file__).resolve().parent

# 诊断轮需要 Writer 出队、Commit 两个额外边界。只有前台写，服务 join 后再导出。
PROBE = r"""
#pragma once
#include "Trial.h"
#include <cstdlib>
namespace nextprobe {
inline const bool detail = std::getenv("QN_DETAIL") && std::string_view(std::getenv("QN_DETAIL")) == "1";
struct Mark { std::int64_t pop, append; };
inline Mark current{};
inline std::vector<Mark> events;
}
"""


def parquet(src):
    src = next_slots.transform(next_timeout.transform(generate(src)))
    src = '#include "next_probe.h"\n#include "next_codec.h"\n' + src
    src = _once(
        src,
        "std::size_t order_count;",
        """std::size_t order_count;
std::vector<std::int64_t> trade_times, cancel_times;
std::size_t trade_count, cancel_count;""",
    )
    src = _once(
        src,
        '  e2e::Save("recv_orders.bin", order_received);',
        """  e2e::Save("recv_orders.bin", order_received);
  trade_times.resize(trade_count);
  cancel_times.resize(cancel_count);
  e2e::Save("recv_trades.bin", trade_times);
  e2e::Save("recv_cancels.bin", cancel_times);""",
    )
    src = _once(
        src,
        "  parquet::ArrowWriterProperties::Builder arrow_properties;",
        """  nextcodec::Configure(properties, sink->file);
  if (sink->file == "trades.parquet") trade_times.resize(std::stoull(std::getenv("QN_TRADES")));
  if (sink->file == "cancels.parquet") cancel_times.resize(std::stoull(std::getenv("QN_CANCELS")));
  parquet::ArrowWriterProperties::Builder arrow_properties;""",
    )
    src = _once(
        src,
        "  batch.reset();",
        """  if (sink.file == "trades.parquet" || sink.file == "cancels.parquet") {
    const bool trade = sink.file == "trades.parquet";
    auto& times = trade ? trade_times : cancel_times;
    auto& pos = trade ? trade_count : cancel_count;
    auto n = static_cast<std::size_t>(rows);
    if (n > times.size() - pos) throw std::runtime_error("接收时间缓冲不足");
    const auto& col = static_cast<const arrow::Int64Array&>(*batch->column(trade ? 6 : 4));
    std::memcpy(times.data()+pos,col.raw_values(),n*sizeof(std::int64_t));
    pos += n;
  }
  batch.reset();""",
    )
    return _once(
        src,
        "  if (++sink.rows == 1)",
        """  if (nextprobe::detail) nextprobe::current.append = e2e::Now();
  if (++sink.rows == 1)""",
    )


def writer(src):
    return '#include "next_probe.h"\n' + _once(
        next_timeout.writer(src),
        "    if (record) {",
        """    if (record) {
      if (nextprobe::detail) nextprobe::current.pop = e2e::Now();""",
    )


def service(src):
    src = '#include "next_probe.h"\n' + src
    src = _once(
        src,
        "    trace.batches.reserve((kInitial + t.Count()) / c.batch_rows + 4096);",
        """    trace.batches.reserve(200000);
    if (nextprobe::detail) nextprobe::events.resize(t.Count());""",
    )
    src = _once(
        src,
        "  trace.last_add = time;",
        """  trace.last_add = time;
  if (nextprobe::detail) nextprobe::events.at(seq-kInitial-1) = nextprobe::current;""",
    )
    return _once(
        src,
        '    Save("add.bin", trace.added);',
        """    Save("add.bin", trace.added);
    if (nextprobe::detail) Save("detail.bin", nextprobe::events);""",
    )


def verify(src):
    # 在原五文件、业务状态和快照核验之外，逐行核对本机时间并记录物理行组边界。
    src = '#include "next_codec.h"\n#include "codec_policy.h"\n' + src
    src = _once(
        src,
        "  MarketGenerator gen;",
        """  std::ifstream local[] = {
    std::ifstream("recv_orders.bin", std::ios::binary),
    std::ifstream("recv_trades.bin", std::ios::binary),
    std::ifstream("recv_cancels.bin", std::ios::binary)};
  MarketGenerator gen;""",
    )
    src = _once(
        src,
        "    if (recv < lo || recv > hi)",
        """    Ns expected_recv;
    if (!local[kind].read(reinterpret_cast<char*>(&expected_recv),sizeof(Ns)) || expected_recv!=recv)
      throw std::runtime_error("接收时间读回不一致");
    if (recv < lo || recv > hi)""",
    )
    src = _once(
        src,
        "  model.Final();",
        """  model.Final();
  for (auto& f : local) Require(f.peek()==EOF && f.eof(),"接收时间多余");
  auto groups = Output("rowgroups.csv");
  groups<<"file,rows\\n";
  Require(std::getenv("QN_CODEC") != nullptr,"校验器缺少 QN_CODEC");
  std::string policy = std::getenv("QN_CODEC");
  if (policy=="V9") policy="KKZ:KKKZ";""",
    )
    src = _once(
        src,
        "      auto group = meta->RowGroup(i);",
        """      auto group = meta->RowGroup(i);
      groups << name << ',' << group->num_rows() << '\\n';""",
    )
    src = _once(
        src,
        "        raw += col->total_uncompressed_size();",
        """        using E = parquet::Encoding;
        const auto field = col->path_in_schema()->ToDotString();
        const std::string_view f = name;
        if (f=="orders.parquet" || f=="trades.parquet" || f=="cancels.parquet") {
          const auto split = policy.find(':');
          auto expected = f=="orders.parquet" ? qwcodec::Encoding("V9",field) :
            nextcodec::Encoding(f=="trades.parquet" ? policy.substr(split+1) : policy.substr(0,split),field);
          const auto& codes = col->encodings();
          Require(col->has_dictionary_page()==(expected==E::RLE_DICTIONARY) &&
            std::find(codes.begin(),codes.end(),expected)!=codes.end(),"列编码没有生效 "+field);
        }
        raw += col->total_uncompressed_size();""",
    )
    return _once(src, "  sizes.close();", "  sizes.close();\n  groups.close();")


def build(b):
    src, out = b / "study", b / "next/study"
    out.mkdir(parents=True, exist_ok=True)
    assert "CMAKE_BUILD_TYPE:STRING=Release" in (b / "CMakeCache.txt").read_text().splitlines()
    (out / "next_probe.h").write_text(PROBE)
    (out / "ParquetWriter.h").write_text(next_timeout.header((src / "ParquetWriter.h").read_text()))
    last = sp.check_output(
        ["ninja", "-t", "commands", "qbook_latency"], text=True, cwd=b
    ).splitlines()[-1]
    link = shlex.split(last.split("&&")[1])
    link[link.index("-o") + 1] = str(out / "study")
    jobs = []
    for item in json.loads((b / "compile_commands.json").read_text()):
        path = Path(item["file"])
        if "qbook_latency.dir/" not in item["command"]:
            continue
        trans = dict(
            ParquetWriter=parquet, WriterThread=writer, ServiceTrial=service, Validate=verify
        )
        if path.stem not in {*trans, "FeedThread", "BookThread", "Service"}:
            continue
        cc = shlex.split(item["command"])
        idx = cc.index("-o") + 1
        obj = src / (path.name + ".o")
        if path.stem in trans or path.stem == "Service":
            obj = out / obj.name
            if path.stem in trans:
                target = out / path.name
                target.write_text(
                    trans[path.stem](
                        (path if path.stem == "Validate" else src / path.name).read_text()
                    )
                )
                cc[cc.index(str(path))] = str(target)
            jobs.append(cc)
        link[link.index(cc[idx])] = str(obj)
        cc[idx] = str(obj)
        cc[1:1] = ["-I" + str(out), "-I" + str(HERE)]
    assert len(jobs) == 5
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda cmd: sp.run(cmd, check=True, cwd=b), jobs))
    sp.run(link, check=True, cwd=b)


if __name__ == "__main__":
    build(Path(sys.argv[1]).resolve())
