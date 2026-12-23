"""检查部分尾批、额度和写失败，沿用 run.py 的环境。
python3 next_slots_check.py <study/study> [--integrated]，合并后的二进制需带 --integrated。
"""

import argparse
import csv
import fcntl
import hashlib
import os
import tempfile
from pathlib import Path

import check_failure
import run


def check(k, integrated):
    os.environ.update(QN_K=str(k))
    with tempfile.TemporaryDirectory() as d:
        # RLIMIT_FSIZE 同时限制诊断流。仅在注入故障时跳过 recv 时间戳大文件。
        for name in ("orders", "cancels", "trades") if integrated else ("orders",):
            (Path(d) / f"recv_{name}.bin").symlink_to("/dev/null")
        fail = check_failure.check(Path(d), "combo")
    with tempfile.TemporaryDirectory() as d:
        run.out = Path(d)
        run.trial("smoke", "combo", 100_000, 0, 1, 0, phase="probe")
        p = Path(d) / "smoke"

        def read(name):
            with open(p / (name + ".csv")) as f:
                return list(csv.DictReader(f))

        batches = read("batches")
        pending = []
        for i, (a, b, z, m) in enumerate(
            zip(read("drain"), read("posted"), read("write"), batches, strict=True)
        ):
            assert (
                int(a["start"])
                <= int(a["end"])
                <= int(b["time"])
                <= int(z["start"])
                <= int(z["end"])
                <= int(m["time"])
            )
            if i >= max(1, k):
                assert int(batches[i - max(1, k)]["time"]) <= int(a["end"])
            if i > 0:
                assert int(batches[i - 1]["time"]) <= int(z["start"])
            pending.append(
                1 + sum(int(x["time"]) > int(b["time"]) for x in batches[max(0, i - k) : i])
            )
        partial = sum(int(x["rows"]) < 1024 for x in batches)
        assert partial >= 3 and max(pending) <= max(k, 1)
        if integrated:
            for req, group in zip(read("timeout"), batches, strict=True):
                assert req["reason"] == ("full" if int(group["rows"]) == 1024 else "close")
            for name in ("orders", "trades", "cancels", "books", "levels"):

                def sizes(rows):
                    return [int(x["rows"]) for x in rows if x["file"] == name + ".parquet"]

                assert sizes(read("rowgroups")) == sizes(batches)
        return dict(
            tail_batches=partial,
            K=k,
            verified=int((p / "verified").read_text()),
            successful_batches=len(batches),
            peak_outstanding=max(pending),
            injected_error="EFBIG",
            worker_exit=fail["service_exit"],
            success_before_failure=fail["completed"],
            callbacks_before_failure=fail["callbacks"],
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("exe", type=Path)
    parser.add_argument("--integrated", action="store_true")
    args = parser.parse_args()
    exe = args.exe.resolve()
    assert exe.relative_to(exe.parents[1]) == Path("study/study")
    check_failure.BIN = exe
    run.build = exe.parents[1]
    os.environ.update(
        QW_VARIANT="V9",
        QW_CODEC="fast",
        QW_ORDER_ROWS="155000",
        QN_TRADES="10000",
        QN_CANCELS="35000",
        QN_CODEC="V9",
        QN_MASK="none",
        QN_MS="0",
        QN_DETAIL="0",
    )
    out = Path(os.environ["QW_RESULTS"])
    filename = "slots_integrated.csv" if args.integrated else "slots.csv"
    with open(out / ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        binary_sha = hashlib.sha256(exe.read_bytes()).hexdigest()
        summary = [dict(check(k, args.integrated), binary_sha=binary_sha) for k in (0, 1, 2, 4)]
        (out / "checks").mkdir(exist_ok=True)
        with open(out / "checks" / filename, "x") as f:
            w = csv.DictWriter(f, fieldnames=summary[0])
            w.writeheader()
            w.writerows(summary)


if __name__ == "__main__":
    main()
