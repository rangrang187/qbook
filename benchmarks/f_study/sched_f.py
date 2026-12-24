"""只给实验副本加入线程位置对照，旁路采样以 CLOCK_MONOTONIC 的累计值保存。"""

import csv
from pathlib import Path
import shutil
import time


def apply(out: Path):
    out = Path(out).resolve()
    root = Path(__file__).resolve().parents[2]
    if out.is_relative_to(root / "src") or (out / "sched_f.h").is_symlink():
        raise ValueError("线程调度实验必须在独立构建目录内生成")
    shutil.copyfile(Path(__file__).with_name("sched_f.h"), out / "sched_f.h")
    for filename, signature, call in [
        (
            "BookThread.cpp",
            "void BookThread::Run(Metrics& metrics, std::stop_token stop, const RunControl& control) {",
            '  f_study::Configure("f-book", true);',
        ),
        (
            "WriterThread.cpp",
            "void WriterThread::Run(Metrics& metrics, std::stop_token stop, const RunControl& control) {",
            '  f_study::Configure("f-writer", false);',
        ),
        (
            "ParquetWriter.cpp",
            "  void Run() noexcept {\n    try {",
            '      f_study::Configure("f-bg", false);\n      e2e::RegisterThread("bg");',
        ),
    ]:
        target = out / filename
        content = target.read_text()
        if (
            target.is_symlink()
            or content.count(signature) != 1
            or "f_study::Configure(" in content
        ):
            raise ValueError(f"F 实验线程入口不匹配 {target}")
        target.write_text(
            '#include "sched_f.h"\n'
            + content.replace(signature, signature + "\n" + call)
        )


def monitor(pid: int, folder: Path):
    """PID 为 Qbook 服务子进程，folder 为其 cwd。累计数在正式窗口内按角色差分。"""
    folder = Path(folder)
    proc = Path(f"/proc/{pid}")
    tids = {}
    roles = ("book", "writer", "bg", "feed", "metrics")
    rows = []
    target = time.monotonic_ns()
    while True:
        try:
            # 父进程可能还在 wait 其他进程，不能让退出后的僵尸进程阻塞采样线程。
            if (proc / "stat").read_text().rsplit(")", 1)[1].split()[0] in ("Z", "X"):
                break
        except (FileNotFoundError, ProcessLookupError):
            break
        for role in roles:
            try:
                if role not in tids:
                    tids[role] = int((folder / ("tid-" + role)).read_text())
                tid = tids[role]
                task = proc / "task" / str(tid)
                start = time.monotonic_ns()
                cpu, runq, slices = map(
                    int, (task / "schedstat").read_text().split()[:3]
                )
                end = time.monotonic_ns()
                status = dict(
                    line.split(":", 1)
                    for line in (task / "status").read_text().splitlines()
                )
                migration = next(
                    (
                        line.split(":", 1)[1].strip()
                        for line in (task / "sched").read_text().splitlines()
                        if line.startswith("se.nr_migrations")
                    ),
                    "",
                )
                rows.append(
                    (
                        (start + end) // 2,
                        role,
                        tid,
                        cpu,
                        runq,
                        slices,
                        int(status["voluntary_ctxt_switches"]),
                        int(status["nonvoluntary_ctxt_switches"]),
                        migration,
                        status["Cpus_allowed_list"].strip(),
                    )
                )
            except (FileNotFoundError, ProcessLookupError):
                # 各阶段启动和 join 时间不同，已退出的线程没有新的样本。
                continue
        target = max(target + 100_000_000, time.monotonic_ns())
        time.sleep(max(0, target - time.monotonic_ns()) / 1e9)
    # 不与测量窗口内的数据写入争用磁盘。
    with (folder / "sched.csv").open("x", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            "time role tid cpu_ns runq_ns slices voluntary involuntary migrations allowed".split()
        )
        writer.writerows(rows)
