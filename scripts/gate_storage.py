"""保留大批慢消息的完整序列。CSV 只列极值，完整大表按列差分并做无损验证。"""

import ctypes as c
import hashlib
import json
from pathlib import Path
import numpy as np
from latency_analysis import check
from latency_compress import compress, restore, z


def packed(out, trial):
    return out / "evidence" / trial / "slow.delta.zst"


def store(out, trial, values):
    target = packed(out, trial)
    target.parent.mkdir(parents=True, exist_ok=True)
    info = dict(
        bytes=values.nbytes,
        columns=4,
        sha256=hashlib.sha256(values).hexdigest(),
        fields=["seq", "send_ns", "recv_ns", "book_ns"],
    )
    delta = np.diff(values.T, axis=1, prepend=np.uint64(0)).copy()
    buf = c.create_string_buffer(z.ZSTD_compressBound(delta.nbytes))
    n = z.ZSTD_compress(buf, len(buf), c.c_void_p(delta.ctypes.data), delta.nbytes, 1)
    check(0 < n < len(buf), "慢行情压缩失败")
    target.write_bytes(buf.raw[:n])
    target.with_suffix(".json").write_text(json.dumps(info))
    check(np.array_equal(restore(target, info), values.ravel()), "慢行情还原失败")


def compact(d, out, obj):
    row = obj["row"]
    if len(obj["slow"]) > 10000:
        values = np.asarray(obj["slow"], dtype="<u8")
        store(out, row["trial"], values)
        peaks = np.unique([(values[:, k] - values[:, 1]).argmax() for k in (2, 3)])
        obj["slow"] = values[peaks].tolist()
        row["packed_slow"] = len(values)
    if row["status"] != "ok":
        compress(d)
    # 已经通过数字核验的可再生成示例表、建簿快照文本。保留异常轮原始数据。
    (d / "example.csv").unlink(missing_ok=True)
    if row["status"] == "ok":
        (d / "final.txt").unlink(missing_ok=True)


def audit(out, row, small):
    if "packed_slow" in row:
        p = packed(out, row["trial"])
        values = restore(p, json.loads(p.with_suffix(".json").read_text())).reshape(
            -1, 4
        )
        check(len(values) == row["packed_slow"], "大表长度异常")
        _, start, recv, book = values.T
        x, t = recv - start, book - start
    else:
        x, t = np.asarray(small).T
    check(
        int((t > 1000000).sum()) == row["over1ms_n"]
        and x.max() / 1000 == row["max_us"]
        and t.max() / 1000 == row["send_book_max_us"],
        "慢消息数或最大值错误",
    )
    return (
        int(((t > 1000000) & (10 * x >= 9 * t)).sum()),
        int(((t > 1000000) & (10 * (t - x) >= 9 * t)).sum()),
    )


def archive(tmp, out):
    """审计后另存偏离目标的轮次。此步成功后才可以清理临时构建目录。"""
    import csv
    import shutil
    import path_evidence
    import path_analysis
    from transport_analysis import check

    manifest = []
    for kind in ("trials", "queue"):
        with (out / (kind + ".csv")).open() as f:
            rows = list(csv.DictReader(f))
        for row in rows:
            if row["status"] == "ok":
                continue
            root = tmp / "gate"
            if kind == "queue":
                root = root / "detail"
            source = (root / row["trial"]).resolve()
            check(
                source.is_relative_to(root.resolve())
                and (source / "verified").exists(),
                "归档目录不符",
            )
            target = (out / "evidence" / row["trial"]).resolve()
            check(target.is_relative_to((out / "evidence").resolve()), "输出路径异常")
            target.mkdir(parents=True, exist_ok=True)
            # 每个文件单独校验，避免跨盘归档时额外占用完整一轮的空间。
            for p in sorted(source.rglob("*")):
                if not p.is_file():
                    continue
                dest = target / p.relative_to(source)
                dest.parent.mkdir(parents=True, exist_ok=True)
                sha = path_analysis.digest(p)
                if not dest.exists():
                    shutil.copy2(p, dest)
                check(path_analysis.digest(dest) == sha, "归档校验失败")
                manifest.append(
                    dict(
                        file=str(dest.relative_to(out)),
                        sha256=sha,
                        bytes=p.stat().st_size,
                    )
                )
    path_analysis.table(out / "retained.csv", manifest)
    path_evidence.verify(out)


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser()
    p.add_argument("tmp", type=Path)
    p.add_argument("out", type=Path)
    args = p.parse_args()
    archive(args.tmp, args.out)
