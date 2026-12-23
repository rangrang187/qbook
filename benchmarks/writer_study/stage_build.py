"""复用 study 的编译指令和未改对象；探针只导出到新可执行文件。"""

import json
import shlex
import subprocess as sp
import sys
from pathlib import Path

b = Path(sys.argv[1]).resolve()
source = b / "study"
out = b / "probed/study"
out.mkdir(parents=True, exist_ok=True)
cmd = sp.check_output(
    ["ninja", "-t", "commands", "qbook_latency"], cwd=b, text=True
).splitlines()[-1]
link = shlex.split(cmd.split("&&")[1])
link[link.index("-o") + 1] = str(out / "study")
link.extend(["-Wl,--export-dynamic", "-ldl"])
jobs = 0
for item in json.loads((b / "compile_commands.json").read_text()):
    src = Path(item["file"])
    if "qbook_latency.dir/" not in item["command"] or not (source / src.name).is_file():
        continue
    jobs += 1
    cc = shlex.split(item["command"])
    idx = cc.index("-o") + 1
    obj = source / (src.name + ".o")
    if src.name == "ParquetWriter.cpp":
        obj = out / obj.name
        code = (source / src.name).read_text()
        for needle, change in [
            ('#include "Trial.h"', '#include "Trial.h"\n#include "stage_probe.inc"'),
            (
                "void SaveWriteTimes() {",
                "void SaveWriteTimes() {\n  qwstage::Save(span_count);",
            ),
            (
                "  const auto start = e2e::Now();",
                "  qwstage::Begin(span_count);\n  const auto start = e2e::Now();",
            ),
            (
                "  spans[span_count++] = {start, e2e::Now()};",
                "  spans[span_count++] = {start, e2e::Now()};\n  qwstage::End();",
            ),
        ]:
            assert code.count(needle) == 1
            code = code.replace(needle, change)
        (out / src.name).write_text(code)
        cc[cc.index(str(src))] = str(out / src.name)
    link[link.index(cc[idx])] = str(obj)
    if src.name == "ParquetWriter.cpp":
        cc[idx] = str(obj)
        cc[1:1] = ["-I" + str(source), "-I" + str(Path(__file__).resolve().parent)]
        sp.run(cc, cwd=b, check=True)
assert jobs == 5
sp.run(link, cwd=b, check=True)
