"""python3 tests/test_path_v7.py /tmp/.../libzmq.so.5 [--all-budgets] [--csv /tmp/checks.csv]"""

import argparse
import csv
import ctypes as c
import errno
import importlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CHECK = Path(__file__).resolve().parents[1] / "scripts/check-mechanism-tx.py"
HERE = Path(__file__).resolve()
sys.path.insert(0, str(CHECK.parent))
tx = importlib.import_module(CHECK.stem)
CASES = ("silent", "partial", "zero", "pause", "exact", "cross", "slow", "reconnect")
DEFAULT_BUDGETS = (("B", 12, 32), ("C", 12, 32), ("D", 12, 32))
ALL_BUDGETS = (
    ("B", 12, 32),
    *(("C", us, 32) for us in (2, 5, 12)),
    *(("D", 12, polls) for polls in (8, 32, 128)),
)


def frame(seq):
    return b"R" + seq.to_bytes(8, "little") + b"x" * 72


def read_range(lib, endpoint, topic, first, stop):
    sub = tx.Socket(lib, tx.SUB)
    try:
        key = topic.encode()
        tx.require(
            sub.z.zmq_setsockopt(sub.sock, tx.SUBSCRIBE, key, len(key)) == 0, "设置订阅失败"
        )
        tx.require(sub.z.zmq_connect(sub.sock, endpoint.encode()) == 0, "连接失败")
        for seq in range(int(first), int(stop)):
            tx.require(sub.read() == frame(seq), f"重连阶段序号或内容异常 {seq}")
            if seq in (0, 256):
                Path(f"received-{seq}").touch()
        sub.set(tx.RCVTIMEO, 50)
        tx.require(
            sub.z.zmq_recv(sub.sock, c.create_string_buffer(256), 256, 0) < 0
            and c.get_errno() == errno.EAGAIN,
            "重连阶段重复或异常退出",
        )
    finally:
        sub.close()


def reconnect(lib):
    # 第一条连接先单独收消息，使 D 可以把它登记为唯一监视对象。
    # 新订阅者保留至结束。前者断线后，后者必须独立推进，再迎接同主题重订。
    pub = tx.Socket(lib, tx.XPUB)
    pub.set(tx.VERBOSE, 1)
    pub.set(tx.NODROP, 1)
    children = []
    retries = 0

    def attach(topic, first, stop):
        env = dict(os.environ, QZ_ROLE="iso", QT_TX="off", QP_V7="off")
        child = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(HERE),
                "--reader",
                str(lib),
                ep.value.decode(),
                topic,
                str(first),
                str(stop),
            ],
            env=env,
        )
        children.append(child)
        tx.require(pub.read() == b"\x01" + topic.encode(), "未收到预期订阅")
        return child

    try:
        tx.require(pub.z.zmq_bind(pub.sock, b"tcp://127.0.0.1:*") == 0, "绑定失败")
        ep = c.create_string_buffer(256)
        tx.require(
            pub.z.zmq_getsockopt(pub.sock, tx.ENDPOINT, ep, c.byref(tx.SIZE(256))) == 0,
            "读取端点失败",
        )
        initial = attach("R", 0, 129)
        retries += pub.send(frame(0))
        tx.wait_for(Path("received-0").exists)
        attach("", 1, 385)
        retries += sum(pub.send(frame(i)) for i in range(1, 129))
        tx.require(initial.wait(timeout=7) == 0, "旧订阅端未正常结束")
        tx.require(pub.read() == b"\x00R", "XPUB 未确认原连接断开")
        retries += sum(pub.send(frame(i)) for i in range(129, 257))
        tx.wait_for(Path("received-256").exists)
        attach("R", 257, 385)
        retries += sum(pub.send(frame(i)) for i in range(257, 385))
        tx.require(all(p.wait(timeout=7) == 0 for p in children), "重订或保留端未正常结束")
        tx.require({pub.read(), pub.read()} == {b"\x00R", b"\x00"}, "未正确收尾")
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()
        pub.close()

    with open("tx.csv") as f:
        rows = list(csv.DictReader(f))
    tx.require(len(rows) == 3 and all(int(r["writes"]) for r in rows), "连接数异常")
    tx.require(all(not int(r["unsafe"]) for r in rows), "发送状态异常")
    result = dict(
        mode="diag",
        rx_us=0,
        case="reconnect",
        subscribers=2,
        frames_per_sub="129/384/128",
        retries=retries,
    )
    for key in ("skipped", "injected", "writes", "short_writes", "zero_writes"):
        result[key] = sum(int(r[key]) for r in rows)
    result["status"] = "OK"
    with open("case.csv", "x") as f:
        writer = csv.DictWriter(f, fieldnames=list(result))
        writer.writeheader()
        writer.writerow(result)


def check(lib, folder, mode, case, wait_us=12, every=32):
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("QP_", "QT_", "QM_RX_", "QZ_"))
    }
    env.update(
        QZ_DIR=str(folder),
        QP_DIR=str(folder),
        QZ_ROLE="pub",
        QT_TX="diag",
        QZ_WAIT="both",
        QZ_SPIN_US="0",
        QP_V7=mode,
        QP_WAIT_US=str(wait_us),
        QP_EVERY=str(every),
    )
    if case in ("partial", "zero", "pause"):
        env["QT_INJECT"] = case
    cmd = (
        [str(HERE), "--reconnect", str(lib)]
        if case == "reconnect"
        else [str(CHECK), "--trial", str(lib), case, "0", "diag"]
    )
    subprocess.run([sys.executable, "-B", *cmd], cwd=folder, env=env, timeout=25, check=True)
    with (folder / "v7.csv").open() as f:
        (row,) = csv.DictReader(f)
    if row["mode"] != mode or not int(row["armed"]):
        raise RuntimeError(f"未进入被测路径 {row}")
    if (int(row["wait_us"]), int(row["every"])) != (wait_us, every):
        raise RuntimeError(f"等待参数与被测配置不符 {row}")
    if mode == "D":
        if case in ("silent", "reconnect") and not int(row["hits"]):
            raise RuntimeError(f"未自行发现后续帧 {row}")
        if not 0 < int(row["polls"]) <= int(row["turns"]) * every:
            raise RuntimeError(f"未按期回到 epoll {row}")
    elif int(row["armed"]) != int(row["hits"]) + int(row["empty"]):
        raise RuntimeError(f"未完成读空核对 {row}")
    with (folder / "case.csv").open() as f:
        (result,) = csv.DictReader(f)
    result["tx_mode"] = result.pop("mode")
    return {**result, **row}


class V7Test(unittest.TestCase):
    budgets = DEFAULT_BUDGETS

    def test_boundaries(self):
        if not os.getenv("QP_LIB"):
            self.skipTest("需要 QP_LIB 指向 V7 临时库")
        lib = Path(os.environ["QP_LIB"]).resolve(strict=True)
        rows = []
        for mode, wait_us, every in self.budgets:
            for case in CASES:
                with self.subTest(
                    mode=mode, wait_us=wait_us, every=every, case=case
                ), tempfile.TemporaryDirectory() as folder:
                    rows.append(check(lib, Path(folder), mode, case, wait_us, every))
                    print(rows[-1], flush=True)
        if os.getenv("QP_CHECK_CSV") and len(rows) == len(self.budgets) * len(CASES):
            with open(os.environ["QP_CHECK_CSV"], "x") as out:
                writer = csv.DictWriter(out, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--reader"]:
        read_range(*sys.argv[2:])
    elif sys.argv[1:2] == ["--reconnect"]:
        reconnect(sys.argv[2])
    else:
        cli = argparse.ArgumentParser(description=__doc__)
        cli.add_argument("lib", type=Path)
        cli.add_argument("--csv", type=Path)
        cli.add_argument(
            "--all-budgets",
            action="store_true",
            help="逐一检查 B、C2/C5/C12 和 D8/D32/D128，共 56 项",
        )
        args = cli.parse_args()
        if args.all_budgets:
            V7Test.budgets = ALL_BUDGETS
        os.environ["QP_LIB"] = str(args.lib.resolve(strict=True))
        if args.csv:
            os.environ["QP_CHECK_CSV"] = str(args.csv)
        unittest.main(argv=sys.argv[:1])
