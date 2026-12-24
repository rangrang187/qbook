"""在已构建副本中串行运行 Writer 实验。大块探针输出写入 memfd，Parquet 仍走文件系统。"""

import fcntl
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

import run
from combo_audit import need

ROOT = Path(os.environ["QW_RESULTS"])
TEMP = Path(os.environ["QW_SCRATCH"])
EXE = Path(os.environ["QW_BUILD"]) / "next/study/study"
BEST = "DPF:DPBF"
OPTIONS = {"V9": "V9", "C": "DPF:KKKZ", "T": "KKZ:DPBF", "E": BEST}


def settings(name):
    # E 为同时处理两类文件；V9 原始等待单槽，不等同新机制的单槽。
    arm, k, mask, timeout = name.split("_")
    return dict(
        QN_CODEC=OPTIONS[arm], QN_K=k, QN_MASK=mask, QN_MS=timeout, QW_VARIANT="V9", QW_CODEC="fast"
    )


def trial(phase, label, rate, index, duration=(1, 4, 1), burst=0, detail=False, pilot=False):
    w, s, g = duration
    n = (w + s + g) * rate
    config = settings(label)
    ident = f"{phase}-{rate}-{index}-{label}"
    job = dict(
        name=ident,
        phase=phase,
        label=label,
        index=index,
        rate=rate,
        warm=w,
        seconds=s,
        guard=g,
        burst=burst,
        detail=detail,
        **config,
    )
    d = TEMP / "runs" / ident
    target = ROOT / "trials" / ident
    if (target / "row.json").exists():
        meta = json.loads((target / "row.json").read_text())
        trial_meta = json.loads((target / "trial.json").read_text())
        need(
            all(trial_meta[k] == v for k, v in job.items())
            and meta["binary_sha"] == hashlib.sha256(EXE.read_bytes()).hexdigest(),
            "旧轮次配置不同",
        )
        return meta
    d.parent.mkdir(exist_ok=True)
    target.parent.mkdir(exist_ok=True)
    need(not d.exists() and not target.exists(), f"先检查已有未完成轮次 {ident}")
    need(
        shutil.disk_usage(TEMP).free
        > 300 * 2**20 + n * (23 if not pilot and phase != "timer" else 84),
        "可用空间不足",
    )
    need(rate % 100 == 0 and n <= 100000000 and w >= 1 and g >= 1, "配置无效")
    run.e.BIN = EXE
    # e.run 的独立 verify 进程从编排器继承策略。
    os.environ.update(config)
    fds = []

    def env(role):
        if role == "publish":
            path = d / "production.yaml"
            data = path.read_text().replace("receive_mode: standard", "receive_mode: low_latency")
            need("receive_mode: low_latency" in data, "接收模式")
            path.write_text(data)
            if not pilot and phase != "timer":
                names = ["t2", "t10", "add", "send", "recv_orders", "recv_cancels", "recv_trades"]
                if detail:
                    names.append("detail")
                for key in names:
                    fd = os.memfd_create(key)
                    fds.append(fd)
                    (d / (key + ".bin")).symlink_to(f"/proc/{os.getpid()}/fd/{fd}")
        return dict(
            os.environ,
            **config,
            QW_KIND="combo",
            QL_BURST=str(burst),
            QL_STRIDE="0",
            QW_PAUSE_MS="-1",
            QN_TRADES=str(n // 10),
            QN_CANCELS=str(n * 35 // 100),
            QW_ORDER_ROWS=str(100000 + n * 55 // 100),
            QN_DETAIL=str(int(detail)),
        )

    with (ROOT / ".lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        print(time.strftime("%H:%M:%S", time.gmtime()), ident, "started", flush=True)
        job.update(binary_sha=hashlib.sha256(EXE.read_bytes()).hexdigest(), epoch=time.time_ns())
        try:
            run.e.run(d, dict(warm=w, seconds=s, guard=g), rate, "C", child_env=env)
            trial_file = d / "trial.json"
            trial_file.write_text(
                json.dumps(
                    dict(
                        json.loads(trial_file.read_text()),
                        **job,
                        kind="combo",
                        pause=-1,
                        stride=0,
                        receive="low_latency",
                    ),
                    indent=1,
                )
            )
            if pilot:
                return
            from next_reduce import analyze

            return analyze(d, target)
        except BaseException:
            # 失败证据若能保留，先拷贝本轮已完成的内存探针。
            for p in d.glob("*.bin"):
                if (
                    p.is_symlink()
                    and p.is_file()
                    and p.stat().st_size < shutil.disk_usage(TEMP).free - 270 * 2**20
                ):
                    copy = p.with_suffix(".partial")
                    shutil.copyfile(p, copy)
                    copy.replace(p)
            raise
        finally:
            for fd in fds:
                os.close(fd)


if __name__ == "__main__":
    if sys.argv[1] == "pilot":
        trial("pilot", "E_2_OCT_10", 100000, 2, (1, 2, 1), detail=True, pilot=True)
    else:
        from next_plan import plan

        for job in plan(sys.argv[1]):
            trial(**job)
