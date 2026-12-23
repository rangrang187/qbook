"""固定原版 XPUB 端，串行运行四种 Qbook 接收方案，验证后仅保留轻量证据。"""

import argparse
import importlib
import json
import os
from pathlib import Path
import platform
import shutil
import time
import numpy as np

from latency_analysis import NS, check
import gate_receiver as rx
import gate_storage
import path_analysis as pa

m = importlib.import_module("run-mechanisms")
q = m.q
NAMES = tuple(rx.STRATEGIES)
# 同一轮的四个进程组合串行运行。正常工况平衡运行顺序，长测采用逆序复测。
ORDER = ("0132", "1203", "2310", "3021")
CASES = (
    ("smoke", 100000, 1, 1, 1, 1, ("0123",)),
    ("normal", 100000, 1, 1, 6, 1, ORDER),
    ("low", 1000, 1, 1, 4, 1, ORDER[:3]),
    ("burst", 100000, 100, 1, 3, 1, ORDER[1:]),
    ("burst", 100000, 1000, 1, 3, 1, ORDER[:3]),
    ("high", 1000000, 1, 1, 3, 1, ORDER[1:]),
    ("sustain", 100000, 1, 3, 30, 2, ("0231", "1320")),
)


class Monitor(q.Observer):
    def __init__(self, pub, worker):
        super().__init__("free")
        self.targets = (pub, worker)
        self.checked = set()
        self.ticks = []

    def sample(self, folder, pub, worker):
        super().sample(folder, pub, worker)
        ticks = []
        for proc, lib in zip((pub, worker), self.targets, strict=True):
            path = Path("/proc") / str(proc.pid)
            try:
                if proc.pid not in self.checked:
                    loaded = {
                        Path(x.split()[-1]).resolve()
                        for x in (path / "maps").read_text().splitlines()
                        if "/libzmq.so" in x
                    }
                    if loaded:
                        check(loaded == {lib}, f"错误的动态库 {loaded}")
                        self.checked.add(proc.pid)
                st = (path / "stat").read_text().rsplit(")", 1)[1].split()
                ticks.append(int(st[11]) + int(st[12]))
            except OSError:
                return
        self.ticks.append((time.monotonic_ns(), *ticks))

    def cpu(self, lo, hi):
        check(len(self.checked) == 2, "无法核实两个进程的库")
        window = [v for v in self.ticks if lo <= v[0] < hi]
        a, b = window[0], window[-1]
        dt = (b[0] - a[0]) / NS
        check(dt >= 0.7 * (hi - lo) / NS, "CPU 采样覆盖过短")
        sender, receiver = [100 * (b[k] - a[k]) / dt / self.hz for k in (1, 2)]
        return dict(
            sender_cpu=sender,
            receiver_cpu=receiver,
            total_cpu=sender + receiver,
            cpu_span_s=dt,
        )


def run(tmp, d, name, rate, burst, plan):
    library = rx.STRATEGIES[name][0]
    pub, sub = [tmp / k / "libzmq.so.5" for k in ("original", library)]
    monitor = Monitor(pub, sub)

    def env(role):
        out = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(
                ("QL_", "QV_", "QZ_", "QT_", "QM_", "QP_", "QR_", "LD_PRELOAD")
            )
        }
        out.update(
            QL_BURST=str(burst), QL_STRIDE="0", QV_PATH="tcp", LD_PRELOAD=str(pub)
        )
        if role == "service":
            out.update(rx.policy(name, d, rate, plan), LD_PRELOAD=str(sub))
            if d.name.startswith("queue-"):
                out["QL_STRIDE"] = "1"
        else:
            check(role == "publish", "未知角色")
        return out

    q.runner.run(d, plan, rate, "C", observer=monitor, child_env=env)
    origin = int((d / "origin").read_text())
    lo = origin + plan["warm"] * NS
    hi = lo + plan["seconds"] * NS
    z = q.analyze(d, q.CFG, record_entry=False, burst_size=burst)
    r = z["row"]
    r.update(
        trial=d.parent.name + "/" + d.name,
        variant=name,
        library=library,
        pub_sha256=q.digest(pub),
        sub_sha256=q.digest(sub),
        **plan,
    )
    r.update(monitor.cpu(lo, hi))
    r.update(q.summarize_variant(d, lo, hi, "free"))
    check(
        all(
            r[k + "_cpu"] != ""
            for k in ("feed", "sub_io", "pub", "pub_io", "book", "writer")
        ),
        "线程采样缺失",
    )
    check(not (d / "pub-active.csv").exists(), "发送端含实验策略")
    rx.verify(name, d, r, int(monitor.tasks["sub_io"].name))
    q.book_stats(z, d, rate, burst, origin, lo, hi)
    m.measure(z, d, name, 0, r["feed_mode"])
    r["after_mean_us"] = z["stats"]["market"]["mean"]
    for win in z["windows"]:
        win["trial"] = r["trial"]
    a = plan["warm"] * rate
    sl = slice(a, a + r["n"])

    def data(key, width=1):
        return m.audit.times(d, key, rate * sum(plan.values()), width)[sl]

    send, recv, end = data("send", 2)[:, 0], data("t2"), data("t10")
    for k, v in (("transport", recv - send), ("send_book", end - send)):
        st = z["stats"][k]
        if st["p9999"] is None:
            st = dict(st, p9999=float(np.max(v)) / 1000)
        pa.recheck(v, st)
    if r["phase"] == "queue":
        # try_push 返回时另一线程可能已经拿走消息。发布点只给上下界。
        begin, done, pop = data("t15"), data("t5"), data("t6")
        check(
            np.all((recv <= begin) & (begin <= done) & (begin <= pop) & (pop <= end)),
            "Feed Queue 探针顺序异常",
        )
        for label, delta in (
            ("send_push_lower", begin - send),
            ("send_push_return", done - send),
            ("recv_push_return", done - recv),
            ("send_pop", pop - send),
            ("wait_lower", np.maximum(pop - done, 0)),
            ("wait_upper", pop - begin),
        ):
            st = m.stats(delta)
            pa.recheck(delta, st)
            r.update(
                {
                    label + "_" + key + "_us": val
                    for key, val in st.items()
                    if key != "n"
                }
            )
    ix = np.unique(
        np.r_[
            np.flatnonzero(end - send > 1000000),
            (end - send).argmax(),
            (recv - send).argmax(),
        ]
    )
    z["slow"] = [
        [
            int(i) + a + 100001,
            int(send[i] - origin),
            int(recv[i] - origin),
            int(end[i] - origin),
        ]
        for i in ix
    ]
    r["status"] = r["status"].lower()
    return z


def save(tmp, out, d, z):
    r = z["row"]
    # 低速 100ms 内仅 100 条，窗口 P99.9 留空，重绘只取有足够样本的窗口。
    pa.table(d / "windows.csv", z["windows"])
    if r["rate"] >= 10000:
        pa.redraw(d, z["windows"])
    gate_storage.compact(d, out, z)
    p = d / "checked.json"
    p.write_text(json.dumps(z, allow_nan=False))
    check(json.loads(p.read_text())["row"] == r, "结果回读不符")
    if r["status"] == "ok":
        check(d.resolve().is_relative_to(tmp / "gate"), "清理目录越界")
        shutil.rmtree(d / "parquet")
        for f in d.glob("*.bin"):
            f.unlink()
    print(
        r["trial"],
        r["status"],
        *(
            round(r[k], 3)
            for k in (
                "mean_us",
                "send_book_mean_us",
                "send_book99_us",
                "send_book999_us",
                "receiver_cpu",
            )
        ),
        flush=True,
    )


def export(tmp, out):
    records = [
        json.loads(p.read_text())
        for p in sorted((tmp / "gate").glob("*/*/checked.json"))
    ]
    pa.table(out / "trials.csv", [z["row"] for z in records])
    pa.table(out / "windows.csv", [w for z in records for w in z["windows"]])
    pa.table(out / "decomposition.csv", [z["decomposition"] for z in records])
    pa.table(
        out / "rates.csv",
        [
            dict(
                trial=z["row"]["trial"],
                second=i,
                **{k: v[i] for k, v in z["counts"].items()},
            )
            for z in records
            for i in range(z["row"]["seconds"])
        ],
    )
    pa.table(
        out / "slow.csv",
        [
            dict(trial=z["row"]["trial"], seq=i, send_ns=x, recv_ns=y, book_ns=t)
            for z in records
            for i, x, y, t in z["slow"]
        ],
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("tmp", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("phases", nargs="*")
    parser.add_argument("--queue", action="store_true", help="单独打开逐条入队探针")
    args = parser.parse_args()
    tmp, out = args.tmp.resolve(), args.out.resolve()
    q.runner.BIN = tmp / "oldexe"
    out.mkdir(parents=True, exist_ok=True)
    identity = dict(
        arch=platform.machine(),
        kernel=platform.release(),
        affinity=sorted(os.sched_getaffinity(0)),
        hashes={
            p: q.digest(tmp / p)
            for p in ("oldexe", "original/libzmq.so.5", "rx/libzmq.so.5")
        },
        config=q.digest(q.ROOT / "config/config.yaml"),
        cases=CASES,
        strategies=rx.STRATEGIES,
        seed=42,
        symbols=100,
        build="Release",
        transport="loopback XPUB/SUB",
    )
    manifest = out / "experiment.json"
    text = json.dumps(identity, indent=2)
    if manifest.exists():
        check(manifest.read_text() == text, "构建或配置不符")
    else:
        manifest.write_text(text)
    if args.queue:
        check(not args.phases, "单独运行 --queue")
        records = []
        for rep, order in enumerate(("0132", "2310"), 1):
            for idx in order:
                name = NAMES[int(idx)]
                d = tmp / "gate" / "detail" / name / f"queue-full-100000-{rep}"
                d.parent.mkdir(parents=True, exist_ok=True)
                if not (d / "checked.json").exists():
                    z = run(tmp, d, name, 100000, 1, dict(warm=1, seconds=3, guard=1))
                    save(tmp, out, d, z)
                records.append(json.loads((d / "checked.json").read_text())["row"])
            pa.table(out / "queue.csv", records)
        return
    check(set(args.phases) <= {x[0] for x in CASES}, "未知阶段")
    for phase, rate, burst, w, s, g, orders in CASES:
        if args.phases and phase not in args.phases:
            continue
        for rep, order in enumerate(orders, 1):
            for idx in order:
                name = NAMES[int(idx)]
                d = tmp / "gate" / f"{name}_{burst}" / f"{phase}-full-{rate}-{rep}"
                if (d / "checked.json").exists():
                    continue
                d.parent.mkdir(parents=True, exist_ok=True)
                check(
                    shutil.disk_usage(tmp).free > 250000000 + rate * (w + s + g) * 105,
                    "剩余空间不足",
                )
                z = run(tmp, d, name, rate, burst, dict(warm=w, seconds=s, guard=g))
                save(tmp, out, d, z)
            export(tmp, out)
    export(tmp, out)


if __name__ == "__main__":
    main()
