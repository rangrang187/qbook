"""用同目录的两组逐轮结果重绘。各轮独立统计后再取中位数。"""
import csv
from pathlib import Path
from statistics import median

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

folder = Path(__file__).resolve().parent


def measure(file, field, value, keys):
    with (folder / file).open(encoding="utf-8", newline="") as stream:
        rows = [r for r in csv.DictReader(stream) if r[field] == value]
    if len(rows) != 3 or not all(r["status"] == "OK" and int(r["rate"]) == 100000 for r in rows):
        raise ValueError(f"请检查 {file} 中 {value} 的轮次和输入速率")
    return [median(float(r[k]) for r in rows) for k in keys]


def render():
    fig = plt.figure(figsize=(11, 5.9), facecolor="white")
    ink, muted, grid = "#112E47", "#48647A", "#DCE6ED"
    colors = ["#456685", "#007D72"]
    fig.text(.05, .91, "Qbook   /   Two latency experiments", fontsize=20, weight="bold", color=ink)
    fig.text(.05, .85, "100,000 MBO events/s    ·    local TCP    ·    medians of three runs per setting", fontsize=11, color=muted)
    sets = [
        ("Feed receive → book update", "book.csv", "version", ("V0", "V2"),
         ("Sleep", "PAUSE"), ("mean_us", "p99_us", "book_cpu"), "Book CPU", (100, 180, 115)),
        ("Actual send → book update", "receive.csv", "mode", ("standard", "low_latency"),
         ("Standard", "Low latency"), ("send_book_mean_us", "send_book99_us", "receiver_cpu"),
         "Receiver process CPU", (20, 35, 350)),
    ]
    for i, (title, file, field, modes, labels, keys, cpu, limits) in enumerate(sets):
        left = .05 + .477 * i
        fig.text(left, .75, title, color=ink, weight="bold", fontsize=13)
        results = [measure(file, field, m, keys) for m in modes]
        for j, metric in enumerate(("Mean latency", "P99 latency", cpu)):
            bottom = .548 - .197 * j
            ax = fig.add_axes([left, bottom, .421, .124])
            ax.set(xlim=(-.43, 1.44), ylim=(-.55, 1.55))
            ax.axis("off")
            ax.text(-.43, 1.76, metric, weight="bold", size=10, color=muted)
            for k, values in enumerate(results):
                val = values[j]
                ax.text(-.43, 1-k, labels[k], va="center", color=ink, size=10)
                ax.barh(1-k, 1, height=.42, color=grid)
                ax.barh(1-k, val/limits[j], height=.42, color=colors[k])
                label = f"{val:.3f} µs" if j < 2 else f"{val:.1f}%"
                ax.text(1.44, 1-k, label, ha="right", va="center", size=10, color=colors[k], weight="bold")
    fig.text(.05, .055, "Compare bars within each pair only. Each pair starts at zero. 100% CPU = one logical CPU.", fontsize=10, color=muted)
    fig.savefig(folder / "latency.png", dpi=160)
    plt.close(fig)


if __name__ == "__main__":
    render()
