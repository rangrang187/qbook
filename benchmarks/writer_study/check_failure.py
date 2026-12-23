"""后台写错误验收。在实验环境运行 flock "$QW_RESULTS/.lock" python3 benchmarks/writer_study/check_failure.py。"""

import csv
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ["QW_BUILD"]).resolve() / "study/study"
RESULTS = Path(os.environ["QW_RESULTS"]).resolve()
ARGS = ("20000", "0", "1", "0", "C")


def ignore_sigxfsz():
    # 只让服务进程从 write 收到 EFBIG，保留发布端、父进程的原有限制。
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)


def wait_for(path, *children):
    limit = time.monotonic() + 10
    while not path.exists():
        if time.monotonic() >= limit or any(p.poll() is not None for p in children):
            raise RuntimeError(f"未等到 {path.name}")
        time.sleep(0.002)


def rows(path):
    with path.open() as stream:
        return list(csv.DictReader(stream))


def check(d, kind):
    config = (ROOT / "config/config.yaml").read_text()
    (d / "production.yaml").write_text(
        config.replace("receive_mode: standard", "receive_mode: low_latency")
    )
    env = dict(os.environ, QW_KIND=kind, QL_STRIDE="0", QW_PAUSE_MS="-1", QL_BURST="0")
    children = []

    def start(role, **kw):
        with (d / (role + ".log")).open("xb") as log:
            child = subprocess.Popen(
                [BIN, role, *ARGS],
                cwd=d,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                **kw,
            )
        children.append(child)
        return child

    try:
        pub = start("publish")
        wait_for(d / "endpoint", pub)
        worker = start("service", preexec_fn=ignore_sigxfsz)
        wait_for(d / "initialized", pub, worker)
        (order,) = d.glob("parquet/*/orders.parquet")
        initial = order.stat().st_size
        cap = initial + 65536
        # 初态完成后再限制每个文件。初态 orders 已远大于 1 秒样本的观测输出。
        resource.prlimit(worker.pid, resource.RLIMIT_FSIZE, (cap, cap))
        status = worker.wait(timeout=10)
    finally:
        # 故障时发布端仍在等待服务的 received 信号，不能把它误当作服务卡住。
        for p in reversed(children):
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()

    log = (d / "service.log").read_text()
    errors = [line for line in log.splitlines() if "service_failed" in line]
    if not (
        status == 1
        and len(errors) == 1
        and "service_failed stage=writer" in errors[0]
        and "orders.parquet / WriteTable" in errors[0]
        and "service_stopped" not in log
        and "已排空并正常关闭" not in log
        and order.stat().st_size == cap
    ):
        raise RuntimeError(log)
    bg = int((d / "bg-tid").read_text())
    writer = int((d / "tid-writer").read_text())
    (service,) = rows(d / "service.csv")
    joined = [
        int(service[name])
        for name in (
            "stop",
            "feed_join",
            "book_join",
            "writer_join",
            "metrics_join",
            "returned",
        )
    ]
    writes = rows(d / "write.csv")
    batches = rows(d / "batches.csv")
    if not (
        bg != writer
        and 0 < joined[0]
        and joined == sorted(joined)
        and service["close_start"] == service["close_end"] == "0"
        and 0 < len(writes) == len(batches)
        and all(int(x["end"]) <= int(y["time"]) for x, y in zip(writes, batches))
    ):
        raise RuntimeError(f"{kind} 异常退出时序或完成回调不符")
    return dict(
        kind=kind,
        service_exit=status,
        error=errors[0],
        args=ARGS,
        initial_bytes=initial,
        limit_bytes=cap,
        orders_bytes=order.stat().st_size,
        writer_tid=writer,
        bg_tid=bg,
        service=service,
        completed=len(writes),
        callbacks=len(batches),
    )


if __name__ == "__main__":
    records = []
    for mode in ("async", "handoff"):
        with tempfile.TemporaryDirectory(prefix="qw-failure-") as tmp:
            records.append(check(Path(tmp), mode))
    with tempfile.NamedTemporaryFile(
        mode="w", dir=RESULTS, prefix="failure-", suffix=".json", delete=False
    ) as f:
        json.dump(records, f, indent=2, ensure_ascii=False)
        print(f.name)
    print(json.dumps(records, ensure_ascii=False))
