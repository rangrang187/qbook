"""在独立进程加载实验库，用真实 TCP 核对 SUB 的静默、恢复和退出。

每对行情之间在独立管道收 ACK，后一对绝不充当前一对的唤醒。
请求间距只是调度目标，不能当作消息到达内部管道时的精确时序。
"""

import argparse
import csv
import ctypes as C
import errno
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import threading
import time

SUB, XPUB, SUBSCRIBE, UNSUBSCRIBE = 2, 9, 6, 7
MORE, RCVMORE, LINGER, RCVTIMEO, SNDTIMEO = 2, 13, 17, 27, 28
LAST_ENDPOINT, NODROP = 32, 69
ETERM = 156384712 + 53
I, P, B, S = C.c_int, C.c_void_p, C.c_char_p, C.c_size_t


def check(ok, why):
    if not ok:
        raise RuntimeError(why)


class Peer:
    def __init__(self, library, kind):
        self.z = C.CDLL(str(library))
        signatures = {
            "ctx_new": (P,),
            "ctx_term": (I, P),
            "ctx_shutdown": (I, P),
            "socket": (P, P, I),
            "close": (I, P),
            "bind": (I, P, B),
            "connect": (I, P, B),
            "disconnect": (I, P, B),
            "errno": (I,),
            "setsockopt": (I, P, I, P, S),
            "getsockopt": (I, P, I, P, C.POINTER(S)),
            "send": (I, P, P, S, I),
            "recv": (I, P, P, S, I),
        }
        for name, types in signatures.items():
            fn = getattr(self.z, "zmq_" + name)
            fn.restype, fn.argtypes = types[0], types[1:]
        self.ctx = self.z.zmq_ctx_new()
        check(self.ctx, "context")
        self.sock = self.z.zmq_socket(self.ctx, kind)
        check(self.sock, "socket")
        self.buf = C.create_string_buffer(512)
        for k, v in [(LINGER, 0), (RCVTIMEO, 2500), (SNDTIMEO, 2500)]:
            self.option(k, v)

    def option(self, key, n):
        value = I(n)
        check(
            not self.z.zmq_setsockopt(self.sock, key, C.byref(value), C.sizeof(value)),
            "设置选项失败",
        )

    def subscribe(self, yes=True):
        option = SUBSCRIBE if yes else UNSUBSCRIBE
        check(not self.z.zmq_setsockopt(self.sock, option, b"", 0), "订阅失败")

    def get(self, key, value):
        n = S(C.sizeof(value))
        check(
            not self.z.zmq_getsockopt(self.sock, key, C.byref(value), C.byref(n)),
            "读取选项失败",
        )
        return value.value

    def send(self, payload, flags=0):
        check(
            self.z.zmq_send(self.sock, payload, len(payload), flags) == len(payload),
            "发送失败",
        )

    def read(self):
        n = self.z.zmq_recv(self.sock, self.buf, len(self.buf), 0)
        if n < 0:
            raise RuntimeError(f"接收失败 errno={self.z.zmq_errno()}")
        return self.buf.raw[:n]

    def close(self):
        check(not self.z.zmq_close(self.sock), "关闭 socket 失败")
        check(not self.z.zmq_ctx_term(self.ctx), "关闭 context 失败")


def intervals(us):
    return [0, 2, us // 2, us - 1, us, us + 1, us * 2, 200] * 32


def ack():
    os.write(1, b"K")


def receiver(library, endpoint, budget):
    s = Peer(library, SUB)
    try:
        s.subscribe()
        check(not s.z.zmq_connect(s.sock, endpoint), "连接失败")
        check(s.read() == b"first", "未收到首条")
        ack()
        for i, _ in enumerate(intervals(budget)):
            a, b = s.read(), s.read()
            check(
                a == f"a{i}".encode() and b == f"b{i}".encode(), "静默前末帧丢失或乱序"
            )
            ack()
        for block, more in [(b"part-1", 1), (b"", 1), (b"part-3", 0), (b"after", 0)]:
            check(s.read() == block and s.get(RCVMORE, I()) == more, "多段帧边界错误")
        ack()
        s.subscribe(False)
        check(os.read(0, 1) == b"R", "未确认退订")
        s.subscribe()
        check(s.read() == b"resub", "恢复订阅后首条错误")
        ack()
        check(not s.z.zmq_disconnect(s.sock, endpoint), "主动断开失败")
        # disconnect 异步拆除管道。等 XPUB 看到断开时仍须处理 SUB 自己的命令，
        # 不能让两端互等。ZMQ_EVENTS 推进命令处理，不发送任何行情。
        deadline = time.monotonic() + 3
        while not select.select([0], [], [], 0.001)[0]:
            check(time.monotonic() < deadline, "断开未完成")
            s.get(15, I())
        check(os.read(0, 1) == b"R", "未确认断开")
        check(not s.z.zmq_connect(s.sock, endpoint), "重连失败")
        check(s.read() == b"last", "重连后静默末帧丢失")
        ack()
        # 静默保持 TCP 连接，确认没有延后的重复消息，再中断阻塞接收。
        s.option(RCVTIMEO, 50)
        check(
            s.z.zmq_recv(s.sock, s.buf, len(s.buf), 0) == -1
            and s.z.zmq_errno() == errno.EAGAIN,
            "静默超时或重复帧检查失败",
        )
        s.option(RCVTIMEO, 2500)
        result = []

        def interrupt():
            time.sleep(0.02)
            result.append(s.z.zmq_ctx_shutdown(s.ctx))

        thread = threading.Thread(target=interrupt)
        thread.start()
        rc = s.z.zmq_recv(s.sock, s.buf, len(s.buf), 0)
        code = s.z.zmq_errno()
        thread.join()
        check(
            rc == -1 and code == ETERM and result == [0],
            "关停时阻塞接收未按 ETERM 返回",
        )
        ack()
    finally:
        s.close()


def run(library, root, budget, version):
    path = root / version
    path.mkdir()
    tx = "V6" in version
    os.environ.update(QZ_DIR=str(path), QZ_ROLE="pub", QT_TX="diag" if tx else "shadow")
    p = Peer(library, XPUB)
    try:
        p.option(NODROP, 1)
        check(not p.z.zmq_bind(p.sock, b"tcp://127.0.0.1:*"), "监听失败")
        endpoint = p.get(LAST_ENDPOINT, C.create_string_buffer(256))
        us = budget if "V5" in version else 0
        env = dict(
            os.environ,
            QZ_DIR=str(path),
            QZ_ROLE="iso",
            QM_RX_US=str(us),
            QM_RX_DIAG="1",
            QM_RX_WARM="0",
            QM_RX_N="100000",
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                __file__,
                "--receive",
                str(library),
                endpoint.decode(),
                str(budget),
            ],
            env=env,
            bufsize=0,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )

        def wait():
            check(
                select.select([proc.stdout], [], [], 4)[0]
                and proc.stdout.read(1) == b"K",
                "独立管道没有收到 ACK",
            )

        try:
            check(p.read() == b"\x01", "初始订阅未就绪")
            p.send(b"first")
            wait()
            for i, gap in enumerate(intervals(budget)):
                a, b = f"a{i}".encode(), f"b{i}".encode()
                p.send(a)
                due = time.monotonic_ns() + gap * 1000
                while time.monotonic_ns() < due:
                    pass
                p.send(b)
                wait()
            for block in (b"part-1", b""):
                p.send(block, MORE)
            p.send(b"part-3")
            p.send(b"after")
            wait()
            for payload in (b"resub", b"last"):
                check(p.read() == b"\x00", "未收到退订事件")
                proc.stdin.write(b"R")
                check(p.read() == b"\x01", "重新订阅未就绪")
                p.send(payload)
                wait()
            wait()
            check(proc.wait(timeout=4) == 0, "子进程退出失败")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdin.close()
            proc.stdout.close()
        with (path / "rx.csv").open() as file:
            (raw,) = csv.DictReader(file)
        row = {k: int(v) for k, v in raw.items()}
        check(
            row["rx_us"] == us and row["recv"] == 2 * len(intervals(budget)) + 7,
            "计数错误",
        )
        check(
            row["hits"] <= row["spins"] and bool(row["spins"]) == bool(us),
            "策略未按计划启用",
        )
        check(row["signals"] <= row["activate"] and row["activate"] > 0, "没有通知回退")
        return dict(
            variant=version,
            **row,
            quiet_pairs=len(intervals(budget)),
            multipart="PASS",
            unsubscribe="PASS",
            disconnect_reconnect="PASS",
            quiet_timeout="PASS",
            ctx_shutdown="PASS",
            status="PASS",
        )
    finally:
        p.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--budget", type=int, choices=[5, 12], default=12)
    args = parser.parse_args()
    for key in tuple(os.environ):
        if key.startswith(("QT_INJECT", "QM_RX_", "QZ_")):
            os.environ.pop(key)
    library = (args.work / "mech/libzmq.so.5").resolve(strict=True)
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.work.resolve()) as tmp:
        rows = []
        for version in ("V0", "V5", "V6", "V5+V6"):
            row = run(library, Path(tmp), args.budget, version)
            with (Path(tmp) / version / "tx.csv").open() as f:
                conns = list(csv.DictReader(f))
            check(
                len(conns) == 2 and all(int(x["unsafe"]) == 0 for x in conns),
                "重连后连接状态异常",
            )
            row["connections"] = len(conns)
            row["tx_skips"] = sum(int(x["skipped"]) for x in conns)
            check(bool(row["tx_skips"]) == ("V6" in version), "发送策略异常")
            rows.append(row)
    with (args.out / "rx-boundaries.csv").open("x", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(rows)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--receive"]:
        receiver(sys.argv[2], sys.argv[3].encode(), int(sys.argv[4]))
    else:
        main()
