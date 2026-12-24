"""按轮次执行真实服务，每轮独占 CPU 实验时段。使用仓库 E2E 校验程序。"""

import fcntl, os, sys, importlib.util, json, shutil, time
from pathlib import Path

root = Path(__file__).resolve().parents[2]
build = Path(os.environ["QW_BUILD"])
out = Path(os.environ["QW_RESULTS"])
spec = importlib.util.spec_from_file_location(
    "runner", root / "scripts/run-e2e-benchmarks.py"
)
e = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e)
# 历史对照独立选择 Writer 策略，不能叠加正式配置中的后台线程和计时。
e.PRODUCTION = Path(__file__).with_name("baseline.yaml")
e.BIN = build / "study/study"
sample = e.sample


def observe(d, p, w):
    r = sample(d, p, w)
    if r:
        r["bg_ticks"] = 0
        if (d / "bg-tid").exists():
            tid = (d / "bg-tid").read_text().strip()
            if tid:
                r["bg_ticks"] = e.proc(Path("/proc") / str(w.pid) / "task" / tid)[0]
    return r


e.sample = observe


def trial(
    name,
    kind="base",
    rate=100000,
    warm=1,
    seconds=4,
    guard=1,
    pause=-1,
    burst=0,
    stride=0,
    receive="low_latency",
    phase="screen",
):
    d = out / name
    lock = open(out / ".lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    # 长测的大体积探针文件只在进程结束后输出；Parquet 始终走真实文件路径。
    ram_trace = phase == "final" and rate >= 500000 and not stride and kind != "stock"
    fds = []
    if shutil.disk_usage(out).free < 320 * 2**20 + (
        (warm + seconds + guard) * rate
    ) * ((30 if ram_trace else 74) + 100 * stride):
        raise RuntimeError("预留磁盘不足")

    def env(role):
        if role == "publish":
            if ram_trace:
                for file in ["send", "t2", "t10", "add"]:
                    fd = os.memfd_create(file)
                    fds.append(fd)
                    (d / (file + ".bin")).symlink_to(
                        "/proc/%d/fd/%d" % (os.getpid(), fd)
                    )
            y = d / "production.yaml"
            y.write_text(
                y.read_text().replace(
                    "receive_mode: standard", "receive_mode: " + receive
                )
            )
        return dict(
            os.environ,
            QW_KIND=kind,
            QL_BURST=str(burst),
            QL_STRIDE=str(stride),
            QW_PAUSE_MS=str(pause),
            QW_TRIGGER=str(100000 + rate * (warm + 1)),
        )

    print(time.strftime("%H:%M:%S"), name, flush=True)
    mode = "C"
    if kind == "cal":
        mode = "cal"
    if kind == "stock":
        mode = "A"
        e.BIN = build / "qbook_e2e_bench"
    else:
        e.BIN = build / "study/study"
    conf = dict(
        kind=kind,
        burst=burst,
        pause=pause,
        stride=stride,
        receive=receive,
        phase=phase,
        ram_trace=ram_trace,
    )
    try:
        e.run(
            d, dict(warm=warm, seconds=seconds, guard=guard), rate, mode, child_env=env
        )
    finally:
        if (d / "trial.json").exists():
            m = json.loads((d / "trial.json").read_text())
            (d / "trial.json").write_text(json.dumps(dict(m, **conf), indent=2))
    if mode != "cal":
        assert int((d / "verified").read_text()) == 100000 + rate * (
            warm + seconds + guard
        )
        assert ("receive_mode=" + receive) in (d / "service.log").read_text()
    if phase not in ("probe", "causal"):
        from reduce import process

        process(d)
    for fd in fds:
        os.close(fd)
    lock.close()


if __name__ == "__main__":
    from plans import plan

    plan(trial, sys.argv)
