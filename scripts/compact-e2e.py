"""精简单个通过验证的 qbook E2E 轮次。默认只归档，显式 --clean 才删除白名单文件。"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
BASE = HERE.parent / "results/benchmarks/e2e"
analysis = runpy.run_path(str(HERE / "analyse-e2e-benchmarks.py"))
check = analysis["check"]


def validate(d, m):
    n = m["rate"] * (m["warm"] + m["seconds"] + m["guard"])
    check(m["exits"] == [0, 0], "进程失败")
    if m["mode"] != "cal":
        last = analysis["rows"](d / "metrics.csv")[-1]
        check(
            last["dropped"] == 0
            and all(last[k] == 100000 + n for k in ("feed", "decoded", "book", "added"))
            and int((d / "verified").read_text()) == 100000 + n,
            "校验数量不符",
        )
        check(m.get("tail_after_close", 0) == 0, "测量事件进入关闭尾批，保留原记录")
    for group in m.get("distributions", {}).values():
        q = group["quantiles_us"]
        check(
            len(q) == 500
            and q == sorted(q)
            and sum(group["counts"]) == m["rate"] * m["seconds"],
            "曲线点或直方图不完整",
        )


def files(d, m):
    found = []
    if m["mode"] != "A":
        found.append(d / "send.bin")
    if m["mode"] not in ("cal", "A"):
        found.append(d / "add.bin")
    if m["mode"] != "cal":
        runs = list((d / "parquet").glob("run-*"))
        check(len(runs) == 1, "Parquet 目录不唯一")
        found.append(d / "final.txt")
        parquet = [
            runs[0] / (k + ".parquet")
            for k in ("orders", "trades", "cancels", "levels", "books")
        ]
        check(
            sum(f.stat().st_size for f in parquet) == m["parquet_bytes"], "文件大小变化"
        )
        found.extend(parquet)
    for f in found:
        check(
            f.resolve() == f and f.is_file() and f.stat().st_size > 0,
            "异常路径或空文件",
        )
    return found


def write_new(path, obj):
    with path.open("x") as f:
        json.dump(obj, f, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())


def compact(directory, clean=False):
    d = directory.absolute()
    check(
        d.resolve() == d
        and d.is_relative_to(BASE.resolve())
        and BASE.resolve() == BASE,
        "仅支持项目本地 E2E 目录",
    )
    env = json.loads((d.parent / "environment.json").read_text())
    meta = json.loads((d / "trial.json").read_text())
    plan = env["plan"]
    check(
        meta["status"] == "CHECKED"
        and meta["rate"] in plan["rates"]
        and all(meta[k] == plan[k] for k in ("warm", "seconds", "guard"))
        and d.name
        in {f"{meta['rate']}-{rep+1}-{meta['mode']}" for rep in range(plan["repeat"])},
        "实验身份或验证不符",
    )
    m = analysis["analyse"](d, env["hz"], retain_curves=True)
    if m["status"] not in ("VALID", "CONTROL"):
        print(d.name, m["status"], "保留异常轮原始数据", flush=True)
        return
    validate(d, m)
    target = d / "compact.json"
    if not target.exists():
        digest = hashlib.sha256(
            json.dumps(m, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
        write_new(target, dict(trial=d.name, sha256=digest, measurement=m))
    restored = analysis["archived"](d, meta)
    check(restored == m, "无法恢复完整测量数据")
    if not clean or (d / "cleanup.json").exists():
        return
    # 在空目录中只使用精简数据重绘，防止绘图器隐式回退读取逐笔文件。
    if m["mode"] == "C":
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            write_new(
                root / "row.json", dict(phase=env["phase"], trials={d.name: restored})
            )
            subprocess.run(
                [
                    sys.executable,
                    HERE / "plot-e2e-benchmarks.py",
                    root,
                    root / "row.json",
                    "--output",
                    root / "plots",
                ],
                check=True,
            )
            image = (root / "plots" / (d.name + ".png")).read_bytes()
            check(image[:8] == b"\x89PNG\r\n\x1a\n", "重绘失败")
            with (d / "preview.png").open("xb") as f:
                f.write(image)
    selected = files(d, m)
    manifest = {str(f.relative_to(d)): f.stat().st_size for f in selected}
    write_new(d / "cleanup-plan.json", manifest)
    for f in selected:
        f.unlink()
    (d / "cleanup-plan.json").rename(d / "cleanup.json")
    print(d.name, m["status"], "released", sum(manifest.values()), "bytes", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--clean", action="store_true")
    opt = parser.parse_args()
    compact(opt.directory, opt.clean)
