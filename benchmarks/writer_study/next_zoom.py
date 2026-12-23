"""对长测中超过 20 ms 的批写，保留附近 1 ms 的计数与尾部。仅在计时和停机结束后执行。"""

import csv
import gzip

import numpy as np
from combo_audit import need, rows
from next_audit import write


def save(folder, m, t0, start, stop):
    if m["phase"] not in ("steady", "recheck"):
        return
    intervals = []
    for u, v in zip(start, stop):
        if v - u < 20_000_000 or u < t0 or u >= t0 + 60 * 10**9:
            continue
        lo = max(0, (int(u) - t0) // 100_000_000 * 100 - 100)
        hi = min(60000, (int(v) - t0) // 100_000_000 * 100 + 500)
        if intervals and intervals[-1][1] >= lo:
            intervals[-1][1] = max(hi, intervals[-1][1])
        else:
            intervals.append([lo, hi])
    if not intervals:
        return

    def arr(name, kind="<i8"):
        return np.memmap(folder / (name + ".bin"), kind, mode="r")

    recv, book, send, raw = arr("t2"), arr("t10"), arr("send").reshape(-1, 2)[:, 1], arr("add", "<u8")
    rate = m["rate"]
    chunk = rate // 1000
    need(rate == 1_250_000 and m["seconds"] == 60 and m["burst"] == 0, "局部诊断要求均匀 125 万长测")
    with (folder / "zoom.csv").open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        out.writerow(
            [
                "name",
                "start_ms",
                "sent",
                "received",
                "updated",
                "added",
                "end_received_not_updated",
                "end_updated_not_added",
                "market_p99_us",
                "market_max_us",
                "over_1ms",
            ]
        )
        for lo, hi in intervals:
            for first in range(lo, hi, 100):
                last = min(first + 100, hi)
                left = first * chunk + rate * m["warm"]
                right = last * chunk + rate * m["warm"]
                edges = np.arange(first, last + 1) * 10**6 + t0
                counts = [np.searchsorted(x, edges) for x in (send, recv, book)]
                # Add 时间戳的最高两位记录了文件类型。避免为整轮复制数百 MB。
                lower = max(0, left - rate)
                upper = min(len(raw), right + rate)
                while lower and int(raw[lower]) & ((1 << 62) - 1) >= edges[0]:
                    lower = max(0, lower - rate)
                while upper < len(raw) and int(raw[upper - 1]) & ((1 << 62) - 1) < edges[-1]:
                    upper = min(len(raw), upper + rate)
                add = (raw[lower:upper] & ((1 << 62) - 1)).view("<i8")
                counts.append(np.searchsorted(add, edges) + lower)
                delta = np.diff(counts, axis=1)
                v = (book[left:right] - recv[left:right]).reshape(-1, chunk)
                idx = (chunk * 99 + 99) // 100 - 1
                p99 = np.partition(v, idx, axis=1)[:, idx]
                for i, j in enumerate(range(first, last)):
                    out.writerow(
                        [
                            m["name"],
                            j,
                            *delta[:, i],
                            counts[1][i + 1] - counts[2][i + 1],
                            counts[2][i + 1] - counts[3][i + 1],
                            p99[i] / 1000,
                            v[i].max() / 1000,
                            (v[i] > 1000000).sum(),
                        ]
                    )


def render(root, data):
    from next_plots import GOLD, LINE, PLUM, TEAL, collect, finish, page

    entries, bins, details, exposure = [], [], {}, []
    for x in data:
        if x["phase"] not in ("steady", "recheck"):
            continue
        path = root / "trials" / x["name"]
        origin = int(rows(path / "publisher.csv")[0]["origin"]) + x["warm"] * 10**9
        full = {
            q: [(int(r["begin"]), int(r["end"])) for r in rows(path / (q + "_blocks.csv"))]
            for q in ("record", "feed")
        }
        series = collect(path / "series.csv")
        # 把跨窗批写按实际覆盖切开。最大耗时是重叠批次的完整时长，不把它当成窗内占用。
        span = 100_000_000
        windows = [
            dict(
                name=x["name"],
                start_ms=int(v["start_ms"]),
                market_p999_us=float(v["market_p999_us"]),
                over_1ms=int(v["over_1ms"]),
                writer_p999_us=float(v["writer_p999_us"]),
                front_wait_ms=float(v["blocked_ms"]),
                record_full_ms=0.0,
                feed_full_ms=0.0,
                write_ms=0.0,
                longest_write_ms=0.0,
                calls_overlapping=0,
                calls_over_1ms=0,
                calls_over_5ms=0,
            )
            for v in series
        ]

        def each(lo, hi):
            for j in range(
                max(0, (lo - origin) // span), min(len(windows), (hi - origin - 1) // span + 1)
            ):
                w = origin + j * span
                yield windows[j], (min(w + span, hi) - max(w, lo)) / 1e6

        for q, blocks in full.items():
            for a, b in blocks:
                for rec, dt in each(a, b):
                    rec[q + "_full_ms"] += dt
        with gzip.open(path / "groups.csv.gz", "rt") as f:
            for item in csv.DictReader(f):
                a, b = int(item["write"]), int(item["end"])
                for rec, dt in each(a, b):
                    rec["write_ms"] += dt
                    rec["calls_overlapping"] += 1
                    rec["calls_over_1ms"] += int(b - a > 10**6)
                    rec["calls_over_5ms"] += int(b - a > 5 * 10**6)
                    rec["longest_write_ms"] = max(rec["longest_write_ms"], (b - a) / 1e6)
                if b - a < 20_000_000 or not origin <= a < origin + x["seconds"] * 10**9:
                    continue
                out = dict(
                    name=x["name"],
                    file=item["file"],
                    rows=int(item["rows"]),
                    begin_ms=(a - origin) / 1e6,
                    end_ms=(b - origin) / 1e6,
                    duration_ms=(b - a) / 1e6,
                )
                for q, wall_blocks in full.items():
                    # 第一次满队列重试可早于批写开始，延时为负数时该重试已在进行。
                    at = next((lo for lo, hi in wall_blocks if lo < b and hi > a), None)
                    out[q + "_full_ms"] = (at - origin) / 1e6 if at is not None else None
                    out["delay_to_" + q + "_full_ms"] = (at - a) / 1e6 if at is not None else None
                entries.append(out)
        for rec, v in zip(windows, series, strict=True):
            need(abs(rec["write_ms"] - float(v["writing_ms"])) < 1e-6, "批写窗口复核失败")
            for k in ("record_full_ms", "feed_full_ms", "write_ms"):
                rec[k] = round(rec[k], 6)
        for q in full:
            need(
                abs(sum(rec[q + "_full_ms"] for rec in windows) - x[q + "_block_ms"]) < 1e-5,
                "队列满窗口复核失败",
            )
        exposure.extend(windows)
        if not (path / "zoom.csv").is_file():
            continue
        samples = collect(path / "zoom.csv")
        need(
            len(samples) % 100 == 0 and len(set(v["start_ms"] for v in samples)) == len(samples),
            "毫秒窗口缺失或重复",
        )
        for i in range(0, len(samples), 100):
            seq = samples[i : i + 100]
            start = int(seq[0]["start_ms"])
            current = series[start // 100]
            need(
                start == int(current["start_ms"])
                and all(
                    r["name"] == x["name"] and int(r["start_ms"]) == start + j
                    for j, r in enumerate(seq)
                ),
                "窗口归属不符",
            )
            need(
                sum(int(v["over_1ms"]) for v in seq) == int(current["over_1ms"]), "毫秒慢行情计数不符"
            )
            need(int(seq[-1]["end_updated_not_added"]) == int(current["end_unadded"]), "积压计数不符")
        bins.extend(samples)
        details[x["name"]] = samples
    if exposure:
        write(root / "windows.csv", exposure)
    if entries:
        for e in entries:
            # “回落”按两个在途计数连续五个毫秒末均低于 100 条，记录第五个毫秒末。
            # 各列是相邻阶段的完成数差，包含处理中事件，不能当作精确队列长度。
            e["recovery_after_start_ms"] = None
            e["recovery_after_end_ms"] = None
            streak = 0
            last = None
            for z in details.get(e["name"], []):
                t = int(z["start_ms"]) + 1
                if t <= e["end_ms"]:
                    continue
                if last != t - 1:
                    streak = 0
                last = t
                if int(z["end_received_not_updated"]) < 100 and int(z["end_updated_not_added"]) < 100:
                    streak += 1
                else:
                    streak = 0
                if streak >= 5:
                    e["recovery_after_start_ms"] = round(t - e["begin_ms"], 6)
                    e["recovery_after_end_ms"] = round(t - e["end_ms"], 6)
                    break
        write(root / "delays.csv", entries)
    if not bins:
        return
    write(root / "zoom.csv", bins)
    targets = [
        r
        for r in entries
        if r["name"] in details
        and r["delay_to_record_full_ms"] is not None
        and r["delay_to_feed_full_ms"] is not None
    ]
    if not targets:
        return
    targets = sorted(
        sorted(targets, key=lambda r: -r["duration_ms"])[:2], key=lambda r: (r["name"], r["begin_ms"])
    )
    fig = page(
        "21    放大批写停顿",
        "从后台批写开始，到两条队列先后积压",
        "每秒 125 万条  ·  选取两条队列都出现重试的长批写，最多展示两次  ·  浅色背景为 WriteTable 执行区间",
        "上图按完成数相减，含处理中记录。两组积压连续 5 个毫秒末均低于 100 条时标记回落。下图按计划发送时刻分组，每点 1,250 条。",
    )
    for j, r in enumerate(targets):
        start, duration = r["begin_ms"], r["duration_ms"]
        right = max(250, duration + 115)
        points = [p for p in details[r["name"]] if -12 <= int(p["start_ms"]) - start <= right + 1]
        need(len(points) > 0, "长批写附近无数据")
        w = 0.394 if len(targets) == 2 else 0.84
        left = 0.09 + 0.466 * j
        top = fig.add_axes([left, 0.522, w, 0.205])
        bottom = fig.add_axes([left, 0.174, w, 0.205])
        begin = np.array([int(p["start_ms"]) - start for p in points])
        for ax in (top, bottom):
            ax.axvspan(0, duration, color="#fff1da", zorder=0)
            ax.grid(color=LINE)
            ax.set_xlim(-10, right)
            ax.set_ylim(bottom=0)
        trial = ("首次" if r["name"].startswith("steady") else "补测") + (
            "组合版" if "E_4" in r["name"] else " V9"
        )
        top.set_title(f"{trial}  ·  第 {start / 1000:.3f} 秒  ·  {r['file']}  {duration:.2f} ms")
        top.set_ylabel("积压（条）")
        top.set_ylim(0, 18000)
        top.set_yticks([0, 8192, 16384], ["0", "8,192", "16,384"])
        top.plot(
            begin + 1,
            [int(p["end_updated_not_added"]) for p in points],
            color=GOLD,
            lw=2,
            label="已更新，等待 Writer Add",
        )
        top.plot(
            begin + 1,
            [int(p["end_received_not_updated"]) for p in points],
            color=TEAL,
            lw=2,
            label="已接收，等待订单簿更新",
        )
        reset = r["recovery_after_start_ms"]
        if reset is not None and reset <= right:
            top.axvline(reset, color=PLUM, ls="--", lw=1)
            top.text(
                reset - 32,
                6800,
                f"回落  +{reset:.1f} ms",
                ha="right",
                va="center",
                color=PLUM,
                fontsize=10.5,
                backgroundcolor="white",
            )
        if not j:
            fig.legend(
                *top.get_legend_handles_labels(),
                frameon=False,
                ncol=2,
                fontsize=11,
                loc="upper right",
                bbox_to_anchor=(0.97, 0.98),
            )
        delay_record = r["delay_to_record_full_ms"]
        delay_feed = r["delay_to_feed_full_ms"]
        bottom.set_title(
            f"Record 队列满 {delay_record:+.2f} ms   ·   Feed 队列满 {delay_feed:+.2f} ms",
            fontsize=12,
        )
        bottom.set_ylabel("行情更新 P99（ms）")
        bottom.set_xlabel("距本批写入开始（ms）")
        bottom.plot(begin + 0.5, [float(p["market_p99_us"]) / 1000 for p in points], color=PLUM, lw=2)
        peak = max(float(p["market_p99_us"]) / 1000 for p in points)
        bottom.set_ylim(bottom=0, top=peak * 1.12 + 0.0001)
        bottom.text(
            0.965, 0.86, f"最高  {peak:.2f} ms", color=PLUM, ha="right", transform=bottom.transAxes
        )
    finish(root, fig, "21_stalls")
