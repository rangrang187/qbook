"""在 codec_replay 和 codec_service 的数据复核通过后重绘中文图表与 Excel。"""

import argparse
import csv
import json
from collections import defaultdict
from functools import cache
from math import isclose, isfinite
from pathlib import Path
from statistics import median

import xlsxwriter
from codec_charts import (
    BLUE,
    CODECS,
    GREEN,
    INK,
    MUTED,
    ORANGE,
    PALE,
    VERSIONS,
    configure,
    replay_charts,
    service_charts,
)
from PIL import Image

SOURCES = {"captured": "采集", "stress": "扰动"}
SINKS = {"file": "文件", "memory": "内存"}
TEXT = {
    "input",
    "sink",
    "variant",
    "codec",
    "arm",
    "order",
    "name",
    "phase",
    "column",
    "file",
    "dictionary_encoding",
    "data_encoding",
    "algorithm",
    "roundtrip",
}
FLAGS = {"True": True, "False": False}


def number(value):
    if value in ("", "N/A"):
        return None
    if value in FLAGS:
        return FLAGS[value]
    try:
        return int(value)
    except ValueError:
        v = float(value)
        if not isfinite(v):
            raise ValueError(f"无效数字 {value}")
        return v


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as src:
        rows = [
            {k: v if k in TEXT or (k == "trial" and not v.isdigit()) else number(v) for k, v in row.items()}
            for row in csv.DictReader(src)
        ]
    if not rows:
        raise ValueError(f"{path} 为空")
    return rows


def replay(root):
    for r in read(root / "capabilities.csv"):
        if r["roundtrip"] != "PASS":
            raise ValueError("压缩器回读失败")
        if r["algorithm"] == "ZSTD":
            CODECS[r["codec"]] = (
                "ZSTD 默认" if r["codec"] == "default" else "ZSTD 快速"
            ) + f" ({r['level']})"
    trials, pages = [], []
    fingerprints, groups = defaultdict(set), defaultdict(list)
    order = {"main": 0, "follow": 1, "stress": 2}
    for path in sorted((root / "replay").glob("*/trials.csv"), key=lambda p: order.get(p.parent.name, 3)):
        plan = json.loads((path.parent / "plan.json").read_text())
        digest = json.loads((path.parent / "manifest.json").read_text())["values_sha256"]
        rows = read(path)
        if plan["smoke"] or len(rows) != len(plan["jobs"]):
            raise ValueError(f"{path} 属于试跑或轮次不全")
        for row, job in zip(rows, plan["jobs"], strict=True):
            if (
                row["verified"] != 1
                or row["rows_per_batch"] != 1024
                or row["input"] != plan["input"]
                or any(row[k] != v for k, v in job.items())
            ):
                raise ValueError(f"{path} 与计划不符或缺少验证")
            fingerprints[row["input"]].add(
                (digest, row["warmup"], row["batches"], plan["executable_sha256"])
            )
            row.update(
                phase=path.parent.name,
                mean_us=row["wall_mean_ns"] / 1000,
                cpu_us=row["cpu_mean_ns"] / 1000,
                bytes_row=row["write_bytes"] / (row["batches"] * 1024),
                mib=row["total_bytes"] / 2**20,
                p99_us=row["wall_p99_ns"] / 1000,
                p50_us=row["wall_p50_ns"] / 1000,
                close_us=row["close_wall_ns"] / 1000,
            )
            groups[row["input"], row["sink"], row["variant"], row["codec"]].append(row)
            trials.append(row)
    if not groups or any(len(v) != 1 for v in fingerprints.values()):
        raise ValueError("缺少正式回放结果，或同类输入、批次数不一致")
    summary = []
    for (source, sink, ver, codec), cohort in groups.items():
        if len({r["total_bytes"] for r in cohort}) != 1:
            raise ValueError(f"{source} {sink} {ver} {codec} 文件长度不可复现")
        ref = groups.get((source, sink, "V3", "default"))
        row = {
            k: cohort[0][k]
            for k in ("input", "sink", "variant", "codec", "warmup", "batches", "total_bytes")
        }
        row["reps"] = len(cohort)
        row["phase"] = " + ".join(dict.fromkeys(r["phase"] for r in cohort))
        for key in ("mean_us", "cpu_us", "bytes_row", "mib", "p50_us", "p99_us", "close_us"):
            row[key] = median(r[key] for r in cohort)
        for key in ("mean_us", "cpu_us", "mib"):
            row[key + "_delta"] = row[key] / median(r[key] for r in ref) - 1 if ref else None
        row["low_us"] = min(r["mean_us"] for r in cohort)
        row["high_us"] = max(r["mean_us"] for r in cohort)
        summary.append(row)
        # 每组说明一份实际读回的页布局。字典页与数据页使用的编码可不同。
        example = cohort[0]
        layout = read(root / "replay" / example["phase"] / "pages" / f"{example['trial']}.csv")
        if (
            len(layout) != 11
            or sum(r["chunk_bytes"] for r in layout) != example["warmup_bytes"] + example["write_bytes"]
        ):
            raise ValueError("列块计数或总字节数异常")
        for page in layout:
            pages.append(
                page | {k: example[k] for k in ("phase", "trial", "input", "sink", "codec", "variant")}
            )
    summary.sort(
        key=lambda r: (
            list(SOURCES).index(r["input"]),
            list(SINKS).index(r["sink"]),
            list(VERSIONS).index(r["variant"]),
            list(CODECS).index(r["codec"]),
        )
    )
    return summary, trials, pages


def service(root):
    rows, series = [], {}
    for table in sorted(root.glob("service*.csv")):
        if table.stem != "service" and not table.stem.removeprefix("service_").isdigit():
            continue
        plan = json.loads((table.with_suffix("") / "plan.json").read_text())
        for r, job in zip(read(table), plan, strict=True):
            name = r["name"]
            if any(r[k] != v for k, v in job.items()):
                raise ValueError(f"{name} 身份或执行条件与计划不符")
            windows = read(table.with_suffix("") / name / "series.csv")
            if (
                name in series
                or r["verified"] != 100000 + (r["warm"] + r["seconds"] + r["guard"]) * r["rate"]
                or r["n"] != r["seconds"] * r["rate"]
                or r["n"] * 10 != len(windows) * r["rate"]
                or [w["start_ms"] for w in windows] != list(range(0, 100 * len(windows), 100))
            ):
                raise ValueError(f"{name} 的轮次标识、回读量或 100 ms 时间窗异常")
            for key in (
                "drain_ms",
                "record_block_ms",
                "drain_orders_ms",
                "overlap_orders_ms",
                "orders_write_ms",
            ):
                if not isclose(sum(w[key] for w in windows), r[key], abs_tol=1e-6):
                    raise ValueError(f"{name} 的 {key} 与各窗之和不符")
            if not 0 <= r["overlap_orders_ms"] <= r["drain_orders_ms"] <= r["drain_ms"]:
                raise ValueError(f"{name} 的交接时间关系异常")
            for stage, count in (("added", "unadded"), ("written", "unwritten")):
                if r["unfinished_" + stage] - r["unfinished_book"] != windows[-1]["end_" + count]:
                    raise ValueError(f"{name} 窗尾未完成量与实际在途记录数不一致")
            r["orders_mib"] = r["orders_bytes"] / 2**20
            r["all_mib"] = r["parquet_bytes"] / 2**20
            per_second = json.loads((table.with_suffix("") / name / "summary.json").read_text())["windows"]
            pending = windows[-1]["end_unwritten"] - r["pending_delta"]
            r["per_second"] = []
            for second, w in enumerate(windows[9::10]):
                # 每秒批写成功数 = 本秒更新数 + 秒初待批写量 − 秒末待批写量。
                counts = {k + "_s": per_second[k][second] for k in ("sent", "received", "book", "added")}
                counts["written_s"] = counts["book_s"] + pending - w["end_unwritten"]
                pending = w["end_unwritten"]
                r["per_second"].append({"second": second + 1, **counts})
            for k in counts:
                values = [s[k] for s in r["per_second"]]
                if (
                    min(values) < 0
                    or not isclose(sum(values), r[k] * r["seconds"])
                    or sum(abs(v - r["rate"]) * 100 > r["rate"] for v in values)
                    != r["off_seconds_" + k[:-2]]
                ):
                    raise ValueError(f"{name} 的 {k} 与逐秒完成量不符")
            series[name] = windows
            rows.append(r)
    rows.sort(key=lambda r: (r["rate"], r["pair"], r["arm"]))
    if not rows:
        raise ValueError("缺少服务数据，仅生成回放报告请加 --replay-only")
    for rate in {r["rate"] for r in rows}:
        cohort = [r for r in rows if r["rate"] == rate]
        expected = [(p, a) for p in range(1, 1 + len(cohort) // 2) for a in "AB"]
        if (
            [(r["pair"], r["arm"]) for r in cohort] != expected
            or len({(r["arm"], r["variant"], r["codec"], r["n"]) for r in cohort}) != 2
            or any(a["order"] != b["order"] for a, b in zip(cohort[::2], cohort[1::2]))
            or any(r["order"][r["position"] - 1] != r["arm"] for r in cohort)
        ):
            raise ValueError(f"{rate} 配对或执行顺序不一致")
    return rows, series


# 工作簿使用数值单元格。*_pct 为 0–100 的百分数，*_delta 为相对基准变化的小数。
ACCOUNT = {
    "rate": "目标 / 秒",
    "pair": "配对",
    "order": "顺序",
    "arm": "组别",
    "variant": "版本",
    "codec": "压缩",
}
REPLAY = {
    "input": "输入",
    "sink": "输出",
    "variant": "版本",
    "codec": "压缩",
    "mean_us": "均值 µs",
    "cpu_us": "CPU 均值 µs",
    "p50_us": "P50 µs",
    "p99_us": "P99 µs",
    "bytes_row": "测量字节 / 行",
    "mib": "完整文件 MiB",
    "close_us": "Close µs",
    "warmup": "预热批数",
    "batches": "测量批数",
}
STAGE = {
    "variant": "版本",
    "codec": "压缩",
    "n": "订单批数",
    "mean_us": "均值 µs",
    "p50_us": "P50 µs",
    "p99_us": "P99 µs",
    "start_us": "批次开始 µs",
    "codec_us": "压缩器管理 µs",
    "prep_us": "列准备及编码 µs",
    "dictionary_us": "字典页压缩 µs",
    "data_us": "数据页压缩 µs",
    "other_us": "组织与收尾 µs",
    "write_us": "write 调用 µs",
    "write_calls": "每批 write 次数",
    "compress_calls": "每批压缩次数",
    "compressed_bytes": "每批写出字节",
}
LATENCIES = {
    "market": "接收至更新",
    "writer": "更新至 Add",
    "batch": "更新至批写",
    "send_book": "发送至更新",
    "scheduled_book": "计划至更新",
    "send_add": "发送至 Add",
    "send_batch": "发送至批写",
    "late": "发送迟到",
    "drain": "Drain",
    "drain_orders": "上批订单 Drain",
    "orders_write": "订单 WriteTable",
}
LATENCY = {
    f"{k}_{p}_us": f"{v} {label} µs"
    for k, v in LATENCIES.items()
    for p, label in [("p50", "P50"), ("p99", "P99"), ("p999", "P99.9")]
}
PRESSURE = {
    "peak_feed_pending_exact": "待更新峰值 / 条",
    "peak_unadded_exact": "待 Add 峰值 / 条",
    "peak_unadded": "端点待 Add 峰值 / 条",
    "peak_unwritten": "端点待批写峰值 / 条",
    "record_block_ms": "Book 受阻 ms",
    "feed_block_ms": "Feed 受阻 ms",
    "drain_ms": "Drain 总计 ms",
    "drain_pct": "Drain 占窗 %",
    "drain_orders_ms": "上批订单 Drain ms",
    "overlap_orders_ms": "与上批订单写重合 ms",
    "orders_write_mean_us": "订单批写均值 µs",
    "orders_write_pct": "订单写占窗 %",
    "write_pct": "全部批写占窗 %",
    "writer_cpu": "前台 CPU %",
    "bg_cpu": "后台 CPU %",
    "writer_total_cpu": "Writer 总 CPU %",
    "service_cpu": "服务 CPU %",
    "orders_mib": "订单文件 MiB",
    "all_mib": "五文件 MiB",
}
SERIES = {
    "start_ms": "起点 ms",
    "market_p99_us": "Book P99 µs",
    "market_p999_us": "Book P99.9 µs",
    "writer_p99_us": "Writer P99 µs",
    "writer_p999_us": "Writer P99.9 µs",
    "end_feed_pending": "端点待更新",
    "end_unadded": "端点待 Add",
    "end_unwritten": "端点待批写",
    "peak_feed_pending": "待更新峰值",
    "peak_unadded": "待 Add 峰值",
    "record_block_ms": "Book 受阻 ms",
    "drain_ms": "Drain ms",
    "drain_orders_ms": "上批订单 Drain ms",
    "overlap_orders_ms": "与上批订单写重合 ms",
    "orders_write_ms": "订单写 ms",
}
RATES = {
    "sent_s": "发送 / 秒",
    "received_s": "接收 / 秒",
    "book_s": "更新 / 秒",
    "added_s": "Add / 秒",
    "written_s": "批写 / 秒",
    "unfinished_book": "未更新 / 条",
    "unfinished_added": "未 Add / 条",
    "unfinished_written": "未批写 / 条",
    "late_growth_ms": "首尾迟到增量 ms",
    "off_seconds_sent": "发送偏离秒数",
    "off_seconds_received": "接收偏离秒数",
    "off_seconds_book": "更新偏离秒数",
    "off_seconds_added": "Add 偏离秒数",
    "off_seconds_written": "批写偏离秒数",
}


def compare(rows):
    out = []
    for a, b in zip(rows[::2], rows[1::2], strict=True):
        for k, label in (LATENCY | PRESSURE | RATES).items():
            x, y = a[k], b[k]
            delta = y - x if x is not None and y is not None else None
            out.append(
                {
                    "rate": a["rate"],
                    "pair": a["pair"],
                    "order": a["order"],
                    "metric": label,
                    "a": x,
                    "b": y,
                    "difference": delta,
                    "relative_delta": delta / x if x and x > 0 and delta is not None else None,
                    "passed": all(r["send_ok"] and r["rate_ok"] for r in (a, b)),
                    "field": k,
                }
            )
    return out


def paired_medians(pairs):
    """只用速率检查均通过的同一批配对，单列总对数和可比对数。"""
    cohorts = defaultdict(list)
    for row in pairs:
        cohorts[row["rate"], row["metric"]].append(row)
    for (rate, metric), cohort in cohorts.items():
        valid = [r for r in cohort if r["passed"] and r["difference"] is not None]
        yield {
            "rate": rate,
            "metric": metric,
            "pairs": len(cohort),
            "passed_pairs": sum(r["passed"] for r in cohort),
            "usable": len(valid),
            "lower": sum(r["difference"] < 0 for r in valid),
            "higher": sum(r["difference"] > 0 for r in valid),
            **{
                f"{k}_median": median(r[k] for r in valid) if valid else None
                for k in ("a", "b", "difference")
            },
        }


def file_details(root, rows):
    """核对分文件、逐笔计划和受阻交集与同一轮服务的统计边界。"""
    files, plans, blocked = (read(root / f"{k}.csv") for k in ("by_file", "batch_plans", "blocked"))
    by_name = {r["name"]: r for r in rows}
    for data in (files, plans, blocked):
        if {r["trial"] for r in data} != set(by_name):
            raise ValueError("按文件结果与正式服务轮次不匹配")
        for r in data:
            ref = by_name[r["trial"]]
            for key in (*ACCOUNT, "send_ok", "rate_ok", "name"):
                if r.setdefault(key, ref[key]) != ref[key]:
                    raise ValueError(f"{r['trial']} 的 {key} 与服务结果不一致")
        data.sort(key=lambda r: (r["rate"], r["pair"], r["arm"]))
    if len(blocked) != len(rows):
        raise ValueError("阻塞结果有重复轮次")
    for block in blocked:
        name = block["trial"]
        ref = by_name[name]
        physical = [f for f in files if f["trial"] == name]
        scheduled = [p for p in plans if p["trial"] == name]
        if (
            len(physical) != 5
            or len(scheduled) != 3
            or sum(f["file_bytes"] for f in physical) != ref["parquet_bytes"]
            or sum(p["rows"] for p in scheduled) != ref["n"]
            or not isclose(
                sum(f["block_overlap_ms"] for f in physical), block["block_in_write_ns"] / 1e6, abs_tol=1e-6
            )
            or block["block_outside_write_ns"] + block["block_in_write_ns"] != block["record_block_ns"]
        ):
            raise ValueError(f"{name} 文件字节、计划行数或阻塞交集不一致")
        for k in ("record_block", "block_in_write", "block_outside_write"):
            block[k + "_ms"] = block[k + "_ns"] / 1e6
    return files, plans, blocked


def workbook(root, summary, trials, pages, stages, rows, series, charts):
    target = root / "writer-codec.xlsx"
    pending = target.with_suffix(".tmp.xlsx")
    with xlsxwriter.Workbook(pending, {"strings_to_formulas": False, "strings_to_urls": False}) as book:
        book.set_properties({"title": "qbook · 订单列编码与压缩对照", "author": "qbook"})

        def fmt(**kwargs):
            return book.add_format(
                {"font_name": "Microsoft YaHei", "font_size": 10, "font_color": INK, "valign": "vcenter"}
                | kwargs
            )

        title = fmt(font_size=15, bold=True, bg_color=INK, font_color="white", indent=1)
        sub = fmt(bg_color=PALE, font_color=MUTED, text_wrap=True, indent=1)
        header = fmt(bold=True, font_color="white", bg_color=GREEN, align="center", text_wrap=True)
        nav = fmt(font_color=BLUE, underline=True, align="center", bold=True, bg_color="#EBF1F9")
        warn = fmt(font_color=ORANGE, bold=True, bg_color="#FFF2E7", align="center")
        ok = fmt(font_color=GREEN, bg_color="#E6F5EF", align="center")
        front = book.add_worksheet("导读")
        links = {}

        @cache
        def body(alternate, style):
            opts = {"bg_color": "#F4F8FB" if alternate else "#FFFFFF"}
            if style == "text":
                return fmt(**opts, align="center")
            return fmt(**opts, num_format=style, align="right", indent=1)

        def cell(sheet, i, j, k, r):
            val = r[k]
            if k == "input":
                val = SOURCES[val]
            if k == "sink":
                val = SINKS[val]
            if k == "codec":
                val = CODECS[val]
            if k == "file":
                val = {
                    "orders": "订单 orders",
                    "cancels": "撤单 cancels",
                    "trades": "成交 trades",
                    "levels": "价位 levels",
                    "books": "快照 books",
                }[val]
            if isinstance(val, bool):
                sheet.write(i, j, "通过" if val else "未通过", ok if val else warn)
                return
            if k.endswith("_delta"):
                style = "+0.00%;-0.00%;0.00%"
            elif k == "difference":
                style = "+#,##0.000;-#,##0.000;0.000"
            elif isinstance(val, str):
                style = "text"
            elif isinstance(val, int):
                style = "#,##0"
            else:
                style = "#,##0.000"
            fmt_cell = body(i % 2, style)
            if k == "difference" and val is not None:
                sheet.write_formula(i, j, f"=F{i + 1}-E{i + 1}", fmt_cell, val)
            elif k == "relative_delta" and val is not None:
                sheet.write_formula(i, j, f"=G{i + 1}/E{i + 1}", fmt_cell, val)
            else:
                sheet.write(i, j, val, fmt_cell)

        def table(name, caption, note, data, columns, freeze, bars=()):
            links[name] = caption
            ws = book.add_worksheet(name)
            ws.hide_gridlines(2)
            ws.set_tab_color(GREEN)
            ws.set_zoom(90)
            ws.set_default_row(22)
            ws.set_landscape()
            ws.repeat_rows(0, 2)
            ws.repeat_columns(0, freeze - 1)
            ws.fit_to_pages(max(1, len(columns) // 10), 0)
            ws.set_row(0, 34)
            ws.set_row(1, 42)
            ws.set_row(2, 45)
            ws.write_url("A1", "internal:导读!A1", nav, "返回导读")
            # 标题与口径限制在首屏，即使表中有许多列也能完整阅读。
            edge = min(8, len(columns) - 1)
            ws.merge_range(0, 1, 0, edge, caption, title)
            ws.merge_range(1, 0, 1, edge, note, sub)
            ws.freeze_panes(3, freeze)
            ws.autofilter(2, 0, len(data) + 2, len(columns) - 1)
            widths = {
                "name": 39,
                "phase": 23,
                "field": 29,
                "metric": 32,
                "trial": 12,
                "codec": 21,
                "order": 10,
                "arm": 10,
                "variant": 11,
                "data_encoding": 30,
                "column": 19,
                "file": 20,
                "dictionary_encoding": 21,
                "total_bytes": 20,
                "orders_bytes": 20,
                "parquet_bytes": 20,
                "relative_delta": 22,
                "difference": 20,
            }
            for j, (key, label) in enumerate(columns.items()):
                ws.set_column(j, j, widths.get(key, 16))
                ws.write(2, j, label, header)
                if key in bars:
                    ws.conditional_format(
                        3,
                        j,
                        len(data) + 2,
                        j,
                        {
                            "type": "data_bar",
                            "bar_color": "#85CFC2",
                            "min_type": "num",
                            "min_value": 0,
                            "max_type": "max",
                        },
                    )
            for i, r in enumerate(data, 3):
                for j, k in enumerate(columns):
                    cell(ws, i, j, k, r)

        table(
            "回放汇总",
            "固定输入回放 · 编码与压缩的成本",
            "输入内容、批次规模和回放程序相同的重复条件合并统计，各轮取中位数。变化率以同输入和输出目标下的 V3 默认 ZSTD 为基准。",
            summary,
            {k: REPLAY[k] for k in ("input", "sink", "variant", "codec")}
            | {
                "reps": "轮数",
                "mean_us": "均值 µs",
                "mean_us_delta": "均值变化",
                "cpu_us": "CPU 均值 µs",
                "cpu_us_delta": "CPU 变化",
                "mib": "完整文件 MiB",
                "mib_delta": "文件变化",
                "low_us": "均值最小 µs",
                "high_us": "均值最大 µs",
            }
            | REPLAY
            | {"total_bytes": "完整文件字节数", "phase": "实验组"},
            4,
            ("mean_us", "cpu_us", "mib"),
        )
        separate = []
        for phase in dict.fromkeys(r["phase"] for r in trials):
            data = read(root / "replay" / phase / "summary.csv")
            for r in data:
                base = next(
                    (
                        s
                        for s in data
                        if s["sink"] == r["sink"] and s["variant"] == "V3" and s["codec"] == "default"
                    ),
                    None,
                )
                r.update(
                    phase=phase,
                    mean_us=r["wall_mean_ns"] / 1000,
                    p99_us=r["wall_p99_ns"] / 1000,
                    cpu_us=r["cpu_mean_ns"] / 1000,
                    mib=r["total_bytes"] / 2**20,
                )
                for k in ("wall_mean_ns", "cpu_mean_ns", "total_bytes"):
                    r[k + "_delta"] = r[k] / base[k] - 1 if base else None
                separate.append(r)
        table(
            "回放分组",
            "分次比较 · 各组只使用本组的 V3 基准",
            "main 是第一轮筛选，follow 是复测和组合对照，stress 是扰动输入。每项取组内各轮的中位数。变化率与本组相同输出方式的 V3 默认 ZSTD 相比。",
            separate,
            {
                "phase": "实验组",
                "input": "输入",
                "sink": "输出",
                "variant": "版本",
                "codec": "压缩",
                "reps": "轮数",
                "mean_us": "均值 µs",
                "wall_mean_ns_delta": "均值变化",
                "p99_us": "P99 µs",
                "cpu_us": "CPU 均值 µs",
                "cpu_mean_ns_delta": "CPU 变化",
                "mib": "完整文件 MiB",
                "total_bytes_delta": "文件变化",
            },
            4,
            ("mean_us", "cpu_us", "mib"),
        )
        table(
            "回放逐轮",
            "单独测量 WriteTable · 每轮的计时、字节和核验记录",
            "每批 1,024 行。每行字节仅用测量期写出量除以测量行数。完整文件还包含打开、预热和关闭时的写出量。验证值 1 表示读回及页检查通过。",
            trials,
            {"phase": "实验组", "trial": "轮次 ID", "rep": "重复序号"}
            | REPLAY
            | {
                "wall_p95_ns": "墙钟 P95 ns",
                "wall_max_ns": "墙钟最大 ns",
                "cpu_p50_ns": "CPU P50 ns",
                "cpu_p95_ns": "CPU P95 ns",
                "cpu_p99_ns": "CPU P99 ns",
                "cpu_max_ns": "CPU 最大 ns",
                "close_cpu_ns": "Close CPU ns",
                "open_bytes": "打开字节",
                "warmup_bytes": "预热字节",
                "write_bytes": "测量字节",
                "close_bytes": "关闭字节",
                "total_bytes": "完整文件字节数",
                "verified": "验证",
            },
            3,
        )
        table(
            "页结构",
            "写后读回 · 各列实际使用的编码",
            "每种输入、输出、编码和压缩组合展示第一份文件，包含预热批。列块字节取自文件，字典和数据字节按解压后的页载荷统计。其他轮保留在 replay 各组的 pages 目录。",
            pages,
            {
                "input": "输入",
                "sink": "输出",
                "variant": "版本",
                "codec": "压缩",
                "column": "列名",
                "data_encoding": "数据页编码",
                "dictionary_encoding": "字典页编码",
                "dictionary_pages": "字典页数",
                "data_pages": "数据页数",
                "dictionary_values": "各字典取值数之和",
                "dictionary_bytes": "字典字节",
                "data_bytes": "数据字节",
                "chunk_bytes": "列块字节",
                "rows": "行数",
                "phase": "实验组",
                "trial": "轮次 ID",
            },
            4,
        )
        if stages:
            table(
                "阶段汇总",
                "独立诊断 · 每批 orders 的 WriteTable 时间分配",
                "固定采集输入，单独加入探针，每组汇合三轮的所有测量批。阶段时间按批平均，整批 P50 和 P99 按调用统计。每批写出字节包含页头。",
                stages,
                STAGE,
                2,
                ("mean_us", "prep_us", "dictionary_us", "data_us"),
            )
            table(
                "阶段逐轮",
                "各轮分段计时 · 与独立回放分开统计",
                "每列以第一次调用压缩器为分界。之前包括列准备与编码，之后包括压缩、页组织及写入。创建压缩器和释放 ZSTD 上下文单列。均值按批计算。",
                read(root / "stage_trials.csv"),
                {"trial": "轮次 ID", "rep": "重复序号"} | STAGE,
                4,
            )
            table(
                "阶段逐列",
                "各列时间分配 · 按批取均值",
                "从本列开始创建压缩器计到下一列开始创建压缩器，末列计到 WriteTable 返回。含列间交接。各列合计还要加上首列之前的批次开始时间才是整批均值。",
                read(root / "stage_columns.csv"),
                {"variant": "版本", "codec": "压缩", "column": "列名", "mean_us": "列均值 µs"}
                | {
                    k: v
                    for k, v in STAGE.items()
                    if k in ("codec_us", "prep_us", "dictionary_us", "data_us", "other_us", "write_us")
                },
                3,
                ("mean_us", "prep_us", "dictionary_us", "data_us"),
            )
        if rows:
            pairs = compare(rows)
            table(
                "共同达标对照",
                "相同目标速率 · 双方都通过检查的配对",
                "达标对数要求双方均通过速率检查。可比对数还要求双方都有该项观测。逐对计算 B 减 A，再取中位数，结果可能与两列中位数相减不同。",
                list(paired_medians(pairs)),
                {
                    "rate": "目标 / 秒",
                    "metric": "指标与单位",
                    "pairs": "总对数",
                    "passed_pairs": "达标对数",
                    "usable": "可比对数",
                    "a_median": "A 中位数",
                    "b_median": "B 中位数",
                    "difference_median": "配对差中位数",
                    "lower": "B 较小对数",
                    "higher": "B 较大对数",
                },
                2,
            )
            table(
                "服务逐轮",
                "完整服务 · 各轮延迟和文件核验",
                "核验数包括初始、预热、正式和保护期。逐笔延迟按计划序号取样。发送从实际调用前计，计划从预定时刻计。批写指对应批次返回，样本不足时分位数留空。",
                rows,
                ACCOUNT
                | {
                    "send_ok": "发送检查",
                    "rate_ok": "速率检查",
                    "warm": "预热 s",
                    "seconds": "正式窗 s",
                    "guard": "保护期 s",
                    "n": "计划条数",
                    "verified": "核验条数",
                    "recv_verified": "订单接收时间核验行数",
                }
                | LATENCY
                | {"name": "原始轮次"},
                4,
            )
            table(
                "速率与尾窗",
                "服务完成量 · 正式窗内的速度与窗尾未完结量",
                "偏离秒数指该秒偏离目标超过 1%。首尾迟到增量按最后一秒与第一秒中位数相减。发送达标后，还要整窗接收、更新、Add 速度都在目标 ±1% 内。",
                rows,
                ACCOUNT
                | {"send_ok": "发送检查", "rate_ok": "速率检查"}
                | RATES
                | {
                    "tail_add_ms": "末次发送到末次 Add ms",
                    "tail_write_ms": "末次发送到末次批写 ms",
                    "close_ms": "关闭 ms",
                    "tail_closed": "进入关闭时仍未批写条数",
                    "name": "原始轮次",
                },
                4,
                ("unfinished_book", "unfinished_added", "unfinished_written"),
            )
            table(
                "逐秒完成",
                "每秒完成量 · 检查整窗均值是否掩盖短期波动",
                "每段为一秒，按实际完成时刻归窗。批写成功量由本秒更新量加上秒初待批写量、再减去秒末待批写量得到。橙色表示该秒偏离目标超过 1%。",
                [{k: r[k] for k in ACCOUNT} | s for r in rows for s in r["per_second"]],
                ACCOUNT | {"second": "第几秒"} | {k: v for k, v in RATES.items() if k.endswith("_s")},
                4,
            )
            ws = book.get_worksheet_by_name("逐秒完成")
            ws.conditional_format(
                3,
                7,
                2 + sum(r["seconds"] for r in rows),
                11,
                {"type": "formula", "criteria": "=ABS(H4-$A4)*100>$A4", "format": warn},
            )
            table(
                "积压与交接",
                "各轮资源占用 · 在途量、入队阻塞与后台交接",
                "逐笔峰值含在途事件。端点峰值按 100 ms 采样。占窗时长与正式窗求交，批次调用分位按起点归窗。CPU 以一个逻辑核为 100%，允许总和超过 100%。",
                rows,
                ACCOUNT
                | {"rate_ok": "速率检查"}
                | PRESSURE
                | {"orders_bytes": "订单文件字节数", "parquet_bytes": "五文件字节数"}
                | {
                    "orders_write_ms": "订单写 ms",
                    "record_blocks": "Book 受阻次数",
                    "feed_blocks": "Feed 受阻次数",
                    "drain_n": "Drain 次数",
                    "orders_write_n": "订单写批数",
                    "tail_add_ms": "尾部 Add ms",
                    "name": "原始轮次",
                },
                4,
                ("drain_ms", "overlap_orders_ms"),
            )
            if (root / "by_file.csv").exists():
                files, plans, blocked = file_details(root, rows)
                file_cols = ACCOUNT | {"rate_ok": "速率检查", "file": "文件"}
                table(
                    "分文件写入",
                    "五个文件 · WriteTable 耗时、写出量与交接",
                    "文件行数和字节数覆盖整轮。调用数与分位按调用开始时间选取。占时按正式窗裁切。Drain 归给上一批文件。版本和压缩列表示订单配置，仅 orders 改变。",
                    files,
                    file_cols
                    | {
                        "calls": "批写次数",
                        "mean_us": "批写均值 µs",
                        "p99_us": "批写 P99 µs",
                        "write_ms": "窗内批写 ms",
                        "pct_of_window": "占正式窗 %",
                        "pct_of_write": "占全部批写 %",
                        "previous_drain_ms": "作为上批的 Drain ms",
                        "block_overlap_ms": "与 Book 受阻重合 ms",
                        "all_rows": "文件总行数",
                        "file_bytes": "完整文件字节数",
                        "name": "原始轮次",
                    },
                    4,
                    ("pct_of_window", "block_overlap_ms"),
                )
                table(
                    "计划与凑批",
                    "低负载诊断 · 从计划发送时刻到对应批次写完",
                    "计划间隔从本条计划发送计到该批末条的计划发送，可与处理重合。计划到回调含发送迟到及上游耗时，和 Book 更新到批写的口径不同。超 100 ms 也从计划发送起算。",
                    plans,
                    file_cols
                    | {
                        "rows": "正式窗条数",
                        "planned_span_mean_us": "计划间隔均值 µs",
                        "planned_span_p99_us": "计划间隔 P99 µs",
                        "planned_span_p999_us": "计划间隔 P99.9 µs",
                        "last_due_to_callback_mean_us": "末条计划到回调均值 µs",
                        "due_to_callback_mean_us": "计划到回调均值 µs",
                        "due_to_callback_p99_us": "计划到回调 P99 µs",
                        "due_to_callback_p999_us": "计划到回调 P99.9 µs",
                        "over_100ms": "计划到回调超 100 ms 条数",
                        "name": "原始轮次",
                    },
                    4,
                    ("planned_span_mean_us", "over_100ms"),
                )
                table(
                    "受阻交集",
                    "队列满时 · Book 受阻与后台批写的重合时间",
                    "仅计正式窗内推入 RecordQueue 受阻的时间。重合表示并发发生。批写前间隔从 Drain 返回计到后台 WriteTable 开始，含构建、交接和调度，按批写起点归窗。",
                    blocked,
                    ACCOUNT
                    | {
                        "rate_ok": "速率检查",
                        "record_block_ms": "Book 受阻 ms",
                        "block_in_write_ms": "与批写重合 ms",
                        "block_outside_write_ms": "与批写未重合 ms",
                        "pre_write_p50_us": "批写前 P50 µs",
                        "pre_write_p99_us": "批写前 P99 µs",
                        "pre_write_max_us": "批写前最大 µs",
                        "pre_write_over_1ms": "批写前超 1 ms 次数",
                        "name": "原始轮次",
                    },
                    4,
                    ("record_block_ms", "block_in_write_ms"),
                )
            table(
                "配对差值",
                "相同目标速率的每一对 · B 相对 A 的变化",
                "差值为 B 减 A，百分数相减得百分点。相对变化为差值除以 A，样本不足或分母非正时留空。未通过的配对保留诊断数据，不能用于达标条件下的收益结论。",
                pairs,
                {
                    "rate": "目标 / 秒",
                    "pair": "配对",
                    "order": "顺序",
                    "metric": "指标与单位",
                    "a": "基准 A",
                    "b": "候选 B",
                    "difference": "差值 B − A",
                    "relative_delta": "相对变化",
                    "passed": "配对检查",
                    "field": "字段",
                },
                4,
            )
            windows = [{k: r[k] for k in ACCOUNT} | w for r in rows for w in series[r["name"]]]
            table(
                "时序",
                "每 100 ms · 延迟、积压与交接",
                "延迟按计划序号划分。积压端点按实际时钟计数，峰值按逐笔时间戳计算。阻塞和交接时间裁切到所在窗口，起点相对正式窗起点。",
                windows,
                ACCOUNT | SERIES,
                4,
            )

        for name, path in charts.items():
            ws = book.add_worksheet(name)
            ws.hide_gridlines(2)
            ws.set_tab_color(BLUE)
            ws.set_zoom(90)
            ws.set_row(0, 28)
            ws.set_column(0, 0, 17)
            ws.write_url("A1", "internal:导读!A1", nav, "返回导读")
            ws.set_landscape()
            ws.fit_to_pages(1, 1)
            with Image.open(path) as im:
                scale = 1210 * im.info.get("dpi", (96, 96))[0] / (96 * im.width)
            ws.insert_image("A2", str(path), {"x_scale": scale, "y_scale": scale, "description": name})
        front.hide_gridlines(2)
        front.set_zoom(90)
        front.set_column(0, 0, 18)
        front.set_column(1, 1, 54)
        front.set_column(2, 2, 21)
        front.set_column(3, 3, 32)
        front.set_default_row(29)
        front.set_row(0, 39)
        front.merge_range("A1:D1", "qbook    /    orders.parquet    /    列编码与压缩实验", title)
        front.set_row(1, 42)
        checks = sum(r["send_ok"] and r["rate_ok"] for r in rows)
        tag = f"服务 {checks} / {len(rows)} 轮同时通过发送和速率检查。" if rows else "当前仅汇总独立回放。"
        front.merge_range(
            "A2:D2",
            f"共 {len(trials)} 轮独立回放，按输入、输出和写入方案分为 {len(summary)} 组。{tag}"
            "点击下方蓝色链接查看数字或静态图。",
            sub,
        )
        front.write_row("A3", ["数据表", "如何阅读", "图表", "对应图片"], header)
        for column, items in [(0, links), (2, {k: v.name for k, v in charts.items()})]:
            for i, (name, label) in enumerate(items.items(), 3):
                front.write_url(i, column, f"internal:{name}!A1", nav, name)
                front.write(i, column + 1, label, sub)
        i = 4 + max(len(links), len(charts))
        front.merge_range(i, 0, i, 3, "列编码与计量口径", header)
        notes = {
            "V3 基准": "全部列使用字典编码。服务实验的前台空闲时执行 PAUSE，后台接手满批写入，各文件共用一个交接位置。",
            "V4 四列": "seq、event_ns、recv_ns、order_id 关闭字典并使用 PLAIN。其他列沿用 V3。",
            "Delta": "DELTA_BINARY_PACKED 对相邻整数的差值编码。seq 是序列号，event_ns 是交易所时间，recv_ns 是本机接收时间。",
            "字节流拆分": "BYTE_STREAM_SPLIT 将相同字节位置排在一起，原始整数仍可完整还原。",
            "时间与资源": "墙钟记录调用实际经过时间，CPU 记录线程占用处理器的时间。回放时 CPU 计时包在墙钟计时外侧，包含两次读取墙钟的开销，所以数值可能略高。",
            "完成边界": "Add 返回、对应的 WriteTable 返回和整个文件关闭是不同的完成条件。这里没有测试断电后文件是否仍完整。",
            "输入与输出": "采集组回放同一份服务订单，扰动组改变时钟间隔、价格与编号分布。内存组写入预分配的 Arrow 缓冲区。",
        }
        for j, (name, note) in enumerate(notes.items(), i + 1):
            front.set_row(j, 34)
            front.write(j, 0, name, header)
            front.merge_range(j, 1, j, 3, note, sub)
        front.fit_to_pages(1, 1)
    return pending.replace(target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--replay-only", action="store_true", help="仅生成回放图表，供选择候选版本")
    args = parser.parse_args()
    root = args.root.resolve()
    summary, trials, pages = replay(root)
    rows, series = ([], {}) if args.replay_only else service(root)
    configure()
    charts = replay_charts(root, summary)
    stages = []
    if rows:
        charts.update(service_charts(root, rows, series))
        if (root / "stage_summary.csv").exists():
            stages = read(root / "stage_summary.csv")
            charts["阶段图"] = root / "stage.png"
            charts["逐列图"] = root / "stage_columns.png"
        if (root / "overview.png").is_file():
            charts = {"总览图": root / "overview.png"} | charts
        if (root / "by_file.png").is_file():
            charts["按文件图"] = root / "by_file.png"
        if (root / "fill.png").is_file():
            charts["凑批图"] = root / "fill.png"
    path = workbook(root, summary, trials, pages, stages, rows, series, charts)
    print(f"{len(trials)} 轮回放，{len(rows)} 轮服务，{len(charts)} 张图，{path}")


if __name__ == "__main__":
    main()
