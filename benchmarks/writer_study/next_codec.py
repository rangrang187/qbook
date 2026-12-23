"""依次运行 build/screen/confirm/stats/plot。用 QW_SCRATCH/base 放 V9 采集
（100 万/秒，2+7+1 秒），同源历史保留样本路径见 sources。输出到 QW_RESULTS/codec。
重绘只需 plot、replay_summary.csv 和 QW_FONT 指向中文字体。
"""

import csv
import hashlib
import os
import subprocess
import sys
from pathlib import Path
from statistics import median

import numpy as np

scratch = Path(os.environ["QW_SCRATCH"]) / "col"
root = Path(os.environ["QW_RESULTS"]) / "codec"
old = Path("results/benchmarks/writer-codec/20261223T095535Z")
sources = {
    "old1": old / "capture-backpressure-1",
    "old2": old / "capture-backpressure-2",
    "normal": scratch.parent / "base",
}
grid = {
    "cancels": ["KKZ", "PKZ", "DKZ", "DPZ", "KKF", "DPF"],
    "trades": [
        "KKKZ",
        "PKKZ",
        "DKKZ",
        "DPKZ",
        "DPPZ",
        "DPBZ",
        "DKBZ",
        "KKKF",
        "DPKF",
        "DPBF",
        "DKBF",
    ],
}


def run(sample, kind, phase, variants):
    directory = scratch / (sample + "-" + kind + "-" + phase)
    directory.mkdir()
    first = 245 if kind == "trades" else 855
    (src,) = sources[sample].glob("parquet/*/" + kind + ".parquet")
    plans = [
        *variants,
        *reversed(variants),
        *variants[len(variants) // 2 :],
        *variants[: len(variants) // 2],
    ]
    stdin = "".join(f"{v} {revert}\n" for v, revert in plans)
    print(directory, flush=True)
    with (directory / "data").open("wb") as binary:
        subprocess.run(
            [scratch / "test", src.resolve(), str(first), "576"],
            cwd=directory,
            input=stdin.encode(),
            stdout=binary,
            check=True,
        )
    print((directory / "check.csv").read_text()[-250:], flush=True)


def screen():
    for kind, items in grid.items():
        run("old1", kind, "screen", [(p, "-") for p in items])


best = {"cancels": "DPF", "trades": "DPBF"}
fields = {
    "cancels": ["seq", "event_ns", "recv_ns", "order_id"],
    "trades": ["seq", "event_ns", "recv_ns", "price", "buy_order_id", "sell_order_id"],
}


def confirm():
    for sample in ["old2", "normal"]:
        for kind, p in best.items():
            variants = [(grid[kind][0], "-"), (p, "-"), (p[:-1] + "Z", "-")]
            if sample == "normal":
                variants.extend((p, col) for col in fields[kind])
            run(sample, kind, "confirm", variants)


def write(name, rows):
    with (root / name).open("w", newline="") as out:
        w = csv.DictWriter(out, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def stats():
    hashes = {}
    trials = []
    summary = []
    profiles = []
    digest = []
    for sample in sources:
        for kind, p in best.items():
            phase = "screen" if sample == "old1" else "confirm"
            directory = scratch / (sample + "-" + kind + "-" + phase)
            # C++ 输出顺序为批次、列，按源列物理整型宽度逐组比较，只有 recv_ns 允许不同。
            columns = (
                ["seq", "order_id", "qty", "event_ns", "recv_ns"]
                if kind == "cancels"
                else ["seq", "buy_order_id", "sell_order_id", "price", "qty", "event_ns", "recv_ns"]
            )
            widths = [8] * len(columns) + [4, 1]
            columns += ["instrument_id", "side"]
            stats0 = {col: [] for col in columns}
            with (directory / "fields.csv").open() as f:
                for row in csv.DictReader(f):
                    if int(row["batch"]) >= 64:
                        stats0[row["name"]].append(
                            [int(row[k]) for k in ["distinct", "zeros", "sum_abs_adjacent_delta"]]
                        )
            for col, counts in stats0.items():
                assert len(counts) == 512
                counts = np.array(counts)
                profiles.append(
                    dict(
                        sample=sample,
                        kind=kind,
                        field=col,
                        mean_distinct=counts[:, 0].mean(),
                        zero_frac=counts[:, 1].mean() / 1024,
                        mean_abs_delta=counts[:, 2].mean() / 1023,
                    )
                )
            h = hashlib.sha256()
            recv = hashlib.sha256()
            with (directory / "data").open("rb") as f:
                prev = 0
                for batch in range(576):
                    for name, w in zip(columns, widths):
                        value = f.read(w * 1024)
                        assert len(value) == w * 1024
                        if name == "seq":
                            a = np.frombuffer(value, dtype="<i8")
                            assert a[0] > prev and np.all(np.diff(a) > 0)
                            if batch == 0:
                                start = int(a[0])
                            prev = int(a[-1])
                        (recv if name == "recv_ns" else h).update(value)
                assert not f.read(1)
            assert 2600000 < start < prev <= 8850000, (start, prev)
            if kind in hashes:
                assert hashes[kind] == h.hexdigest()
            hashes[kind] = h.hexdigest()
            digest.append(
                dict(
                    sample=sample,
                    kind=kind,
                    first_seq=start,
                    last_seq=prev,
                    excluding_recv_sha256=h.hexdigest(),
                    recv_sha256=recv.hexdigest(),
                )
            )
            batches = np.loadtxt(directory / "batches.csv", delimiter=",", skiprows=1, dtype=np.int64)
            key = {}
            with (directory / "check.csv").open() as f:
                for row in csv.DictReader(f):
                    idx = int(row["trial"])
                    assert int(row["checked_rows"]) == 576 * 1024
                    b = batches[batches[:, 0] == idx]
                    assert np.array_equal(b[:, 1], np.arange(576))
                    cpu, wall, byte = b[64:, 2:].T
                    record = dict(
                        sample=sample,
                        kind=kind,
                        policy=row["policy"],
                        revert=row["revert"],
                        cpu_us=cpu.mean() / 1000,
                        wall_us=wall.mean() / 1000,
                        p50_us=np.percentile(wall, 50) / 1000,
                        p99_us=np.percentile(wall, 99, method="inverted_cdf") / 1000,
                        max_us=wall.max() / 1000,
                        bytes_per_batch=byte.mean(),
                        file_bytes=int(row["file_bytes"]),
                        close_us=int(row["close_wall_ns"]) / 1000,
                        checked_rows=int(row["checked_rows"]),
                    )
                    key.setdefault((row["policy"], row["revert"]), []).append(record)
                    trials.append({**record, "trial": idx, "warm_batches": 64, "timed_batches": 512})
            for (policy, revert), vals in key.items():
                assert len(vals) == 3
                item = dict(sample=sample, kind=kind, policy=policy, revert=revert)
                for k in vals[0]:
                    if k not in item:
                        item[k] = median(v[k] for v in vals)
                for k in ("cpu_us", "wall_us", "file_bytes", "p99_us"):
                    orig = key[grid[kind][0], "-"]
                    item[k + "_saving_pct"] = 100 * (1 - item[k] / median(v[k] for v in orig))
                item["delta_cpu_to_candidate_us"] = item["cpu_us"] - median(
                    v["cpu_us"] for v in key[p, "-"]
                )
                item["delta_wall_to_candidate_us"] = item["wall_us"] - median(
                    v["wall_us"] for v in key[p, "-"]
                )
                summary.append(item)
                if revert == "-" and policy == p:
                    print(item)
    if len(trials) != 117 or len(summary) != 39:
        raise ValueError("轮数或方案数不符")
    write("replay_inputs.csv", digest)
    write("replay_trials.csv", trials)
    write("replay_summary.csv", summary)
    write("replay_columns.csv", profiles)
    print("checked", len(trials), "rows", sum(r["checked_rows"] for r in trials))


def build():
    scratch.mkdir(exist_ok=True, parents=True)
    root.mkdir(exist_ok=True, parents=True)
    cxx = Path(__file__).with_suffix(".cpp")
    prefix = Path(".deps/arrow-26.0.0/usr").resolve()
    lib = prefix / "lib/x86_64-linux-gnu"
    extra = ["-isystem", prefix / "include", f"-L{lib}", f"-Wl,-rpath,{lib}"] if lib.exists() else []
    subprocess.run(
        [
            "g++",
            "-O3",
            "-DNDEBUG",
            "-std=c++23",
            "-Wall",
            "-Wextra",
            "-Isrc",
            *extra,
            cxx,
            "src/detail/OutputStreams.cpp",
            "-lparquet",
            "-larrow",
            "-o",
            scratch / "test",
        ],
        check=True,
    )


def plot():
    import matplotlib as mpl

    mpl.use("Agg")
    import matplotlib.font_manager as fm
    import matplotlib.pyplot as plt

    font = Path(os.environ.get("QW_FONT", scratch.parent / "Noto.otf"))
    fm.fontManager.addfont(font)
    ink = "#173653"
    mpl.rcParams.update(
        {
            "font.family": fm.FontProperties(fname=font).get_name(),
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.spines.left": False,
            "axes.spines.bottom": False,
            "text.color": ink,
            "axes.titlecolor": ink,
            "axes.labelcolor": ink,
            "xtick.color": ink,
            "ytick.color": ink,
            "font.size": 11,
            "xtick.major.size": 0,
            "ytick.major.size": 0,
            "axes.unicode_minus": False,
        }
    )
    with (root / "replay_summary.csv").open() as f:
        data = {
            (r["kind"], r["policy"], r["revert"]): r
            for r in csv.DictReader(f)
            if r["sample"] == "normal"
        }
    fig, axes = plt.subplots(2, 2, figsize=(13.6, 8.6))
    fig.subplots_adjust(left=0.13, right=0.965, top=0.795, bottom=0.135, hspace=0.52, wspace=0.4)
    fig.text(0.035, 0.943, "Writer  |  撤单与成交的单独批写回放", fontsize=20)
    fig.text(
        0.035,
        0.891,
        "每秒 100 万条采集样本    /    每批 1,024 行    /    预热 64 批，计时 512 批    /    三轮取中位数",
        fontsize=12,
    )
    colors = ["#637b92", "#549bd3", "#048373"]
    names = ["撤单", "成交"]
    for ax in axes.flat:
        ax.grid(axis="x", color="#dfe8ef", linewidth=0.7)
        ax.set_axisbelow(True)
    for i, (metric, title) in enumerate(
        [("wall_us", "平均批写耗时（微秒）"), ("file_bytes", "完整文件大小（MB）")]
    ):
        ax = axes[0, i]
        ax.set_title(title, loc="left", pad=12)
        for j, label in enumerate(["V9 字典", "新编码 ZSTD 1", "新编码 ZSTD -1"]):
            vals = []
            for kind, p in best.items():
                key = [grid[kind][0], p[:-1] + "Z", p][j]
                vals.append(float(data[kind, key, "-"][metric]) / (1e6 if i else 1.0))
            bars = ax.barh(np.arange(2) + (j - 1) * 0.23, vals, 0.195, label=label, color=colors[j])
            ax.bar_label(bars, fmt="%.2f" if i else "%.1f", padding=4)
        ax.set_yticks([0, 1], names)
        ax.invert_yaxis()
        ax.set_xlim(0, max(16 if i else 680, ax.get_xlim()[1] * 1.06))
    axes[0, 0].legend(
        ncol=3, bbox_to_anchor=(0, 1.23), loc="lower left", frameon=False, borderaxespad=0
    )
    for i, (kind, p) in enumerate(best.items()):
        ax = axes[1, i]
        ax.set_title(f"{names[i]}  |  单列恢复字典后每批多用的 CPU 时间（微秒）", loc="left", pad=12)
        vals = [
            float(data[kind, p, col]["cpu_us"]) - float(data[kind, p, "-"]["cpu_us"])
            for col in fields[kind]
        ]
        bars = ax.barh(fields[kind], vals, 0.62, color="#cb6b36")
        ax.bar_label(bars, fmt="%+.1f", padding=4)
        ax.set_xlim(min(0, min(vals) - 8), max(70, max(vals) + 8))
        ax.invert_yaxis()
    fig.text(
        0.035,
        0.062,
        "上图仅计 WriteTable，文件大小含预热批与文件尾。下图以新编码 ZSTD -1 为参照，每次只恢复一列，差值不可直接相加。",
        fontsize=10.8,
    )
    fig.text(
        0.035,
        0.025,
        "使用相同模拟行情回放，成交只有一侧订单号有效。批写不含凑批、排队和物理落盘，不能直接推算整个服务的收益。",
        fontsize=10.8,
    )
    fig.savefig(root / "replay.png", dpi=155)
    plt.close(fig)


if __name__ == "__main__":
    actions = {"build": build, "screen": screen, "confirm": confirm, "stats": stats, "plot": plot}
    if not __debug__ or len(sys.argv) != 2 or sys.argv[1] not in actions:
        raise SystemExit("请用普通 python3，传入 build/screen/confirm/stats/plot")
    actions[sys.argv[1]]()
