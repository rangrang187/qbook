"""分段探针的无损归档。沿用 latency_compress 的列差分和 SHA-256 读回格式。"""

import argparse
import ctypes as c
import hashlib
import json
from pathlib import Path

import numpy as np

from latency_compress import restore, z
from latency_analysis import check


def pack_trace(path):
    data = np.fromfile(path, dtype="<u8")
    check(
        not path.is_symlink() and data.nbytes == path.stat().st_size and len(data) % 6 == 0,
        "原始分段文件布局错误",
    )
    packed = path.with_suffix(".delta.zst")
    meta = path.with_suffix(".delta.json")
    info = dict(bytes=data.nbytes, columns=6, sha256=hashlib.sha256(data).hexdigest())
    if not packed.exists():
        columns = np.diff(data.reshape(-1, 6).T, axis=1, prepend=np.uint64(0)).copy()
        dest = c.create_string_buffer(z.ZSTD_compressBound(columns.nbytes))
        n = z.ZSTD_compress(dest, len(dest), c.c_void_p(columns.ctypes.data), columns.nbytes, 1)
        check(0 < n < len(dest), "分段数据压缩失败")
        with packed.open("xb") as f:
            f.write(dest[:n])
    if not meta.exists():
        with meta.open("x") as f:
            json.dump(info, f)
    check(
        json.loads(meta.read_text()) == info and np.array_equal(restore(packed, info), data),
        "分段数据还原不符",
    )
    path.unlink()


def verify(target, convert=False):
    entries = []
    for d in sorted(target.glob("evidence/*/*/verified")):
        trial = d.parent
        if convert:
            for p in trial.glob("trace-*.bin"):
                pack_trace(p)
        for p in sorted(trial.glob("*.delta.json")):
            meta = json.loads(p.read_text())
            binary = p.with_suffix(".zst")
            arr = restore(binary, meta)
            check(arr.nbytes == meta["bytes"], "长度错误")
            entries.append(
                dict(
                    trial=str(trial.relative_to(target / "evidence")),
                    file=binary.name,
                    original_bytes=arr.nbytes,
                    bytes=binary.stat().st_size,
                    raw_sha256=meta["sha256"],
                )
            )
            del arr
    if entries:
        import csv

        with (target / "evidence-checks.csv").open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(entries[0]))
            writer.writeheader()
            writer.writerows(entries)
    print("无损解压复核", len(entries), "份数组")


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("out", type=Path)
    args.add_argument("--compress-trace", action="store_true")
    a = args.parse_args()
    verify(a.out, a.compress_trace)
