"""只对 Writer 的 TID 计数或采样。FIFO 确认计数器的实际启停时间。"""

import os, select, subprocess as sp, time, json
from pathlib import Path

PERF = ["sudo", "-n", "perf"]
EVENTS = {
    "stat": "cycles,instructions,branches,branch-misses,context-switches,task-clock",
    "cache": "mem_load_retired.l1_miss:u,mem_load_retired.l2_miss:u,mem_load_retired.l3_miss:u,cycles:u,instructions:u",
}


class Profile:
    def __init__(self, d, mode, tid):
        self.d, self.mode = d, mode
        self.times = {}
        self.paths = [d / "control", d / "ack"]
        for path in self.paths:
            os.mkfifo(path)
        self.fd = [os.open(path, os.O_RDWR | os.O_NONBLOCK) for path in self.paths]
        args = (
            [
                "record",
                "-F",
                "499",
                "-e",
                "cycles:u",
                "--call-graph",
                "dwarf,8192",
                "-o",
                "perf.data",
            ]
            if mode == "record"
            else ["stat", "-x", ";", "-e", EVENTS[mode], "-o", "perf.csv"]
        )
        cmd = (
            PERF + args + ["-t", str(tid), "-D", "-1", "--control", "fifo:control,ack"]
        )
        (d / "perf-command.json").write_text(json.dumps(cmd))
        with (d / "perf.log").open("xb") as log:
            self.p = sp.Popen(cmd, cwd=d, stdout=log, stderr=log)

    def switch(self, command):
        t = time.monotonic_ns()
        os.write(self.fd[0], (command + "\n").encode())
        if not select.select([self.fd[1]], [], [], 2)[0] or not os.read(
            self.fd[1], 64
        ).startswith(b"ack"):
            raise RuntimeError(
                "perf " + command + " 未确认 " + (self.d / "perf.log").read_text()
            )
        self.times[command] = [t, time.monotonic_ns()]

    def close(self):
        for fd in self.fd:
            os.close(fd)
        for path in self.paths:
            path.unlink()
        try:
            self.p.wait(timeout=10)
        except sp.TimeoutExpired:
            self.p.terminate()
            self.p.wait(timeout=5)
        (self.d / "perf-window.json").write_text(json.dumps(self.times))
        if self.p.returncode:
            raise RuntimeError((self.d / "perf.log").read_text())
        if self.mode == "record":
            for op, options in [
                (
                    "report",
                    [
                        "--stdio",
                        "--no-children",
                        "-g",
                        "none",
                        "--percent-limit",
                        "0.1",
                    ],
                ),
                ("script", []),
                ("script", ["-G", "-F", "time,ip,sym,dso"]),
            ]:
                target = "perf.ip" if "-G" in options else "perf." + op
                with (self.d / target).open("xb") as out, (self.d / "perf.log").open(
                    "ab"
                ) as err:
                    sp.run(
                        PERF + [op, "-i", "perf.data"] + options,
                        cwd=self.d,
                        stdout=out,
                        stderr=err,
                        check=True,
                        timeout=90,
                    )


# perf script 每段为一个样本，第一帧为叶。按样本数计算占比，另存原始 report 的周期权重。
def collapse(d):
    import re
    from collections import Counter

    lines = (d / "perf.script").read_text(errors="replace").splitlines()
    # DWARF 展开失败时保留真实 IP 的库名和叶函数。对齐原始采样时间，不拼接猜测的父帧。
    missing = 0
    if (d / "perf.ip").exists():
        raw = (d / "perf.ip").read_text(errors="replace").splitlines()
        headers = [i for i, line in enumerate(lines) if " cycles:u:" in line]
        if len(headers) != len(raw):
            raise ValueError("Perf IP 与栈数不匹配")
        for i, record in zip(headers, raw):
            when, leaf = record.split(":", 1)
            if when.strip() + ":" not in lines[i]:
                raise ValueError("Perf IP 与栈的时间不匹配")
            if not lines[i + 1].strip():
                missing += 1
                lines[i + 1] = leaf
    stacks = Counter()
    leaves = Counter()
    modules = Counter()
    categories = Counter()
    current = []

    def finish():
        if not current:
            return
        leaf, mod = current[0]
        fn = ";".join(k for k, v in current)
        leaves[leaf] += 1
        modules[mod] += 1
        if "::Flush(" in fn:
            categories["flush"] += 1
        if any("libzstd" in v for k, v in current):
            categories["zstd_stack"] += 1
        if "libzstd" in mod:
            categories["zstd_leaf"] += 1
        if "::WriteTable" in fn:
            categories["write_table"] += 1
        if "WriterThread::Run" in fn:
            categories["writer_run"] += 1
        if re.search(r"(memcpy|memmove|memset)", leaf):
            categories["copy_leaf"] += 1
        if re.search(
            r"(malloc|calloc|realloc|free|je_|mi_|operator new|operator delete)", leaf
        ):
            categories["allocator_leaf"] += 1
        if re.search(r"(^|::|_)write(v|64)?($|@)", leaf):
            categories["write_sys_leaf"] += 1
        if "Reserve(" in fn:
            categories["reserve"] += 1
        if "::Add(" in fn and "::Flush(" not in fn:
            categories["add_without_flush"] += 1
        # 保留完整符号。未解析符号按共享库标记，不猜测具体函数。
        stack = ";".join(k.replace(";", ",") for k, v in reversed(current))
        stacks[stack] += 1
        current.clear()

    for text in lines:
        if " cycles:u:" in text:
            finish()
            continue
        if not text.strip():
            finish()
            continue
        frame = re.match(r"^\s+[0-9a-f]+ (.*) \((.*)\)\s*$", text)
        if not frame:
            continue
        name, lib = frame.groups()
        name = re.sub(r"\+0x[0-9a-f]+$", "", name)
        lib = Path(lib).name
        if name == "[unknown]":
            name = lib + " [unknown]"
        current.append((name, lib))
    finish()
    total = sum(stacks.values())
    if not total:
        raise ValueError("无可用调用栈")
    if (d / "perf.ip").exists() and total != len(raw):
        raise ValueError("Perf 样本统计不完整")
    report = (d / "perf.report").read_text()
    lost = re.search(r"Total Lost Samples:\s+(\d+)", report)
    result = dict(
        samples=total,
        ip_only=missing,
        lost=int(lost.group(1)) if lost else None,
        inclusive_and_leaf=categories,
        leaf_symbols=leaves,
        leaf_modules=modules,
    )
    (d / "hotspots.json").write_text(json.dumps(result, indent=1))
    (d / "stacks.folded").write_text(
        "".join(f"{name} {count}\n" for name, count in stacks.most_common())
    )
    return result
