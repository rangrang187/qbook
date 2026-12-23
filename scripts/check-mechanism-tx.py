"""跨进程检查 XPUB 可写登记。控制通过进程和文件完成，不往网络追加保护消息。"""

import argparse
import csv
import ctypes as c
import errno
import os
from pathlib import Path
import subprocess
import sys
import time

# C 接口直接加载与实验一致的固定库，常量对应 third_party/libzmq/include/zmq.h。
SUB, XPUB, SUBSCRIBE, LINGER, SNDBUF, RCVBUF = 2, 9, 6, 17, 11, 12
SNDHWM, RCVHWM, RCVTIMEO, SNDTIMEO = 23, 24, 27, 28
ENDPOINT, VERBOSE, NODROP = 32, 40, 69
PTR, INT, SIZE = c.c_void_p, c.c_int, c.c_size_t


def require(ok, why):
    if not ok:
        raise RuntimeError(why)


def wait_for(test):
    until = time.monotonic() + 6
    while not test():
        require(time.monotonic() < until, "等待控制信号超时")
        time.sleep(0.0002)


class Socket:
    def __init__(self, path, kind):
        z = self.z = c.CDLL(str(path), use_errno=True)
        for name, args, ret in [
            ("ctx_new", [], PTR),
            ("socket", [PTR, INT], PTR),
            ("close", [PTR], INT),
            ("ctx_term", [PTR], INT),
            ("bind", [PTR, c.c_char_p], INT),
            ("connect", [PTR, c.c_char_p], INT),
            ("setsockopt", [PTR, INT, PTR, SIZE], INT),
            ("getsockopt", [PTR, INT, PTR, c.POINTER(SIZE)], INT),
            ("send", [PTR, PTR, SIZE, INT], INT),
            ("recv", [PTR, PTR, SIZE, INT], INT),
        ]:
            fn = getattr(z, "zmq_" + name)
            fn.argtypes = args
            fn.restype = ret
        self.ctx = z.zmq_ctx_new()
        self.sock = z.zmq_socket(self.ctx, kind)
        require(self.sock, "创建套接字失败")
        for key, value in [(LINGER, 0), (RCVTIMEO, 5000), (SNDTIMEO, 5000)]:
            self.set(key, value)

    def set(self, key, value):
        require(
            self.z.zmq_setsockopt(self.sock, key, c.byref(INT(value)), c.sizeof(INT))
            == 0,
            "设置选项失败",
        )

    def close(self):
        require(
            self.z.zmq_close(self.sock) == 0 and self.z.zmq_ctx_term(self.ctx) == 0,
            "关闭失败",
        )

    def read(self):
        buf = c.create_string_buffer(16384)
        n = self.z.zmq_recv(self.sock, buf, len(buf), 0)
        require(0 <= n <= len(buf), "未按期收到完整消息")
        return buf.raw[:n]

    def send(self, data):
        # 慢订阅实验不丢帧，严格重发未被 XPUB 接纳的一条。
        failures = 0
        until = time.monotonic() + 6
        while self.z.zmq_send(self.sock, data, len(data), 1) != len(data):
            require(
                c.get_errno() == errno.EAGAIN and time.monotonic() < until,
                "发送超时或失败",
            )
            failures += 1
            time.sleep(0.0001)
        return failures


def sequence(case):
    yield b"W" * 80
    if case == "slow":
        for seq in range(16000):
            yield seq.to_bytes(8, "little") + b"F" * 73
    else:
        yield b"M" * {"exact": 8183, "cross": 8184}.get(case, 81)
        if case == "pause":
            yield b"L" * 79


def subscribe(lib, case, endpoint, idx):
    s = Socket(lib, SUB)
    if case == "slow":
        s.set(RCVHWM, 16)
        s.set(RCVBUF, 16384)
    require(s.z.zmq_setsockopt(s.sock, SUBSCRIBE, b"", 0) == 0, "设置订阅失败")
    require(s.z.zmq_connect(s.sock, endpoint.encode()) == 0, "连接失败")
    for i, msg in enumerate(sequence(case)):
        require(s.read() == msg, f"序号或内容错误 {idx} {i}")
        if not i:
            Path("ready").touch()
            if case == "slow" and idx == "1":
                time.sleep(0.25)
    Path("received").touch()
    # 额外检查重复消息，发布端仍在线，禁止用关闭触发交付。
    s.set(RCVTIMEO, 50)
    require(
        s.z.zmq_recv(s.sock, c.create_string_buffer(16384), 16384, 0) < 0
        and c.get_errno() == errno.EAGAIN,
        "重复或异常退出",
    )
    s.close()


def test(lib, case, budget, mode):
    n = 2 if case == "slow" else 1
    s = Socket(lib, XPUB)
    s.set(VERBOSE, 1)
    s.set(NODROP, 1)
    if case == "slow":
        s.set(SNDHWM, 32)
        s.set(SNDBUF, 16384)
    require(s.z.zmq_bind(s.sock, b"tcp://127.0.0.1:*") == 0, "绑定失败")
    ep = c.create_string_buffer(256)
    require(
        s.z.zmq_getsockopt(s.sock, ENDPOINT, ep, c.byref(SIZE(256))) == 0, "端点失败"
    )
    subs = []
    try:
        for i in range(n):
            folder = Path(str(i)).resolve()
            folder.mkdir()
            env = dict(
                os.environ,
                QZ_ROLE="full",
                QZ_DIR=str(folder),
                QT_TX="off",
                QM_RX_US=str(budget),
                QM_RX_DIAG="1",
            )
            subs.append(
                subprocess.Popen(
                    [
                        sys.executable,
                        __file__,
                        "--sub",
                        str(lib),
                        case,
                        ep.value.decode(),
                        str(i),
                    ],
                    env=env,
                    cwd=folder,
                )
            )
        for _ in subs:
            require(s.read() == b"\x01", "XPUB 订阅未就绪")
        retries = 0
        for j, msg in enumerate(sequence(case)):
            retries += s.send(msg)
            if j == 0:
                wait_for(
                    lambda: all((Path(str(i)) / "ready").exists() for i in range(n))
                )
                time.sleep(0.025)
            if j == 1 and case == "pause":
                wait_for(Path("tx-ready").exists)
            if j == 2 and case == "pause":
                Path("tx-go").touch()
        wait_for(lambda: all((Path(str(i)) / "received").exists() for i in range(n)))
        require(all(p.wait(timeout=7) == 0 for p in subs), "读回失败")
    finally:
        for p in subs:
            if p.poll() is None:
                p.kill()
                p.wait()
        s.close()
    with open("tx.csv") as f:
        rows = list(csv.DictReader(f))
    require(len(rows) == n, "连接数不符")
    for idx in range(n):
        with (Path(str(idx)) / "rx.csv").open() as f:
            (rx,) = csv.DictReader(f)
        require(
            int(rx["recv"]) == j + 1 and int(rx["rx_us"]) == int(budget),
            "SUB 接收计数或配置异常",
        )

    def count(k):
        return sum(int(r[k]) for r in rows)

    require(not count("unsafe") and not count("inject_timeout"), "可写条件失效")
    if case in ("partial", "zero", "pause"):
        require(count("injected") == 1, "未命中注入点")
    if case == "partial":
        require(count("short_writes") > 0, "部分写未发生")
    if case == "zero":
        require(count("zero_writes") > 0, "未出现0字节写")
    if case == "slow":
        require(retries > 0, "未触发背压")
    if mode == "diag":
        require(all(int(row["skipped"]) > 0 for row in rows), "发送优化未生效")
        if case in ("partial", "zero", "exact", "cross"):
            require(
                count("skipped") <= 1 and count("writes") >= 3, "最后一帧未走补登记路径"
            )
        if case in ("pause", "silent"):
            require(count("skipped") >= 1 + int(case == "pause"), "发送恢复路径未命中")
    else:
        for r in rows:
            pending = int(r["candidates"]) - int(r["refills"]) - int(r["empty_after"])
            require(0 <= pending <= 1, "候选后续回调核对失败")
    with open("case.csv", "x") as f:
        result = dict(
            mode=mode,
            rx_us=budget,
            case=case,
            subscribers=n,
            frames_per_sub=j + 1,
            retries=retries,
            skipped=count("skipped"),
            injected=count("injected"),
            writes=count("writes"),
            short_writes=count("short_writes"),
            zero_writes=count("zero_writes"),
            status="OK",
        )
        out = csv.DictWriter(f, fieldnames=list(result))
        out.writeheader()
        out.writerow(result)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("work", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--budget", type=int, choices=[5, 12], required=True)
    a = p.parse_args()
    import tempfile

    root = Path(tempfile.mkdtemp(dir=a.work.resolve(), prefix="tx-boundaries-"))
    lib = a.work.resolve() / "mech/libzmq.so.5"
    rows = []
    for mode, budget in [("shadow", 0), ("diag", 0), ("diag", a.budget)]:
        for case in ["silent", "exact", "cross", "slow"] + (
            ["partial", "zero", "pause"] if mode == "diag" else []
        ):
            folder = root / f"{mode}-{budget}-{case}"
            folder.mkdir()
            env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("QT_", "QM_RX_", "QZ_"))
            }
            env.update(QZ_DIR=str(folder), QZ_ROLE="pub", QT_TX=mode)
            if case in ("partial", "zero", "pause"):
                env["QT_INJECT"] = case
            subprocess.run(
                [
                    sys.executable,
                    __file__,
                    "--trial",
                    str(lib),
                    case,
                    str(budget),
                    mode,
                ],
                check=True,
                cwd=folder,
                env=env,
                timeout=25,
            )
            with (folder / "case.csv").open() as f:
                rows.extend(csv.DictReader(f))
            print(rows[-1], flush=True)
    with (a.output / "tx-boundaries.csv").open("x") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--sub"]:
        subscribe(*sys.argv[2:])
    elif sys.argv[1:2] == ["--trial"]:
        test(*sys.argv[2:])
    else:
        main()
