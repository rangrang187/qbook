"""用单独的实验副本计时前台在 Flush 中的 Drain，区分后台忙和前台等。"""

import csv
import json
from pathlib import Path


def instrument(src):
    from parallel import _once

    # 两个线程各自写自己的数组。Flush 按调用顺序交接，join 后按序配对。
    src = _once(
        src,
        "size_t span_count;",
        """size_t span_count;
Span drains[200000];
size_t drain_count;""",
    )
    src = _once(
        src,
        "  if (study_) study_->Drain();\n  const auto rows",
        """
  if (study_) {
    if (drain_count == 200000) throw std::runtime_error("交接时间戳已满");
    const auto begin = e2e::Now();
    study_->Drain();
    drains[drain_count++] = {begin, e2e::Now()};
  }
  const auto rows""",
    )
    return _once(
        src,
        "void SaveWriteTimes() {",
        r"""void SaveWriteTimes() {
  auto drain = e2e::Output("drain.csv");
  drain << "start,end\n";
  for (size_t i=0; i<drain_count; ++i) drain<<drains[i].start<<','<<drains[i].end<<'\n';
  drain.close();""",
    )


def analyze(d):
    import numpy as np
    from idle import _overlap
    from latency_analysis import stats

    m = json.loads((d / "summary.json").read_text())
    spans, writes = (
        np.loadtxt(d / f"{key}.csv", delimiter=",", skiprows=1, dtype="i8", ndmin=2)
        for key in ("drain", "write")
    )
    with (d / "batches.csv").open() as f:
        batches = list(csv.DictReader(f))
    assert len(spans) == len(writes) == len(batches)
    assert np.all(spans[:, 0] <= spans[:, 1]) and np.all(spans[:, 1] <= writes[:, 0])
    assert np.all(writes[:-1, 1] <= spans[1:, 1])
    assert np.all(writes[:, 1] <= np.array([int(b["time"]) for b in batches]))
    rate, warm, sec = m["rate"], m["warm"], m["seconds"]
    start = int((d / "origin").read_text()) + warm * 10**9
    stop = start + sec * 10**9
    # 只选完整时间窗内开始的调用，重叠时长则在窗口两端裁切。
    ids = np.flatnonzero((spans[:, 0] >= start) & (spans[:, 0] < stop))
    assert ids[0] > 0
    delays = spans[ids, 1] - spans[ids, 0]
    coincident = np.maximum(
        0,
        np.minimum(spans[ids, 1], writes[ids - 1, 1])
        - np.maximum(spans[ids, 0], writes[ids - 1, 0]),
    )
    total = np.maximum(
        0, np.minimum(spans[:, 1], stop) - np.maximum(spans[:, 0], start)
    ).sum()
    # 在队列里等待的每条消息，与前台 Drain 区间求交。不能把后台在写等同于前台阻塞。
    cut = slice(warm * rate, (warm + sec) * rate)
    after, pop = (np.memmap(d / f"t{key}.bin", "<i8", "r")[cut] for key in (11, 12))
    begin = np.minimum(after, pop)
    wait = pop - begin
    shared = _overlap(spans, begin, pop)
    assert np.all((shared >= 0) & (shared <= wait))
    slow = wait > 100000
    tail = wait >= round(m["stats"]["queue"]["p999"] * 1000)
    result = dict(
        name=d.name,
        rate=rate,
        version="V3" if m["kind"] == "combo" else "V2",
        n=m["n"],
        verified=m["verified"],
        rate_ok=m["rate_ok"],
        calls=len(ids),
        over_100us=int(sum(delays > 100000)),
        during_previous_write=int(sum(coincident > 0)),
        drain_pct=100 * int(total) / (sec * 10**9),
        drain_p99_us=stats(delays)["p99"],
        slow_queue_gt100us=int(sum(slow)),
        slow_overlaps_drain=int(sum(shared[slow] > 0)),
        queue_p999_us=m["stats"]["queue"]["p999"],
        tail_count=int(tail.sum()),
        tail_overlaps_drain=int(sum(shared[tail] > 0)),
        slow_wait_sum_us=int(wait[slow].sum()) / 1000,
        slow_in_drain_us=int(shared[slow].sum()) / 1000,
    )
    with (d / "handoff.csv").open("w", newline="") as f:
        out = csv.writer(f)
        out.writerow(
            ["start_us", "previous", "next", "drain_us", "in_previous_write_us"]
        )
        for i, delay, part in zip(ids, delays, coincident):
            out.writerow(
                [
                    (spans[i, 0] - start) / 1000,
                    batches[i - 1]["file"],
                    batches[i]["file"],
                    delay / 1000,
                    part / 1000,
                ]
            )
    return result


def main():
    import run
    import reduce

    root = run.out
    run.out = root / "handoff"
    run.out.mkdir(exist_ok=True)
    run.build = run.build / "drain"
    rows = []
    for rate, kinds in [(100000, ("async", "combo")), (1250000, ("combo", "async"))]:
        for kind in kinds:
            name = f"drain-{rate}-{kind}"
            d = run.out / name
            assert (run.build / "study/study").is_file()
            if not d.exists():
                run.trial(name, kind, rate, 1, 2, 1, stride=1, phase="probe")
            if not (d / "detail.json").exists():
                reduce.process(d, clean=False)
                row = analyze(d)
                (d / "detail.json").write_text(json.dumps(row, indent=2))
                reduce.compact(d)
            rows.append(json.loads((d / "detail.json").read_text()))
            print(rows[-1], flush=True)
    with (root / "handoff.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def plot(root):
    """以有序批次回调配对，选出低速组合版和前一次写入确有重合的最长 Drain。"""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    def read(d, name):
        with (d / name).open() as f:
            return list(csv.DictReader(f))

    folder = root / "handoff"
    d = folder / "drain-100000-combo"
    a, b = [
        np.loadtxt(d / name, delimiter=",", skiprows=1, dtype="i8")
        for name in ("drain.csv", "write.csv")
    ]
    files = [x["file"].split(".")[0] for x in read(d, "batches.csv")]
    origin = int((d / "origin").read_text()) + 10**9
    assert len(a) == len(b) == len(files)
    # 以批次序号核对固定比例下的周期，不把 20,480 条的理论间隔当成实测值。
    with (root / "collisions.csv").open("w", newline="") as f:
        out = csv.writer(f)
        out.writerow(
            [
                "start_ms",
                "gap_ms",
                "previous",
                "next",
                "trade_batch",
                "cancel_batch",
                "drain_us",
                "overlap_us",
            ]
        )
        counts = {"trades": 0, "cancels": 0}
        prev = None
        for j, (ts, end) in enumerate(a):
            if files[j] in counts:
                counts[files[j]] += 1
            if origin <= ts < origin + 2 * 10**9 and end - ts > 100000 and j:
                overlap = max(0, min(end, b[j - 1, 1]) - max(ts, b[j - 1, 0]))
                out.writerow(
                    [
                        (ts - origin) / 1e6,
                        (ts - prev) / 1e6 if prev is not None else "",
                        files[j - 1],
                        files[j],
                        counts["trades"],
                        counts["cancels"],
                        (end - ts) / 1000,
                        overlap / 1000,
                    ]
                )
                prev = ts
    candidates = (
        np.flatnonzero(
            (a[1:, 0] >= origin)
            & (a[1:, 0] < origin + 2 * 10**9)
            & (a[1:, 0] < b[:-1, 1])
        )
        + 1
    )
    if not len(candidates):
        print("未观测到与上次写入重叠的交接，跳过示例图")
        return
    i = candidates[np.argmax(a[candidates, 1] - a[candidates, 0])]
    tref = b[i - 1, 0]
    rows = [
        ("Background", files[i - 1], *b[i - 1]),
        ("Foreground", "Drain", *a[i]),
        ("Background", files[i], *b[i]),
    ]
    with (root / "example.csv").open("w", newline="") as f:
        out = csv.writer(f)
        out.writerow(
            [
                "thread",
                "operation",
                "start_us",
                "end_us",
                "duration_us",
                "relative_to_window_us",
            ]
        )
        for lane, name, t, u in rows:
            out.writerow(
                [
                    lane,
                    name,
                    (t - tref) / 1000,
                    (u - tref) / 1000,
                    (u - t) / 1000,
                    (t - origin) / 1000,
                ]
            )

    ink, slate, teal, gold, blue = "#152F48", "#4D657D", "#007D78", "#B74918", "#365C9E"
    fig = plt.figure(figsize=(14, 8.1), facecolor="white")

    def text(x, y, s, size=11, col=ink, bold=False):
        fig.text(x, y, s, fontsize=size, color=col, weight="bold" if bold else "normal")

    text(
        0.055,
        0.946,
        "QBOOK    /    WRITER    /    V3     •     PAUSE + PARALLEL    /    DIAGNOSTIC ONLY",
        10,
        teal,
        True,
    )
    text(
        0.055,
        0.886,
        "When the next batch is ready before the worker is free",
        23,
        ink,
        True,
    )
    text(
        0.055,
        0.842,
        f"100,000 events/s    •    Longest foreground Drain overlapping the previous WriteTable    •    Timeline starts {(tref-origin)/1e6:,.3f} ms into the measured window.",
        11,
        slate,
    )
    ax = fig.add_axes((0.185, 0.59, 0.76, 0.19))
    total = (b[i, 1] - tref) / 1e3
    ax.set(xlim=(-total * 0.015, total * 1.015), ylim=(-0.55, 1.55))
    ax.set_yticks(
        [1, 0], ["Background write", "Foreground wait"], fontsize=12, weight="bold"
    )
    ax.set_axisbelow(True)
    ax.grid(axis="x", color="#DFE7EC")
    ax.spines[:].set_visible(False)
    ax.tick_params(colors=slate, length=0, pad=8)
    ax.set_xlabel(
        "Time since start of the first WriteTable (µs)", color=slate, labelpad=7
    )
    for (lane, name, t, u), color in zip(rows, (blue, gold, teal)):
        y = int(lane == "Background")
        x = (t - tref) / 1000
        width = (u - t) / 1000
        ax.barh(y, width, left=x, height=0.54, color=color)
        label = f"{name}    {width:,.3f} µs"
        if width > 0.23 * total:
            ax.text(
                x + width / 2,
                y,
                label,
                ha="center",
                va="center",
                fontsize=11,
                color="white",
                weight="bold",
            )
        else:
            ax.text(
                x + width / 2,
                y + 0.32,
                label,
                ha="center",
                va="bottom",
                fontsize=9,
                color=ink,
            )
    ov = (b[i - 1, 1] - a[i, 0]) / 1000
    text(
        0.055,
        0.471,
        f"The foreground enters Drain at {(a[i,0]-tref)/1000:,.3f} µs. Its wait overlaps the previous write for {ov:,.3f} µs.",
        13,
        ink,
        True,
    )
    text(
        0.055,
        0.432,
        "Each dot below is one handoff. The percentage is time spent inside Drain across the 2 s window, including time off CPU.",
        11,
        slate,
    )
    for j, rate in enumerate([100000, 1250000]):
        d = folder / f"drain-{rate}-combo"
        m = json.loads((d / "detail.json").read_text())
        x, y = np.loadtxt(
            d / "handoff.csv", delimiter=",", skiprows=1, usecols=(0, 3), unpack=True
        )
        ax = fig.add_axes((0.095 + 0.482 * j, 0.127, 0.372, 0.19))
        ax.spines[:].set_visible(False)
        ax.grid(color="#E6EDF3")
        ax.set_axisbelow(True)
        ax.set_yscale("log")
        ax.scatter(
            x / 1e6,
            np.maximum(y, 0.001),
            s=10,
            alpha=0.7,
            color=np.where(y > 100, gold, blue),
            lw=0,
        )
        ax.axhline(100, color=gold, linestyle="--", lw=1)
        ax.set(
            xlim=(0, 2),
            xticks=[0, 0.5, 1, 1.5, 2],
            ylim=(0.001, max(3000, y.max() * 1.2)),
        )
        ax.set_title(
            f"{rate:,} events/s     •     {m['drain_pct']:.2f}% in Drain",
            color=ink,
            weight="bold",
            pad=11,
        )
        ax.set_xlabel("Time (s)", color=slate)
        ax.set_ylabel("Drain (µs, log)", color=slate)
        ax.tick_params(colors=slate, length=0, pad=6)
        ax.minorticks_off()
        if j == 0 and (y > 100).sum() >= 2:
            gap = np.median(np.diff(x[y > 100])) / 1000
            ax.text(
                0.5,
                0.52,
                f"Median gap between orange dots   {gap:.3f} ms",
                transform=ax.transAxes,
                ha="center",
                color=gold,
                fontsize=10,
            )
    text(
        0.055,
        0.024,
        "Orange dots exceed 100 µs. One extra instrumented run per rate. Drain covers waiting for a free slot and checking worker status.",
        10,
        slate,
    )
    fig.savefig(root / "handoff.png", dpi=150)
    plt.close(fig)


if __name__ == "__main__":
    import os
    import sys

    if sys.argv[1:] != ["--plot"]:
        main()
    plot(Path(os.environ["QW_RESULTS"]))
