"""串行运行 Writer 阶段探针对照。可指定轮名，默认跑基线、短测和其余五轮。"""

import argparse
import gzip
import os
from contextlib import contextmanager
from pathlib import Path

import combo_audit

ORDER = ("base-1", "smoke", "probe-1", "probe-2", "base-2", "base-3", "probe-3")


@contextmanager
def keep_page_sample(name):
    # trial 完成全量读回后才调用 process。趁它清理 Parquet 前保留一个硬链接。
    if name != "probe-1":
        yield
        return

    import reduce

    process = reduce.process

    def preserve(d, *args, **kwargs):
        orders, = (d / "parquet").glob("*/orders.parquet")
        os.link(orders, d.parent / "probe-1-sample.parquet")
        return process(d, *args, **kwargs)

    reduce.process = preserve
    try:
        yield
    finally:
        reduce.process = process


def execute(root, name, check_only):
    # 两种二进制均启用相同的 combo 路径，区别仅为分阶段计时。
    probe = not name.startswith("base-")
    if name == "smoke":
        phase, rate, timing = "stage-smoke", 100_000, (1, 2, 1)
    else:
        phase, rate, timing = "stages", 1_250_000, (5, 15, 2)

    d = root / name
    if not check_only:
        import run

        if d.exists():
            raise FileExistsError(f"保留已有轮次 {d}，可用 --check 复核")
        build = Path(os.environ["QW_BUILD"])
        run.build = build / "probed" if probe else build
        warm, seconds, guard = timing
        with keep_page_sample(name):
            run.trial(name, kind="combo", rate=rate, warm=warm, seconds=seconds,
                      guard=guard, phase=phase)

    # 复用独立的逐窗、指标、五类文件、批次回调和资源校验。未达速也保留。
    combo_audit.TIMING[phase] = timing
    result, audit = combo_audit.inspect(d, phase, rate, "combo")
    raw = d / "stages_raw.csv"
    compressed = d / "stages_raw.csv.gz"
    if raw.exists() + compressed.exists() != int(probe):
        raise ValueError(f"{name} 探针输出与实验分组不符或同时存在两个版本")
    if probe:
        with (gzip.open(compressed, "rt") if compressed.exists() else raw.open()) as f:
            if not f.readline() or not f.readline().strip():
                raise ValueError(f"{name} 探针未生成数据行")
    print(name, "verified", result["verified"], "send_ok", audit["send_ok"],
          "rate_ok", audit["rate_ok"], "off_seconds", audit["off_seconds"], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", metavar="NAME", nargs="*", help="、".join(ORDER))
    parser.add_argument("--check", action="store_true", help="仅复核已有轮次")
    args = parser.parse_args()
    names = args.names or ORDER
    if set(names) - set(ORDER) or len(set(names)) != len(names):
        parser.error("轮次名无效或重复")
    if not __debug__:
        parser.error("校验依赖 Python assert，请关闭 -O")
    root = Path(os.environ["QW_RESULTS"])
    if not args.check:
        root.mkdir(parents=True, exist_ok=True)
    for name in names:
        execute(root, name, args.check)


if __name__ == "__main__":
    main()
