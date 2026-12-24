"""只重编有变化的实验副本。其余对象沿用同一 Release qbook_latency。"""

from pathlib import Path
import shlex, subprocess as sp, shutil, json, runpy, sys, concurrent.futures, hashlib
import sched_f, book

root = Path.cwd()
b = root / "build/f-research"
here = Path(__file__).resolve().parent
work = b / "variants"
work.mkdir(exist_ok=True)
commands = json.loads((b / "compile_commands.json").read_text())
compile_cmd = next(
    shlex.split(r["command"])
    for r in commands
    if "qbook_latency.dir/Trace" in r["command"]
)
link = shlex.split(
    sp.check_output(
        ["ninja", "-C", b, "-t", "commands", "qbook_latency"], text=True
    ).splitlines()[-1]
)[2:-2]
io_apply = runpy.run_path(str(here / "io.py"))["apply"]


def variant(v):
    if any(
        m
        not in {
            "F",
            "lookup",
            "combined",
            "dispatch",
            "both",
            "prealloc",
            "memfd",
            "combine",
        }
        for m in v.split("+")
    ):
        raise ValueError(v)
    out = work / v
    out.mkdir(exist_ok=True)
    sp.run(["python3", "benchmarks/latency/generate.py", out], check=True)
    for s in ["ParquetWriter.cpp", "detail/OutputStreams.cpp", "Orderbook.cpp"]:
        shutil.copy(root / "src" / s, out)
    sched_f.apply(out)
    for mode in v.split("+"):
        if mode in ("lookup", "combined", "dispatch"):
            book.apply(out, mode)
        elif mode != "F":
            io_apply(out, mode)
    path = out / "ParquetWriter.cpp"
    s = path.read_text()
    marker = "  Check(sink.writer->WriteTable("
    assert s.count(marker) == 1 and s.count("  e2e::BatchWritten(") == 1
    s = s.replace(
        marker,
        "  auto t0=f_cost::now(CLOCK_MONOTONIC), c0=f_cost::now(CLOCK_THREAD_CPUTIME_ID);\n"
        + marker,
    )
    s = s.replace(
        "  e2e::BatchWritten(",
        """  f_cost::save(t0,c0,rows,sink.file);
  e2e::BatchWritten(""",
    )
    path.write_text('#include "cost.h"\n' + s)
    args = link.copy()
    args[args.index("-o") + 1] = str(out / "service")
    for name in [
        "ParquetWriter",
        "Orderbook",
        "OutputStreams",
        "WriterThread",
        "BookThread",
    ]:
        p = out / (name + ".cpp")
        key = hashlib.sha256(
            p.read_bytes()
            + (here / "cost.h").read_bytes()
            + (here / "sched_f.h").read_bytes()
        ).hexdigest()
        obj = work / (key + ".o")
        if not obj.exists():
            jobs[obj] = compile_cmd[: compile_cmd.index("-o")] + [
                "-I" + str(root / "src/detail"),
                "-I" + str(here),
                "-o",
                str(obj),
                "-c",
                str(p),
            ]
        if name == "Orderbook":
            args.insert(args.index("libqbook_core.a"), str(obj))
        else:
            i = next(i for i, x in enumerate(args) if x.endswith("/" + name + ".cpp.o"))
            args[i] = str(obj)
    return args


jobs = {}
targets = [
    variant(v)
    for v in (
        sys.argv[1:]
        or [
            "F",
            "prealloc",
            "combine",
            "both",
            "memfd",
            "dispatch",
            "lookup",
            "combined",
        ]
    )
]


def run(args):
    sp.run(args, cwd=b, check=True)


with concurrent.futures.ThreadPoolExecutor(6) as pool:
    list(pool.map(run, jobs.values()))
    list(pool.map(run, targets))
