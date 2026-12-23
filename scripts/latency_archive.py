"""校验重绘所需的逐轮摘要，只处理当前程序刚生成且校验通过的指定轮次。"""

import json, hashlib
from pathlib import Path
from xml.etree import ElementTree as ET
from latency_analysis import archive, check
from writer_plot import preview


def compact(d):
    m = archive(d)
    if m["status"] != "OK" or (d / "cleanup.json").exists():
        return
    check(not d.is_symlink() and m["trial"] == d.name, "目录身份")
    control = m["kind"] == "base"
    if m["kind"] != "cal":
        check(
            (d / "verified").exists()
            and int((d / "verified").read_text())
            == 100000 + m["rate"] * sum(m[k] for k in ("warm", "seconds", "guard")),
            "读回未通过",
        )
    if m["kind"] == "profile":
        if (d / "perf.data").exists():
            h = json.loads((d / "hotspots.json").read_text())
            if h["lost"] != 0 or not h["samples"]:
                return
            ET.parse(d / "flame.svg")
    if "market" in m["stats"]:
        st = m["stats"]["market"]
        check(
            sum(m["hist"]["counts"]) == st["n"] == m["rate"] * m["seconds"], "分布数量"
        )
        check(
            m["cdf"]["x"][0] == st["min"] and m["cdf"]["x"][-1] == st["max"], "分布边界"
        )
        if (
            (st["p99"] or 0) > 1000
            or st["max"] > 100000
            or m["stats"]["add"]["max"] > 100000
        ):
            return
    if not control:
        view = dict(
            trial=d.name,
            status=m["status"],
            added=m.get("added_s", m["sent_s"]),
            output_windows=m.get("added_windows", m["sent_windows"]),
            queue=[x[0] for x in m.get("queue", [[0, 0]])],
            component_p99_us=[
                x["p99"] for x in m.get("series", []) if x["p99"] != None
            ],
        )
        svg = (
            preview(view)
            .replace("Component P99 (µs)", "Book P99 (µs)")
            .replace(
                "Completed / s", "Sent / s" if m["kind"] == "cal" else "Writer Add / s"
            )
        )
        ET.fromstring(svg)
        (d / "preview.svg").write_text(svg)
    # 不匹配任意文件名，只清理已知输出并拒绝目录外路径。
    files = [
        d / f
        for f in [
            "send.bin",
            "add.bin",
            "index.bin",
            "final.txt",
            "perf.data",
            "waits.csv",
        ]
        + [f"t{i}.bin" for i in range(2, 17)]
    ]
    if m["kind"] != "cal":
        for name in ("orders", "trades", "cancels", "books", "levels"):
            (item,) = list(d.glob("parquet/*/" + name + ".parquet"))
            files.append(item)
    files = [f for f in files if f.is_file()]
    check(
        all(
            not x.is_symlink() and x.resolve().is_relative_to(d.resolve())
            for x in files
        ),
        "清理路径无效",
    )
    sizes = {str(x.relative_to(d)): x.stat().st_size for x in files}
    for f in files:
        f.unlink()
    (d / "cleanup.json").write_text(json.dumps(sizes))


if __name__ == "__main__":
    import sys

    root = Path(sys.argv[1])
    check(
        (root / "pilot-environment.json").is_file()
        and (root / "report.html").is_file(),
        "需要已生成报告的实验目录",
    )
    for entry in root.glob("*/summary.json"):
        compact(entry.parent)
