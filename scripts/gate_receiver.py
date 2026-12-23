"""只改变 Qbook 接收进程。接收内部计数覆盖进程全程，不能当作正式窗口的帧率。"""

import csv

from latency_analysis import check
from rx_results import counters

# libzmq 副本、Feed 等待方式、V11 空转检查间隔、V12 空轮询试读次数。
STRATEGIES = {
    "Baseline": ("original", "block", 0, 0),
    "V1": ("original", "spin", 0, 0),
    "V2": ("rx", "spin", 128, 0),
    "V3": ("rx", "spin", 128, 1),
}


def policy(name, d, rate, plan):
    """供接收子进程合并。两个原版对照使用同一库，只切换 recv 等待方式。"""
    library, feed, every, attempt = STRATEGIES[name]
    opts = dict(QV_WAIT=feed, QV_PATH="tcp")
    if library == "rx":
        opts.update(
            QZ_DIR=str(d),
            QZ_ROLE="full",
            QZ_WAIT="sub",
            QZ_SPIN_US="0",
            QZ_DELIVERY="base",
            QZ_COUNT=str(rate * sum(plan[k] for k in ("warm", "seconds", "guard"))),
            QR_EVERY=str(every),
            QR_LOG=str(d / "handoff.json"),
            QT_TRY=str(attempt),
            QT_DRAIN="0",
            QT_LOG=str(d / "tcp.json"),
        )
    return opts


def _single(path):
    with path.open(newline="") as f:
        (row,) = csv.DictReader(f)
    return row


def verify(name, d, row, tid):
    """动态库由编排器通过 /proc 核实。这里再核对实际执行策略的接收线程和计数。"""
    library, feed, every, attempt = STRATEGIES[name]
    check(row["library"] == library, "接收库与策略不符")
    row.update(feed_mode=feed, every=every, attempt=attempt, drain=0)
    if library == "original":
        return
    active = _single(d / "full-active.csv")
    counts = _single(d / "full-counts.csv")
    check(
        active["tid"] == counts["tid"] == str(tid)
        and active["role"] == "full"
        and active["wait"] == "sub"
        and active["poll"] == "1"
        and active["spin_us"] == active["early"] == "0"
        and active["delivery"] == "base"
        and int(counts["zero_polls"]) > 0,
        "接收 I/O 线程或轮询策略不符",
    )
    row.update({"sub_io_" + k: int(v) for k, v in counts.items()})
    # 复用原 V11/V12 的交接、控制命令间隔、试读及 epoll 计数交叉检查。
    counters(d, row)
    if (d / "v9.csv").exists():
        v9 = _single(d / "v9.csv")
        check(
            v9["limit"] == v9["diag"] == "0"
            and int(v9["borrowed"]) + int(v9["spill"]) == row["verified"],
            "接收缓冲策略或解码数与读回不符",
        )
