"""动态交批小样自测。使用 QW_BUILD/study 输出，在临时目录逐场景读回五个文件。"""

import csv
import json
import os
import shlex
import subprocess as sp
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import codec_service_build
import next_slots
import next_timeout

HERE = Path(__file__).resolve().parent


def build(b, tmp):
    old = b / "study"
    for key, fn in {
        "ParquetWriter.h": next_timeout.header,
        "WriterThread.cpp": next_timeout.writer,
        "ParquetWriter.cpp": lambda src: next_slots.transform(
            next_timeout.transform(codec_service_build.generate(src))
        ),
    }.items():
        (tmp / key).write_text(fn((old / key).read_text()))
    entries = json.loads((b / "compile_commands.json").read_text())
    base = next(
        c
        for c in entries
        if "qbook_latency.dir/" in c["command"] and Path(c["file"]).name == "WriterThread.cpp"
    )
    command = shlex.split(base["command"])
    flags = ["-I" + str(tmp), "-I" + str(HERE), *command[1 : command.index("-o")]]

    def compile_unit(src):
        out = tmp / (src.name + ".o")
        sp.run([command[0], *flags, "-o", out, "-c", src], cwd=b, check=True)
        return out

    with ThreadPoolExecutor(3) as pool:
        objects = list(
            pool.map(
                compile_unit,
                (
                    tmp / "ParquetWriter.cpp",
                    tmp / "WriterThread.cpp",
                    HERE / "next_timeout_check.cpp",
                ),
            )
        )
    cmd = sp.check_output(["ninja", "-t", "commands", "qbook_latency"], cwd=b, text=True)
    args = shlex.split(cmd.splitlines()[-1].split("&&")[1])
    objects.extend(obj for obj in args if obj.endswith(("OutputStreams.cpp.o", "RunDirectory.cpp.o")))
    exe = tmp / "test"
    sp.run([args[0], *objects, "-o", exe, *args[args.index("-o") + 2 :]], cwd=b, check=True)
    return exe


def rows(d, name):
    with (d / f"{name}.csv").open() as f:
        return list(csv.DictReader(f))


def trial(exe, k, kind, mask="T", ms=5, stop_ns=0):
    env = dict(
        os.environ,
        QW_KIND="combo",
        QW_ORDER_ROWS="2",
        QW_VARIANT="V9",
        QW_CODEC="fast",
        QN_K=str(k),
        QN_MASK=mask,
        QN_MS=str(ms),
        STOP_AFTER_NS=str(stop_ns),
    )
    with tempfile.TemporaryDirectory(dir=exe.parent) as directory:
        d = Path(directory)
        run = sp.run([exe, kind], env=env, cwd=d, capture_output=True, text=True, timeout=8)
        if run.returncode:
            raise RuntimeError(f"{kind} {run.stdout} {run.stderr}")
        data = list(
            zip(
                *(rows(d, name) for name in ("timeout", "drain", "posted", "write", "returned")),
                strict=True,
            )
        )
    items = []
    for batch, drain, post, write, ret in data:
        first, deadline = int(batch["first"]), int(batch["deadline"])
        start, end = int(drain["start"]), int(drain["end"])
        callback, close = int(ret["returned"]), int(ret["closing"])
        assert 0 < first <= start <= end <= int(post["time"]) <= int(write["start"])
        assert int(write["start"]) <= int(write["end"]) <= callback
        file = ret["file"][0].upper()
        assert deadline == (first + ms * 10**6 if ms and file in mask else 0)
        reason = batch["reason"]
        if reason == "timeout":
            assert 0 < deadline <= start < close
        elif reason == "close":
            assert close <= start
        else:
            assert reason == "full" and int(ret["rows"]) in (2, 1024)
        items.append((file, reason, int(ret["rows"]), callback < close))
    if kind == "edge":
        assert len(items) == 1 and items[0][1] in ("timeout", "close")
    elif kind == "busy":
        assert items[0] == ("T", "timeout", 1, True)
        assert len(items) == 5 and all(it[:3] == ("C", "full", 1024) for it in items[1:])
    else:
        expected = {
            "silent": [("T", "timeout", 1, True)],
            "off": [("T", "close", 1, False)],
            "clock": [("T", "close", 1, False)],
            "full_due": [("T", "full", 2, True)],
            "tail": [("T", "full", 2, True), ("T", "close", 1, False)],
            "only_CT": [
                ("T", "timeout", 1, True),
                ("C", "timeout", 1, True),
                ("O", "close", 1, False),
                ("B", "close", 1, False),
            ],
            "all_OCT": [
                ("T", "timeout", 1, True),
                ("C", "timeout", 1, True),
                ("O", "timeout", 1, True),
                ("B", "close", 1, False),
            ],
            "empty": [],
        }
        assert items == expected[kind], (kind, items)
    first = int(data[0][0]["first"]) if items else 0
    return dict(
        case=kind,
        k=k,
        ms=ms,
        mask=mask,
        stop_after_ns=stop_ns,
        rows=sum(it[2] for it in items),
        callbacks=len(items),
        before_close=sum(it[3] for it in items),
        triggers=" ".join(it[0] + "-" + it[1] for it in items),
        first_request_us=(int(data[0][1]["start"]) - first) / 1000 if items else "",
        first_callback_us=(int(data[0][-1]["returned"]) - first) / 1000 if items else "",
        close_us=(int(data[0][-1]["closing"]) - first) / 1000 if items else "",
        files_read=5,
        passed=1,
    )


def check(exe, output):
    records = [
        trial(exe, k, *args)
        for k in (0, 1, 2, 4)
        for args in [
            ("empty",),
            ("off", "T", 0),
            ("clock", "clock"),
            ("silent",),
            ("busy",),
            ("only_CT", "CT"),
            ("all_OCT", "OCT"),
            ("full_due",),
            ("tail", "T", 1000),
            *(("edge", "T", 5, stop) for stop in (4_800_000, 4_990_000, 5_010_000, 5_200_000)),
        ]
    ]
    output.parent.mkdir(exist_ok=True, parents=True)
    with output.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=records[0])
        writer.writeheader()
        writer.writerows(records)
    print(len(records), "passed", output)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=os.getenv("QW_SCRATCH")) as path:
        check(
            build(Path(os.environ["QW_BUILD"]), Path(path)),
            Path(os.environ["QW_RESULTS"]) / "checks/timeout.csv",
        )
