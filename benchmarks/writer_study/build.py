"""复用 CMake 产生的 Release 参数和目标，只重编修改过的实验翻译单元。"""

import concurrent.futures
import json
from pathlib import Path
import shlex
import subprocess as sp
import sys
import causal, idle, parallel

root = Path(__file__).resolve().parents[2]
b = Path(sys.argv[1]).resolve()
drain_probe = sys.argv[2:] == ["--observe-drain"]
out = b / "study"
if drain_probe:
    from combo_drain import instrument
    out = b / "drain" / "study"
    out.parent.mkdir(exist_ok=True)
out.mkdir(exist_ok=True)
(out / "ParquetWriter.h").write_text(
    parallel.header((root / "include/ParquetWriter.h").read_text())
)


def writer(src):
    return idle.writer(src).replace(
        "      if (study_spin)",
        "      if (writer_->StudyIdle()) continue;\n      if (study_spin)",
    )


def parquet(src):
    src = parallel.transform(src)
    before = '  Check(sink.writer->WriteTable(*table, rows), sink.file, "WriteTable");'
    assert src.count(before) == 1
    return r"""#include "Trial.h"
#include <fstream>
namespace {
struct Span { long long start,end; };
Span spans[200000];
size_t span_count;
}
namespace qbook::latency {
void SaveWriteTimes() {
  auto file = e2e::Output("write.csv");
  file << "start,end\n";
  for (size_t i=0; i<span_count; ++i) file<<spans[i].start<<','<<spans[i].end<<'\n';
  file.close();
}
}
""" + src.replace(
        before,
        """  if (span_count == 200000) throw std::runtime_error("批次时间戳已满");
  const auto start = e2e::Now();
"""
        + before
        + """
  spans[span_count++] = {start, e2e::Now()};""",
    )


def service(src):
    return "namespace qbook::latency { void SaveWriteTimes(); }\n" + causal.service(
        src
    ).replace(
        "  latency::ExportRecordBlocks();",
        "  latency::SaveWriteTimes();\n  latency::ExportRecordBlocks();",
    )


gen = dict(
    FeedThread=causal.feed,
    BookThread=causal.book,
    WriterThread=writer,
    ServiceTrial=service,
    ParquetWriter=parquet,
)
if drain_probe:
    gen["ParquetWriter"] = lambda src: instrument(parquet(src))
cmd = sp.check_output(
    ["ninja", "-t", "commands", "qbook_latency"], cwd=b, text=True
).splitlines()[-1]
link = shlex.split(cmd.split("&&")[1])
link[link.index("-o") + 1] = str(out / "study")


def build(c):
    src = Path(c["file"])
    target = out / src.name
    target.write_text(gen[src.stem](src.read_text()))
    args = shlex.split(c["command"])
    i = args.index("-o") + 1
    obj = str(target) + ".o"
    link[link.index(args[i])] = obj
    args[i] = obj
    args[args.index(str(src))] = str(target)
    args.insert(1, "-I" + str(out))
    sp.run(args, cwd=b, check=True)


jobs = [
    x
    for x in json.loads((b / "compile_commands.json").read_text())
    if "qbook_latency.dir/" in x["command"] and Path(x["file"]).stem in gen
]
assert len(jobs) == len(gen)
with concurrent.futures.ThreadPoolExecutor(5) as pool:
    list(pool.map(build, jobs))
sp.run(link, cwd=b, check=True)
