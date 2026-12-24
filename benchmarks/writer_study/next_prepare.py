"""在独立目录生成固定输入和环境记录。保留旧实验数据，不覆盖结果。"""

import hashlib
import json
import os
import platform
import shutil
import subprocess
from importlib.metadata import version
from pathlib import Path

import reduce
import run
from combo_audit import need, read

t = Path(os.environ["QW_SCRATCH"])
b = Path(os.environ["QW_BUILD"])
r = Path(os.environ["QW_RESULTS"])
checks = r / "checks"


def environment():
    checks.mkdir(exist_ok=True)
    cache = (b / "CMakeCache.txt").read_text().splitlines()
    data = {
        "date_utc": subprocess.check_output(["date", "-u", "-Iseconds"], text=True).strip(),
        "revision": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "platform": platform.platform(),
        "cpu": subprocess.check_output("lscpu", text=True).splitlines()[:18],
        "affinity": sorted(os.sched_getaffinity(0)),
        "hz": os.sysconf("SC_CLK_TCK"),
        "compiler": subprocess.check_output(["c++", "--version"], text=True).splitlines()[0],
        "python": platform.python_version(),
        "analysis": {
            x: version(x) for x in ["numpy", "matplotlib", "Pillow", "XlsxWriter", "openpyxl"]
        },
        "release": [
            x
            for x in cache
            if x.startswith(
                ("CMAKE_CXX_FLAGS_RELEASE:", "Arrow_DIR:", "Parquet_DIR:", "CMAKE_BUILD_TYPE:")
            )
        ],
        "workload": read(Path("benchmarks/config/E2E-baseline.yaml"))["workload"],
        "parquet_disk": True,
        "receive": "low_latency",
        "memfd": "仅探针导出。timer 及 pilot 轮为普通文件。所有组业务输出为磁盘真实 Parquet",
        "executables": {
            name: hashlib.sha256((b / name).read_bytes()).hexdigest()
            for name in ["study/study", "codec/study/study", "next/study/study"]
        },
        "loaded": [
            x.split(" (0x")[0].strip()
            for x in subprocess.check_output(["ldd", b / "next/study/study"], text=True).splitlines()
            if any(k in x for k in ["libarrow.so", "libparquet.so", "libqbook_zmq.so"])
        ],
    }
    (checks / "environment.json").write_text(json.dumps(data, ensure_ascii=False, indent=2))


def capture():
    run.out = t
    run.build = b / "codec"
    os.environ.update(QW_VARIANT="V9", QW_CODEC="fast", QW_ORDER_ROWS="5600000")
    process = reduce.process
    reduce.process = lambda d: process(d, clean=False)
    try:
        run.trial("base", kind="combo", rate=1000000, warm=2, seconds=7, guard=1, phase="capture")
    finally:
        reduce.process = process
    file = t / "base/summary.json"
    shutil.copyfile(file, checks / "base.json")
    m = read(file)
    need(
        m["send_ok"] and m["rate_ok"] and m["record_blocks"] == m["feed_blocks"] == 0,
        "本次正式采集有队满或速率不足，保留现场，请复核",
    )


def calibration():
    run.out = checks
    run.trial("sender", kind="cal", rate=1250000, warm=5, seconds=15, guard=2, phase="cal")
    need(read(checks / "sender/summary.json")["send_ok"], "发送器不能跟上")


if __name__ == "__main__":
    environment()
    calibration()
    capture()
