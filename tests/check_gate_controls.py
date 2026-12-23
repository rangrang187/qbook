"""用原版 XPUB 跨进程检查 V2/V3 的控制路径。时间含 Python 和调度，不计入性能基线。"""

import argparse
import csv
import ctypes
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

import check_rx_paths as rx

HERE = Path(__file__).resolve()
check = rx.check


def confirm_library(lib):
    # 两端各自加载绝对路径并检查实际映射，排除意外预载另一套 libzmq。
    loaded = ctypes.CDLL(str(lib))
    libs = {
        Path(line.split(maxsplit=5)[5]).resolve()
        for line in Path("/proc/self/maps").read_text().splitlines()
        if "/libzmq.so" in line
    }
    check(libs == {Path(loaded._name)}, f"进程加载的 libzmq 不符 {libs}")


def publish(original, candidate, attempt):
    confirm_library(original)
    p = rx.z.Peer(original, rx.z.XPUB)
    other = rx.fresh_socket(p, rx.z.XPUB)
    try:
        # 独立 SUB 的线程没有完整服务中的 7/ 前缀，使用 iso 身份核对轮询。
        folder = Path.cwd()
        env = dict(
            os.environ,
            QZ_DIR=str(folder),
            QZ_ROLE="iso",
            QZ_WAIT="sub",
            QZ_SPIN_US="0",
            QR_EVERY="128",
            QR_LOG=str(folder / "handoff.json"),
            QT_TRY=attempt,
            QT_DRAIN="0",
            QT_LOG=str(folder / "tcp.json"),
        )
        cmd = [sys.executable, "-B", HERE, "sub", candidate, rx.bind(p), rx.bind(other)]
        with subprocess.Popen(
            cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0
        ) as proc:
            try:
                result = rx.stream(p, other, proc)
            finally:
                if proc.poll() is None:
                    proc.kill()
    finally:
        check(not p.z.zmq_close(other.sock), "关闭第二个 XPUB 失败")
        p.close()
    Path("trial.json").write_text(json.dumps(result))


def single(path):
    with path.open(newline="") as f:
        (row,) = csv.DictReader(f)
    return row


def validate(d, attempt):
    active = single(d / "iso-active.csv")
    polls = single(d / "iso-counts.csv")
    h = json.loads((d / "handoff.json").read_text())
    t = json.loads((d / "tcp.json").read_text())
    check(
        active["tid"] == polls["tid"]
        and active["wait"] == "sub"
        and active["poll"] == "1"
        and active["spin_us"] == "0"
        and t["epoll"] == int(polls["zero_polls"]) > 0
        and t["epoll_empty"] == int(polls["empty_polls"]) > 0,
        "接收 I/O 线程未按计划轮询",
    )
    check(
        h["every"] == 128
        and h["empty"]
        and h["hits"]
        and h["skipped"]
        and h["max_skipped"] == 127
        and h["fd"] >= 2,
        "交接、信箱检查或 ZMQ_FD 回退未覆盖",
    )
    check(
        t["try_budget"] == attempt
        and t["drain_budget"] == 0
        and bool(t["tries"]) == bool(attempt)
        and t["tries"] == t["hits"] + t["empty"] + t["errors"]
        and t["arms"] == t["disarms"] > 0
        and t["skipped"] > 0,
        "试读策略或多连接回退错误",
    )
    # 首帧、空闲后首帧；尾部为重连、剩余连接、阻塞、poll、FD、关停六帧。
    expected = (
        2
        + len(rx.GAPS)
        + len(rx.PARTS)
        + 2 * len(rx.LONG_FRAMES)
        + rx.REPS
        + rx.PRESSURE
        + 2 * rx.FAN
        + 6
    )
    check(int(single(d / "rx.csv")["recv"]) == expected, "收帧总数不符")
    report = json.loads((d / "trial.json").read_text())
    return dict(
        status="PASS",
        received=expected,
        idle_ms=100,
        resubscriptions=rx.REPS,
        hwm_frames=rx.PRESSURE,
        frames_per_publisher=rx.FAN,
        max_skipped=h["max_skipped"],
        fd_checks=h["fd"],
        tries=t["tries"],
        try_hits=t["hits"],
        try_errors=t["errors"],
        arms=t["arms"],
        disarms=t["disarms"],
        fallback=t["skipped"],
        **{
            k if k in ("first_both", "first_backpressure") else k + "_us": v
            for k, v in report.items()
        },
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--original", required=True, type=Path)
    parser.add_argument("--rx", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    original, candidate = (lib.resolve(strict=True) for lib in (args.original, args.rx))
    pub_sha, sub_sha = (
        hashlib.sha256(lib.read_bytes()).hexdigest() for lib in (original, candidate)
    )
    check(pub_sha != sub_sha, "需要原版和接收实验版两套库")
    env = {
        k: v
        for k, v in os.environ.items()
        if k != "LD_PRELOAD"
        and not k.startswith(("QP_", "QT_", "QR_", "QM_RX_", "QZ_", "QV_"))
    }
    with args.output.open("x", newline="") as f:
        for variant, attempt in (("V2", 0), ("V3", 1)):
            cmd = [sys.executable, "-B", HERE, "pub", original, candidate, str(attempt)]
            with tempfile.TemporaryDirectory() as tmp:
                subprocess.run(cmd, cwd=tmp, env=env, check=True, timeout=15)
                row = dict(
                    variant=variant,
                    pub_sha256=pub_sha,
                    sub_sha256=sub_sha,
                    **validate(Path(tmp), attempt),
                )
            if not f.tell():
                writer = csv.DictWriter(f, fieldnames=list(row))
                writer.writeheader()
            writer.writerow(row)
            f.flush()
            print(variant, "PASS", row["received"], flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["sub"]:
        signal.alarm(12)
        confirm_library(sys.argv[2])
        rx.receiver(sys.argv[2], sys.argv[3].encode(), sys.argv[4].encode())
    elif sys.argv[1:2] == ["pub"]:
        publish(*sys.argv[2:])
    else:
        main()
