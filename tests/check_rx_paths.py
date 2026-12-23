"""在两个隔离进程用真实 XPUB/SUB TCP 核对 V7D128、V11、V12 组合。

python3 tests/check_rx_paths.py --lib /tmp/.../libzmq.so.5 --output /tmp/controls.csv
追加 --interest 时只测 V12B4 在两种 V11 预算下保留或屏蔽 EPOLLIN 的四组对照。
追加 --pool 时只测 C128+T1 在无备用块和两个备用块下的两组对照。
每个组合单独进程、独立 context。收发之间的确认只走标准管道，禁止补发行情唤醒。
控制时间由同机单调时钟测得，包含 Python、系统调度、TCP 和 XPUB，不能当成行情延迟。
"""

import argparse
import copy
import csv
import ctypes as c
import errno
import importlib
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1] / "scripts"))
z = importlib.import_module("check-mechanism-rx")
check = z.check
now = time.monotonic_ns
DONTWAIT, FD, EVENTS, POLLIN = 1, 14, 15, 1
SNDBUF, RCVBUF, SNDHWM, RCVHWM = 11, 12, 23, 24
GAPS = [0, 1, 3, 10, 50, 200] * 16
LONG_FRAMES = (8183, 8184, 8191, 8192, 8193, 65536, 65537)
PRESSURE = 1024
FAN = 48
REPS = 5
PARTS = ((b"Q.part", 1), (b"", 1), (b"different-prefix", 0), (b"Q.end", 0))


class PollItem(c.Structure):
    _fields_ = [("socket", z.P), ("fd", z.I), ("events", c.c_short), ("revents", c.c_short)]


def frame(i, key=b"Q", size=81):
    return key + i.to_bytes(8, "little") + b"x" * (size - len(key) - 8)


def large_frame(size):
    # 9 字节长帧头叠加 8183 字节恰为 8192。跨块检查同时覆盖消息体直读。
    return b"Q" + bytes((j * 13 + j // 251 + size) % 251 for j in range(size - 1))


def topic(s, enable):
    op = z.SUBSCRIBE if enable else z.UNSUBSCRIBE
    check(s.z.zmq_setsockopt(s.sock, op, b"Q", 1) == 0, "更改订阅失败")


def fresh_socket(peer, kind):
    # 共用一个 I/O 线程，不创建第二个 context 或复用前一个 socket 的状态。
    other = copy.copy(peer)
    other.sock = peer.z.zmq_socket(peer.ctx, kind)
    check(other.sock, "创建同一 context 的第二个 socket 失败")
    for k, v in [(z.LINGER, 0), (z.RCVTIMEO, 2500), (z.SNDTIMEO, 2500)]:
        other.option(k, v)
    return other


def read(s, nonblock=True):
    rc = s.z.zmq_recv(s.sock, s.buf, len(s.buf), DONTWAIT if nonblock else 0)
    if rc == -1 and nonblock and s.z.zmq_errno() == errno.EAGAIN:
        return None
    check(0 <= rc <= len(s.buf), f"接收失败或截断 n={rc} errno={s.z.zmq_errno()}")
    return s.buf[:rc]


def take(s):
    deadline = now() + 2_500_000_000
    while now() < deadline:
        payload = read(s)
        if payload is not None:
            return payload
    raise TimeoutError("非阻塞接收只看到空队列")


def quiet(s, ms=0):
    end = now() + ms * 1_000_000
    while True:
        check(read(s) is None, "静默期间收到重复或非订阅帧")
        if now() >= end:
            return


def wait_token(s=None):
    deadline = now() + 3_000_000_000
    while not select.select([0], [], [], 0.0002)[0]:
        if s is not None:
            quiet(s)
        check(now() < deadline, "未收到发布进程确认")
    check(os.read(0, 1) == b"K", "发布进程提前退出")


def receiver(lib, endpoint, second):
    s = z.Peer(lib, z.SUB)
    s.buf = c.create_string_buffer(max(LONG_FRAMES))
    s.option(RCVHWM, 8)
    s.option(RCVBUF, 16384)
    starts = {}
    try:
        topic(s, True)
        check(s.z.zmq_connect(s.sock, endpoint) == 0, "首次连接失败")
        check(take(s) == b"Q.first", "第一帧错误")
        quiet(s)
        z.ack()
        check(take(s) == b"Q.idle", "长空闲后单帧丢失")
        for i in range(len(GAPS)):
            quiet(s)
            z.ack()
            check(take(s) == frame(i), f"空查边界 {i} 丢失或乱序")
        z.ack()
        for part, more in PARTS:
            check(take(s) == part and s.get(z.RCVMORE, z.I()) == more, "多段消息边界错误")
        for size in LONG_FRAMES:
            quiet(s)
            z.ack()
            check(take(s) == large_frame(size), f"跨解码块消息错误 {size}")
            check(take(s) == frame(size), f"跨块长帧之后的短帧错误 {size}")
        quiet(s)
        z.ack()
        for i in range(REPS):
            starts[f"unsubscribe_{i}"] = now()
            topic(s, False)
            wait_token(s)
            starts[f"resubscribe_{i}"] = now()
            topic(s, True)
            check(take(s) == frame(i, b"Q.resub"), "退订/重新订阅有误")
            quiet(s)
            z.ack()

        # 接收端先停读，等到发布端明确收到 EAGAIN，再逐条核对与恢复。
        wait_token()
        for i in range(PRESSURE):
            check(take(s) == frame(i, size=4096), f"背压恢复后消息 {i} 错误")
        quiet(s)
        z.ack()
        starts["disconnect"] = now()
        check(not s.z.zmq_disconnect(s.sock, endpoint), "断开失败")
        wait_token(s)
        starts["reconnect"] = now()
        check(not s.z.zmq_connect(s.sock, endpoint), "重连失败")
        check(take(s) == b"Q.reconnected", "重连后单帧丢失")
        quiet(s)
        z.ack()
        check(not s.z.zmq_connect(s.sock, second), "第二条连接失败")
        counter = {b"QA": 0, b"QB": 0}
        first_both = None
        for i in range(FAN * 2):
            payload = take(s)
            key = payload[:2]
            check(key in counter and payload == frame(counter[key], key), "单流顺序错误")
            counter[key] += 1
            if first_both is None and min(counter.values()) > 0:
                first_both = i + 1
        check(list(counter.values()) == [FAN, FAN], "双连接传输数量错误")
        check(first_both <= FAN, "其中一路在另一条完全排空前未获得处理机会")
        quiet(s)
        z.ack()
        check(not s.z.zmq_disconnect(s.sock, second), "第二条连接断开失败")
        wait_token(s)
        z.ack()
        check(take(s) == b"Q.remaining", "另一连接退出后数据未送达")
        quiet(s, 2)
        z.ack()

        # 测试 DONTWAIT -> 阻塞，接着切换至 zmq_poll 和边沿触发的 ZMQ_FD。
        check(read(s, False) == b"Q.block", "阻塞接收回退丢失")
        quiet(s, 2)
        poll = s.z.zmq_poll
        poll.argtypes = [c.POINTER(PollItem), z.I, c.c_long]
        poll.restype = z.I
        item = PollItem(s.sock, 0, POLLIN, 0)
        z.ack()
        check(poll(c.byref(item), 1, 2000) == 1 and item.revents & POLLIN, "轮询未唤醒")
        check(read(s) == b"Q.poll", "轮询接收失败")
        quiet(s)
        fd = s.get(FD, z.I())
        check(not (s.get(EVENTS, z.I()) & POLLIN), "初始可读状态异常")
        z.ack()
        deadline = time.monotonic() + 2
        while True:
            remaining = deadline - time.monotonic()
            check(remaining > 0 and select.select([fd], [], [], remaining)[0], "FD 未唤醒")
            if s.get(EVENTS, z.I()) & POLLIN:
                break
        check(read(s) == b"Q.fd", "FD 可读但无消息")
        quiet(s, 2)
        z.ack()

        # 显式查过 FD 的 socket 可能永久退出专用路径。换一个 socket 测热轮询关停。
        old = s
        s = fresh_socket(old, z.SUB)
        check(not old.z.zmq_close(old.sock), "旧 socket 关闭失败")
        wait_token()
        topic(s, True)
        check(not s.z.zmq_connect(s.sock, endpoint), "停机用连接失败")
        check(take(s) == b"Q.stop", "关停检查前首条丢失")
        quiet(s, 2)
        z.ack()
        shutdown = []

        def stop():
            time.sleep(0.005)
            starts["shutdown"] = now()
            shutdown.append(s.z.zmq_ctx_shutdown(s.ctx))

        th = threading.Thread(target=stop)
        th.start()
        while True:
            rc = s.z.zmq_recv(s.sock, s.buf, len(s.buf), DONTWAIT)
            code = s.z.zmq_errno()
            if rc == -1 and code == z.ETERM:
                elapsed = now() - starts["shutdown"]
                break
            check(rc == -1 and code == errno.EAGAIN, "关停时非预期返回")
        th.join()
        check(shutdown == [0], "中止 context 失败")
    finally:
        s.close()
    Path("received.json").write_text(json.dumps([starts, first_both, elapsed]))


def bind(p):
    for k, v in [(z.NODROP, 1), (SNDHWM, 16), (SNDBUF, 16384)]:
        p.option(k, v)
    check(not p.z.zmq_bind(p.sock, b"tcp://127.0.0.1:*"), "绑定失败")
    return p.get(z.LAST_ENDPOINT, c.create_string_buffer(256)).decode()


def stream(p, other, proc):
    def wait():
        check(
            select.select([proc.stdout], [], [], 4)[0] and proc.stdout.read(1) == b"K",
            "未收到接收进程确认",
        )

    def go():
        proc.stdin.write(b"K")

    ends = {}

    def event(server, subscribe, key=None):
        msg = server.read()
        stamp = now()
        check(msg == (b"\x01Q" if subscribe else b"\x00Q"), f"XPUB 订阅事件错误 {msg!r}")
        if key:
            ends[key] = stamp

    event(p, True)
    p.send(b"Q.first")
    wait()
    time.sleep(0.10)
    p.send(b"Q.idle")
    for i, gap in enumerate(GAPS):
        wait()  # 上一条已消费并空查，发送后不再补帧。
        end = now() + gap * 1000
        while now() < end:
            pass
        p.send(frame(i))
    wait()
    p.send(b"not-subscribed")
    for part, more in PARTS:
        p.send(part, z.MORE if more else 0)
    for size in LONG_FRAMES:
        wait()
        p.send(large_frame(size))
        p.send(frame(size))
    wait()
    for i in range(REPS):
        event(p, False, f"unsubscribe_{i}")
        p.send(b"Q.suppressed")
        go()
        event(p, True, f"resubscribe_{i}")
        p.send(frame(i, b"Q.resub"))
        wait()

    for i in range(PRESSURE):
        payload = frame(i, size=4096)
        rc = p.z.zmq_send(p.sock, payload, len(payload), DONTWAIT)
        if rc == -1:
            check(p.z.zmq_errno() == errno.EAGAIN, "未发生预期背压")
            break
        check(rc == len(payload), "发送被截断")
    else:
        raise RuntimeError("未触发 XPUB 背压")
    first_pressure = i
    go()
    for i in range(first_pressure, PRESSURE):
        p.send(frame(i, size=4096))
    wait()

    event(p, False, "disconnect")
    go()
    event(p, True, "reconnect")
    p.send(b"Q.reconnected")
    wait()
    event(other, True)
    for i in range(FAN):
        p.send(frame(i, b"QA"))
        other.send(frame(i, b"QB"))
    wait()
    event(other, False)
    go()
    wait()
    p.send(b"Q.remaining")
    for mode in (b"Q.block", b"Q.poll", b"Q.fd"):
        wait()
        time.sleep(0.01)
        p.send(mode)
    wait()
    event(p, False)
    go()
    event(p, True)
    p.send(b"Q.stop")
    wait()
    check(proc.wait(timeout=4) == 0, "订阅端退出失败")
    starts, first_both, elapsed = json.loads(Path("received.json").read_text())
    delays = {name: (end - starts[name]) / 1000 for name, end in ends.items()}
    delays["shutdown"] = elapsed / 1000
    check(all(v > 0 for v in delays.values()), "控制事件时序错误")
    return dict(first_backpressure=first_pressure, first_both=first_both, **delays)


def trial(lib, every, direct, drain, interest=None):
    p = z.Peer(lib, z.XPUB)
    other = fresh_socket(p, z.XPUB)
    try:
        env = dict(
            os.environ,
            QZ_ROLE="iso",
            QT_TX="off",
            QR_EVERY=str(every),
            QP_V7="off",
            QT_TRY=str(direct),
            QT_DRAIN=str(drain),
            QR_LOG=str(Path("handoff.json").resolve()),
            QT_LOG=str(Path("tcp.json").resolve()),
        )
        if interest is not None:
            env["QT_INTEREST"] = interest
        command = [sys.executable, "-B", str(HERE), "sub", lib, bind(p), bind(other)]
        with subprocess.Popen(
            command, env=env, bufsize=0, stdin=subprocess.PIPE, stdout=subprocess.PIPE
        ) as proc:
            try:
                report = stream(p, other, proc)
            finally:
                if proc.poll() is None:
                    proc.kill()
        Path("trial.json").write_text(json.dumps(report))
    finally:
        check(not p.z.zmq_close(other.sock), "关闭第二个 XPUB 失败")
        p.close()


def verify_interest(tcp, mode):
    fields = (
        "interest",
        "interest_updates",
        "interest_masked",
        "interest_polls",
        "interest_ready",
        "interest_paused",
    )
    detail = {k: tcp[k] for k in fields}
    check(all(type(v) is int and v >= 0 for v in detail.values()), "EPOLLIN 诊断计数无效")
    check(tcp["interest"] == int(mode == "on"), "EPOLLIN 关注状态不符")
    updates, masked = tcp["interest_updates"], tcp["interest_masked"]
    check(
        updates > 0 and masked <= updates and (masked > 0) == (mode == "off"),
        "EPOLLIN 登记或屏蔽未实际生效",
    )
    polls = tcp["interest_polls"]
    check(0 < polls <= tcp["tries"] <= 4 * polls, "有效轮询次数与试读预算不符")
    # 切换过程中可能仍有旧可读事件。两种模式下都不要求就绪或停读次数大于零。
    return detail


def verify_pool(folder, pool):
    # 每个接收连接有单独的解码器。统计跨连接求和，备用数量只看各自峰值。
    with (folder / "iso-active.csv").open() as f:
        (io,) = csv.DictReader(f)
    check(io["role"] == "iso" and io["name"] == "ZMQbg/IO/0", "不是受测接收 I/O 线程")
    with (folder / "v9.csv").open() as f:
        rows = [{k: int(v) for k, v in r.items()} for r in csv.DictReader(f)]
    check(len(rows) == 4, "未记录全部四个接收连接")
    for r in rows:
        check(r["limit"] == pool and r["diag"] == 0 and 0 <= r["used"] <= pool, "V9 预算错误")
        check(r["calls"] == r["allocs"] + r["reuse"] + r["hits"] > 0, "V9 取块次数不符")
    keys = ("calls", "allocs", "hits", "reuse", "fallback", "borrowed", "spill")
    counts = {f"pool_{k}": sum(r[k] for r in rows) for k in keys}
    peak = max(r["used"] for r in rows)
    check(bool(counts["pool_hits"]) == bool(peak) == bool(pool), "未实际命中 V9 备用块")
    check(counts["pool_borrowed"] > 0 and counts["pool_spill"] > 0, "缺少共享或跨块情形")
    return dict(pool=pool, pool_peak=peak, **counts)


def run(lib, folder, every, direct, drain, interest=None, pool=None):
    env = {
        key: v
        for key, v in os.environ.items()
        if not key.startswith(("QP_", "QT_", "QR_", "QM_RX_", "QZ_"))
    }
    env.update(
        QZ_DIR=str(folder),
        QP_DIR=str(folder),
        QZ_ROLE="pub",
        QT_TX="on",
        QZ_WAIT="both",
        QZ_SPIN_US="0",
        QP_V7="D",
        QP_EVERY="128",
        QM_RX_US="0",
    )
    cmd = [sys.executable, "-B", str(HERE), "pub", str(lib), str(every), str(direct), str(drain)]
    if interest is not None:
        cmd.append(interest)
    if pool is not None:
        # 仅 QZ_ROLE=iso 的接收解码器会启用 V9。XPUB 不匹配该线程条件。
        env["QP_V9"] = str(pool)
    subprocess.run(
        cmd,
        cwd=folder,
        env=env,
        timeout=15,
        check=True,
    )
    with (folder / "v7.csv").open() as f:
        (v7,) = csv.DictReader(f)
    check(v7["mode"] == "D" and v7["every"] == "128" and int(v7["armed"]) > 0, "V7D 未激活")
    rx = json.loads((folder / "handoff.json").read_text())
    tcp = json.loads((folder / "tcp.json").read_text())
    check(rx["every"] == every and (rx["empty"] > 0) == bool(every), "V11 路径未命中")
    check((rx["skipped"] > 0) == (every > 1), "信箱跳过次数与配置不符")
    check(tcp["try_budget"] == direct and tcp["drain_budget"] == drain, "V12 参数错误")
    check((tcp["tries"] > 0) == bool(direct or drain), "V12 路径未命中")
    check(rx["max_skipped"] == max(0, every - 1) and rx["fd"] >= 2, "控制检查预算或回退错误")
    check(tcp["arms"] == tcp["disarms"] and tcp["skipped"] > 0, "多连接未回退或退出不完整")
    check(tcp["hits"] + tcp["empty"] + tcp["errors"] == tcp["tries"], "TCP 试读计数不符")
    with (folder / "rx.csv").open() as f:
        (counts,) = csv.DictReader(f)
    received = int(counts["recv"])
    expected = 2 + len(GAPS) + len(PARTS) + 2 * len(LONG_FRAMES) + REPS + PRESSURE + 2 * FAN + 6
    check(received == expected, "接收总量不符")
    report = json.loads((folder / "trial.json").read_text())
    return dict(
        every=every,
        direct=direct,
        drain=drain,
        status="PASS",
        idle_ms=100,
        singles=len(GAPS),
        multipart_frames=len(PARTS),
        large_frames=len(LONG_FRAMES),
        largest_bytes=max(LONG_FRAMES),
        resubscriptions=REPS,
        hwm_frames=PRESSURE,
        frames_per_publisher=FAN,
        received=received,
        empty=rx["empty"],
        skipped=rx["skipped"],
        max_skipped=rx["max_skipped"],
        fd_checks=rx["fd"],
        tries=tcp["tries"],
        try_hits=tcp["hits"],
        try_errors=tcp["errors"],
        arms=tcp["arms"],
        disarms=tcp["disarms"],
        fallback=tcp["skipped"],
        **(verify_interest(tcp, interest) if interest is not None else {}),
        **(verify_pool(folder, pool) if pool is not None else {}),
        **{
            k + "_us" if k not in ("first_both", "first_backpressure") else k: v
            for k, v in report.items()
        },
    )


def profiles(interest):
    if interest:
        for every in (0, 128):
            for mode in ("on", "off"):
                yield every, 4, 0, mode
    else:
        for every in (0, 1, 8, 32, 128):
            for direct, drain in [(0, 0), (1, 0), (4, 0), (0, 1), (0, 4)]:
                yield every, direct, drain, None


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--lib", required=True, type=Path)
    cli.add_argument("--output", required=True, type=Path)
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--interest", action="store_true", help="仅做 EPOLLIN 注册诊断")
    mode.add_argument("--pool", action="store_true", help="仅做 C128+T1 与 V9 备用块组合核验")
    args = cli.parse_args()
    lib = args.lib.resolve(strict=True)
    cases = (
        [(128, 1, 0, None, limit) for limit in (0, 2)]
        if args.pool
        else [(*profile, None) for profile in profiles(args.interest)]
    )
    with args.output.open("x", newline="") as out:
        for every, direct, drain, interest, pool in cases:
            with tempfile.TemporaryDirectory() as folder:
                row = run(lib, Path(folder), every, direct, drain, interest, pool)
            if not out.tell():
                writer = csv.DictWriter(out, fieldnames=list(row))
                writer.writeheader()
            writer.writerow(row)
            out.flush()
            extra = f" interest={interest}" if interest else ""
            if pool is not None:
                extra = f" pool={pool}"
            print(f"V11={every} V12 try={direct} drain={drain}{extra} PASS", flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["sub"]:
        signal.alarm(12)  # 即便父进程超时或 libzmq 陷入阻塞也有独立终止上限。
        receiver(sys.argv[2], sys.argv[3].encode(), sys.argv[4].encode())
    elif sys.argv[1:2] == ["pub"]:
        trial(sys.argv[2], *map(int, sys.argv[3:6]), *sys.argv[6:])
    else:
        main()
