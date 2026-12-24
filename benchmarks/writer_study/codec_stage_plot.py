"""按实际压缩页的种类，展示计时变化和逐列开销。"""

from math import isclose

from codec_charts import BLUE, GREEN, INK, LINE, MUTED, ORANGE, Chart, configure
from stage_reduce import rows
from stage_report import FIELDS


def plot(root, stages):
    configure()
    data = rows(root / "stage_summary.csv")
    levels = {r["codec"]: r["level"] for r in rows(root / "capabilities.csv")}
    a, b = data[0], data[-1]

    def label(row):
        return f"{row['variant']} · ZSTD {levels[row['codec']]}"

    assert a["variant"] == "V3" and len(data) >= 2
    for r in data:
        assert isclose(sum(float(r[k + "_us"]) for k in stages), float(r["mean_us"]))
    title = "每批 1,024 条订单，哪些步骤省下了时间？"
    chart = Chart(
        605,
        "批写拆解",
        f"文件回放    /    每组 {int(a['n']):,} 批    /    独立探针计时",
        title,
        f"从 WriteTable 开始到返回。蓝色为 {label(a)}，绿色为 {label(b)}。每行是一个阶段的平均用时，条形从零开始，共用同一尺度。",
    )
    items = [(s + "_us", name) for s, name in stages.items()]
    maxv = max(float(r[k]) for k, _ in items for r in (a, b))
    header = [
        (41, "处理环节", "left"),
        (211, "每批耗时   /   µs", "left"),
        (678, label(a)),
        (802, label(b)),
        (915, "节省 / µs"),
        (1039, "变化率"),
    ]
    chart.header(header)
    for i, (k, display) in enumerate(items + [("mean_us", "合计")]):
        x, y = float(a[k]), float(b[k])
        total = k == "mean_us"
        v = 171 + 48 * i
        if total:
            chart.rect(30, v - 20, 1020, 40, "#EDF5F5")
            chart.text(
                211,
                v,
                f"每批 ZSTD 调用   {float(a['compress_calls']):.0f} → {float(b['compress_calls']):.0f}       write 调用   {float(a['write_calls']):.0f} → {float(b['write_calls']):.0f}",
                11,
                INK,
            )
        else:
            for val, dy, color in [(x, -10, BLUE), (y, 2, GREEN)]:
                chart.rect(211, v + dy, 343 * val / maxv, 8.5, color)
            chart.rect(30, v + 24, 1020, 0.55, LINE)
        chart.text(41, v, display, 12.2, bold=total)
        chart.text(678, v, f"{x:.2f}", 12.6, BLUE, "right", True)
        chart.text(802, v, f"{y:.2f}", 12.6, GREEN, "right", True)
        chart.text(915, v, f"{x - y:+.2f}", 12, INK if x >= y else ORANGE, "right", total)
        chart.text(
            1039, v, f"{y / x - 1:+.1%}" if x else "—", 12, GREEN if x >= y else ORANGE, "right", total
        )
    chart.save(
        root,
        "stage",
        "橙色代表用时增加。取消某列字典后，原始值或差分编码结果进入数据页，压缩负担可在两类页之间转移。",
        "“列准备与编码”也包括统计和内存操作。“组织页面与收尾”是首次压缩之后扣除已计事件的剩余区间。“系统写入调用”计到 write 返回。",
        "各阶段在同一批内互不重复，逐批核对后再取平均。探针会增加少量开销，主要成绩请看未开启分段探针的回放和完整服务对照。",
    )
    groups = rows(root / "stage_columns.csv")

    def select(ref):
        return {
            r["column"]: r
            for r in groups
            if (r["variant"], r["codec"]) == (ref["variant"], ref["codec"])
        }

    cols_a, cols_b = select(a), select(b)
    assert set(cols_a) == set(cols_b) == set(FIELDS)
    order = sorted(cols_a, key=lambda c: -float(cols_a[c]["mean_us"]))
    largest = max(float(d[c]["mean_us"]) for d in (cols_a, cols_b) for c in order)
    chart = Chart(
        644,
        "逐列对照",
        "文件回放    /    独立探针计时    /    单位为微秒",
        "同一列的处理时间，换编码后有多大变化？",
        f"从当前列创建压缩器开始，计到下一列开始或本批结束。蓝色为 {label(a)}，绿色为 {label(b)}。右侧给出三个环节各自省下的时间。",
    )
    chart.header(
        [
            (40, "订单字段", "left"),
            (251, "平均耗时   /   µs", "left"),
            (573, label(a)),
            (684, label(b)),
            (769, "共节省"),
            (854, "列准备"),
            (941, "压缩"),
            (1039, "其余环节"),
        ]
    )
    for i, c in enumerate(order):
        y = 165 + 38 * i
        ra, rb = cols_a[c], cols_b[c]
        x, z = float(ra["mean_us"]), float(rb["mean_us"])
        chart.text(40, y, FIELDS[c], 11.5, bold=True)
        chart.text(239, y, c, 10.6, MUTED, "right")
        for value, dy, color in [(x, -10, BLUE), (z, 2, GREEN)]:
            chart.rect(251, y + dy, 209 * value / largest, 8, color)
        chart.text(573, y, f"{x:.2f}", 11.5, BLUE, "right", True)
        chart.text(684, y, f"{z:.2f}", 11.5, GREEN, "right", True)
        p = float(ra["prep_us"]) - float(rb["prep_us"])
        q = sum(float(ra[h]) - float(rb[h]) for h in ["dictionary_us", "data_us"])
        for at, v in [(769, x - z), (854, p), (941, q), (1039, x - z - p - q)]:
            chart.text(at, y, f"{v:+.2f}", 11.4, INK if v >= 0 else ORANGE, "right", at == 769)
        chart.rect(30, y + 19, 1020, 0.55, LINE)
    chart.save(
        root,
        "stage_columns",
        "节省值 = 原耗时 − 候选耗时。橙色负数表示变慢。其余环节包括压缩器管理、页面组织与 write 调用，首次创建压缩器前的批次准备单列统计。",
        "每批都包含 11 列。分段探针独立运行，逐批核对真实编码、压缩调用数、压缩级别与写出字节数。",
    )
