"""用核验通过的轻量归档重绘图表、生成 Excel 和 ZIP。"""

import os
import zipfile
from pathlib import Path

import next_plots as charts
import next_stalls
from combo_audit import need, read, rows
from next_audit import combine, write
from next_book import workbook
from next_plan import PHASES
from next_tables import paired, summary_rows, validation
from PIL import Image


def overview_tables(root, data, comparison):
    vals = summary_rows(comparison)
    if vals:
        write(root / "overview.csv", vals)
    columns = (
        "name",
        "phase",
        "rate",
        "index",
        "label",
        "seconds",
        "n",
        "verified",
        "send_ok",
        "all_ok",
        "sent_s",
        "received_s",
        "book_s",
        "added_s",
        "written_s",
        "market_p99_us",
        "market_p999_us",
        "writer_p99_us",
        "writer_p999_us",
        "batch_p999_us",
        "orders_due_batch_p999_us",
        "cancels_due_batch_p999_us",
        "trades_due_batch_p999_us",
        "write_mean_us",
        "write_pct",
        "drain_pct",
        "post_mean_us",
        "request_batches",
        "request_full",
        "request_post_over_ms",
        "bg_cpu",
        "writer_cpu",
        "writer_total_cpu",
        "service_cpu",
        "bytes_event",
        "peak_mib",
        "feed_blocks",
        "record_blocks",
        "record_block_ms",
        "initial_unadded",
        "final_unadded",
        "initial_unwritten",
        "final_unwritten",
        "peak_unwritten",
        "over_1ms",
        "after_cut",
        "tail_closed",
        "timeout_calls",
        "close_ms",
    )
    write(root / "focus.csv", [{k: x[k] for k in columns} for x in data])
    env = read(root / "checks/environment.json")
    config = (root / "trials" / data[0]["name"] / "production.yaml").read_text()
    calibration = read(root / "checks/sender/summary.json")
    params = [
        ("实验时间 UTC", env["date_utc"]),
        ("Git 基线", env["revision"]),
        ("系统", env["platform"]),
        ("编译器", env["compiler"]),
        ("Python", env["python"]),
        ("输入", env["workload"]),
        (
            "模拟行情",
            "100 个品种，种子 42，每 100 条含 35 新增、20 修改、35 撤单、10 成交。初始化 100,000 条。",
        ),
        ("发送器单测 · 目标", "1,250,000 条/秒，5 秒预热、15 秒测量、2 秒保护"),
        ("发送器单测 · 实际条/秒", calibration["sent_s"]),
        ("发送器单测 · 发送迟到 P99.9 (µs)", calibration["stats"]["late"]["p999"]),
        ("业务文件", "临时目录真实 Parquet，逐行读回并核验后清理。"),
        ("探针文件", env["memfd"]),
        ("复现实验", "bash benchmarks/writer_study/next_reproduce.sh"),
        (
            "重绘",
            "bash benchmarks/writer_study/next_reproduce.sh --redraw "
            + str(root.relative_to(Path.cwd()) if root.is_relative_to(Path.cwd()) else root),
        ),
        ("CPU 亲和性", str(env["affinity"])),
        ("线程 tick 频率 (Hz)", env["hz"]),
        *[
            ("CPU", v)
            for v in env["cpu"]
            if v.startswith(
                (
                    "CPU(s):",
                    "Model name:",
                    "Thread(s) per core:",
                    "Core(s) per socket:",
                    "Hypervisor vendor:",
                )
            )
        ],
        *[("Release", v) for v in env["release"]],
        *[("已加载库", v) for v in env["loaded"]],
        *list(env["analysis"].items()),
        *list(env["executables"].items()),
        *[("测量配置", ln) for ln in config.splitlines() if ln and not ln.startswith("#")],
    ]
    write(root / "checks/parameters.csv", [dict(item=k, value=v) for k, v in params])
    wall = []
    for entry in data:
        for sample in rows(root / "trials" / entry["name"] / "counts.csv"):
            wall.append(dict(name=entry["name"], rate=entry["rate"], **sample))
    write(root / "per_second.csv", wall)


def verify_replay(root):
    folder = root / "codec"
    if not folder.is_dir():
        return
    trials = charts.collect(folder / "replay_trials.csv")
    evidence = charts.collect(folder / "replay_inputs.csv")
    need(len(trials) == 117 and all(int(x["checked_rows"]) == 589824 for x in trials), "回放核验行数")
    results = []
    for target, original, candidate in [("trades", "KKKZ", "DPBF"), ("cancels", "KKZ", "DPF")]:
        keyed = [t for t in evidence if t["kind"] == target]
        need(
            len(keyed) == 3 and len({x["excluding_recv_sha256"] for x in keyed}) == 1, "同源回放核验"
        )
        for sample in ("old1", "old2", "normal"):
            pairs = [
                [
                    v
                    for v in trials
                    if v["policy"] == mode
                    and v["kind"] == target
                    and v["sample"] == sample
                    and v["revert"] == "-"
                ]
                for mode in [original, candidate]
            ]
            need(len(pairs[0]) == len(pairs[1]) == 3, "回放配对轮数")
            for i, (a, b) in enumerate(zip(*pairs, strict=True)):
                row = dict(
                    sample=sample,
                    kind=target,
                    index=i + 1,
                    baseline=a["policy"],
                    candidate=b["policy"],
                )
                for key in ["cpu_us", "wall_us", "p99_us", "file_bytes"]:
                    row["base_" + key] = float(a[key])
                    row["new_" + key] = float(b[key])
                    row["saving_pct_" + key] = 100 * (1 - float(b[key]) / float(a[key]))
                results.append(row)
    write(folder / "replay_paired.csv", results)
    print(
        "编码回放",
        len(trials),
        "核验",
        sum(int(t["checked_rows"]) for t in trials),
        "四项同向降低的配对",
        sum(all(v > 0 for k, v in r.items() if k.startswith("saving_pct")) for r in results),
        "/",
        len(results),
    )


def pack(root):
    files = sorted(
        [
            *root.glob("*.png"),
            *root.glob("*.csv"),
            root / "writer-next.xlsx",
            *root.glob("codec/*.png"),
            *root.glob("codec/*.csv"),
            *root.glob("checks/*.csv"),
        ]
    )
    pngs = [p for p in files if p.suffix == ".png"]
    for p in pngs:
        with Image.open(p) as im:
            need(im.width >= 1400 and im.height >= 780 and im.format == "PNG", str(p))
            im.verify()
    need(len(pngs) >= 17, "缺少图片")
    path = root / "writer-next.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for src in files:
            z.write(src, src.relative_to(root).as_posix())
    with zipfile.ZipFile(path) as z:
        need(len(z.infolist()) == len(files) and z.testzip() is None, "ZIP 校验失败")
        for p in files:
            need(z.read(p.relative_to(root).as_posix()) == p.read_bytes(), "ZIP 与原文件不一致")
    print("归档", len(files), "张图", len(pngs), "字节", path.stat().st_size)


def main(root):
    data = combine(root, PHASES)
    validation(root, data)
    verify_replay(root)
    comparison = paired(root, data)
    overview_tables(root, data, comparison)
    stalls = next_stalls.run(root, data)
    charts.overview(root, comparison, data)
    for render in (
        charts.screening,
        charts.deadlines,
        charts.burst,
        charts.alignment,
        charts.confirm,
        charts.stages,
        charts.steady,
        charts.sparse,
        charts.controls,
        charts.guard,
        charts.events,
        charts.resources,
        charts.pairs,
    ):
        render(root, data)
    charts.steady(root, data, "recheck")
    charts.stall_view(root, data, stalls)
    from next_zoom import render

    render(root, data)
    print("工作表", workbook(root, comparison, data))
    pack(root)
    print(
        "独立服务轮次",
        len(data),
        "读回",
        sum(x["verified"] for x in data),
        "测量",
        sum(x["n"] for x in data),
        "发送达标",
        sum(x["send_ok"] for x in data),
        "整窗达标",
        sum(x["all_ok"] for x in data),
        "Record 满",
        sum(x["record_blocks"] > 0 for x in data),
        "Feed 满",
        sum(x["feed_blocks"] > 0 for x in data),
    )


if __name__ == "__main__":
    main(Path(os.environ["QW_RESULTS"]))
