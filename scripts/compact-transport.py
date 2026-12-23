"""从逐条时间戳复算并核对重绘产物，只删除当前实验通过校验的可再生大文件。"""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import subprocess
import sys

from PIL import Image

from transport_analysis import check


def fingerprint(root):
    result = {}
    for glob in ("trials.csv", "windows.csv", "*.png", "*/summary.json", "*/slow.csv",
                 "*/episodes.csv", "*/example.csv"):
        for path in root.glob(glob):
            if path.suffix == ".png":
                with Image.open(path) as im:
                    im.verify()
            result[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def candidates(folder):
    for name in ("send.bin", "enter.bin", "t2.bin", "t10.bin", "add.bin", "final.txt"):
        path = folder / name
        if path.is_file():
            yield path
    for name in ("books", "levels", "orders", "cancels", "trades"):
        yield from folder.glob("parquet/run-*/" + name + ".parquet")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    root = parser.parse_args().root.resolve()
    check((root/"screen-environment.json").is_file(), "缺少筛查清单")
    before = fingerprint(root)
    check("overview.png" in before and "trials.csv" in before, "请先完成统计和绘图")
    subprocess.run([sys.executable, Path(__file__).with_name("transport_analysis.py"),
                    root, "--refresh"], check=True)
    subprocess.run([sys.executable, Path(__file__).with_name("plot-transport.py"), root], check=True)
    check(fingerprint(root) == before, "复算或重绘不一致，保留原始证据")
    targets = {}
    with (root/"trials.csv").open() as f:
        for row in csv.DictReader(f):
            d = root / row["trial"]
            check(d.parent == root and d.is_dir() and not d.is_symlink(), "路径异常")
            # 沿用 latency_compress 对订单簿更新 P99 超过 1 ms 的异常档保留规则。
            if row["status"] != "OK" or float(row["market99_us"] or 0) > 1000:
                continue
            check((d/"slow.csv").is_file(), "缺少尾部样本")
            if int(row["over100_count"]):
                check((d/"episodes.csv").is_file() and (d/"example.csv").is_file(),
                      "缺少异常时段证据")
            for path in candidates(d):
                check(path.resolve() == path and path.is_file(), "拒绝链接或非文件")
                targets[str(path.relative_to(root))] = path.stat().st_size
    with (root/"compaction.json").open("x") as f:
        json.dump(dict(sha256=before, raw_bytes=targets), f, indent=2)
    for rel in targets:
        (root/rel).unlink()
    print(f"已复算和重绘，清理 {sum(targets.values())/2**30:.3f} GiB")


if __name__ == "__main__":
    main()
