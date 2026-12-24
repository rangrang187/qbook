"""F 的分发和簿内查找实验。仅修改生成到构建目录的副本。"""

from pathlib import Path


def swap(text, old, new, count=1):
    if text.count(old) != count:
        raise ValueError(f"Orderbook 实验需复核 {old!r} 的匹配位置")
    return text.replace(old, new)


def dispatch(src):
    src = swap(
        src,
        "if (books_.find(id) == books_.end()) {",
        "auto pos = books_.find(id);\n  if (pos == books_.end()) {",
    )
    return swap(
        src,
        """    books_.try_emplace(std::uint32_t{id}, id, mode_);
  }
  // 插入可能搬移所有订单簿，每次重新查找后只在当前 Apply 内借用。
  auto& book = books_.find(id)->second;""",
        """    books_.try_emplace(std::uint32_t{id}, id, mode_);
    pos = books_.find(id);
  }
  auto& book = pos->second;""",
    )


def lookup(src):
    # 保留全部操作的失败恢复。lower_bound 也提供缺失价位的插入提示。
    for name, qty in (("found", "qty"), ("target", "new_qty")):
        src = swap(
            src,
            f"""  const auto {name} = levels.find(event.price);
  const auto old_total = {name} == levels.end() ? 0 : {name}->second.qty;
  if (event.{qty} >""",
            f"""  auto {name} = levels.lower_bound(event.price);
  const bool created = {name} == levels.end() || {name}->first != event.price;
  const auto old_total = created ? 0 : {name}->second.qty;
  if (event.{qty} >""",
        )
        # Add / Modify 两个方法在后续的异常恢复中仍按 created 决定是否回退。
    src = swap(
        src,
        "  auto [level, created] = levels.try_emplace(event.price);",
        "  auto level = created ? levels.try_emplace(HINT, event.price) : HINT;",
        2,
    )
    src = src.replace("HINT", "found", 2).replace("HINT", "target")
    src = swap(
        src,
        """  auto& old_level = FindLevel(node);
  if (event.price == node->price) {""",
        """  if (event.price == node->price) {
    auto& old_level = FindLevel(node);""",
    )
    # Erase 调用前已按 ID 查到迭代器。将函数体复用到两处，以免修改实验以外的类声明。
    start = src.index("void Orderbook::Erase(qlib::order* node) {")
    end = src.index("\n}\n", start)
    erase = src[src.index("  if (found == by_id_.end()", start) : end]
    erase = swap(
        erase,
        "found == by_id_.end() || found->second != node",
        "found == by_id_.end() || found->first != node->order_id || found->second != node",
    )
    erase = swap(erase, "by_id_.erase(id);", "by_id_.erase(found);")
    return swap(
        src,
        "    Erase(node);",
        "\n".join("  " + line for line in erase.splitlines()),
        2,
    )


def apply(out: Path, mode: str):
    if mode not in ("dispatch", "lookup", "combined"):
        raise ValueError(mode)
    for name, transform in (("BookThread.cpp", dispatch), ("Orderbook.cpp", lookup)):
        if mode in (transform.__name__, "combined"):
            path = out / name
            if path.resolve().is_relative_to(
                Path(__file__).resolve().parents[2] / "src"
            ):
                raise ValueError("禁止直接改动生产文件")
            path.write_text(transform(path.read_text()))


def compile_component(root, work, build):
    """复用 F Release 库与测试目标，编译无生产改动的四种组合。"""
    import json
    import shlex
    import subprocess

    commands = json.loads((build / "compile_commands.json").read_text())

    def compile_one(original, target, source):
        cmd = next(obj for obj in commands if obj["file"] == str(root / original))
        args = shlex.split(cmd["command"])
        args[args.index(cmd["output"])] = str(work / target)
        args[args.index(cmd["file"])] = str(source)
        subprocess.run(args + ["-I" + str(root / "src/Threads")], check=True, cwd=build)

    def link(name, args):
        subprocess.run(["c++", "-o", work / name, *args], check=True, cwd=build)

    (work / "BookThread.cpp").write_text(
        dispatch((root / "src/Threads/BookThread.cpp").read_text())
    )
    (work / "Orderbook.cpp").write_text(
        lookup((root / "src/Orderbook.cpp").read_text())
    )
    # 保留 Books、三次重建和两套校验，仅跳过无关协议与队列基准。
    original = "benchmarks/latency/Component.cpp"
    code = (root / original).read_text()
    code = swap(
        code,
        '  Decode(input);\n  Books(input);\n  Queues<FeedQueue>(input, "Feed");\n  Queues<RecordQueue>(input, "Record");',
        "  Books(input);",
    )
    (work / "Component.cpp").write_text(code)
    compile_one("src/Orderbook.cpp", "lookup.o", work / "Orderbook.cpp")
    compile_one("src/Threads/BookThread.cpp", "dispatch.o", work / "BookThread.cpp")
    compile_one(original, "component.o", work / "Component.cpp")
    compile_one(
        "tests/book_thread_tests.cpp",
        "thread_test.o",
        root / "tests/book_thread_tests.cpp",
    )
    libraries = [
        "libqbook_pipeline.a",
        "libqbook_core.a",
        "libqbook_protocol.a",
        "libqbook_support.a",
    ]
    catch = [
        "third_party/Catch2/src/libCatch2Main.a",
        "third_party/Catch2/src/libCatch2.a",
    ]
    generator = "benchmarks/latency/CMakeFiles/qbook_latency_component.dir/__/e2e/MarketGenerator.cpp.o"
    for name, parts in {
        "F": [],
        "lookup": ["lookup"],
        "dispatch": ["dispatch"],
        "combined": ["lookup", "dispatch"],
    }.items():
        link(
            name,
            [
                work / "component.o",
                generator,
                *[work / (p + ".o") for p in parts],
                *libraries,
            ],
        )
    for name in ("qbook_tests", "qbook_allocation_tests"):
        files = sorted((build / f"CMakeFiles/{name}.dir/tests").rglob("*.cpp.o"))
        if len(files) != (9 if name == "qbook_tests" else 2):
            raise ValueError(files)
        for key in ("F", "lookup"):
            link(
                name + "_" + key,
                [
                    *files,
                    *([work / "lookup.o"] if key == "lookup" else []),
                    *libraries,
                    *catch,
                ],
            )
    for key, extra in (
        ("F", []),
        ("combined", [work / "lookup.o", work / "dispatch.o"]),
    ):
        link("book_thread_" + key, [work / "thread_test.o", *extra, *libraries, *catch])


def test_component(work, out):
    import subprocess

    for kind in ("qbook_tests", "qbook_allocation_tests", "book_thread"):
        for name in ("F", "combined" if kind == "book_thread" else "lookup"):
            exe = kind + "_" + name
            with (out / (exe + ".txt")).open("w") as log:
                subprocess.run(
                    [work / exe],
                    check=True,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    cwd=work,
                )


def run_component(work, out):
    import csv
    import io
    import subprocess

    # 平衡每个版本的运行次序，每轮是独立进程，全部四种方案使用同一套输入。
    versions = ["F", "dispatch", "lookup", "combined"]
    with (out / "component.csv").open("x", newline="") as stream:
        writer = csv.writer(stream)
        for block in range(8):
            for seq, idx in enumerate([0, 1, 3, 2]):
                key = versions[(block + idx) % 4]
                rows = list(
                    csv.reader(
                        io.StringIO(subprocess.check_output([work / key], text=True))
                    )
                )
                if not block and not seq:
                    writer.writerow(["block", "slot", "version", *rows[0]])
                for row in rows[1:]:
                    writer.writerow([block, seq, key, *row])
                stream.flush()


def report_component(out):
    import csv
    from statistics import median
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    with (out / "component.csv").open() as stream:
        data = list(csv.DictReader(stream))
    keys = ("F", "dispatch", "lookup", "combined")
    labels = ("F", "Dispatch", "Lookup", "Combined")
    paths = (
        "Apply",
        "Add",
        "ModifySame",
        "ModifyPrice",
        "CancelFull",
        "CancelPartial",
        "TradeFull",
        "TradePartial",
        "Snapshot",
    )
    values = {}
    with (out / "component_medians_ns.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            [
                "name",
                "stat",
                "F",
                "dispatch",
                "lookup",
                "combined",
                "dispatch_wins",
                "lookup_wins",
                "combined_wins",
            ]
        )
        for name in paths:
            for metric in (
                "batch_ns",
                "min",
                "avg",
                "p50",
                "p99",
                "p999",
                "p9999",
                "max",
            ):
                if name not in ("Apply", "Snapshot") and metric == "batch_ns":
                    continue
                arrays = []
                for version in keys:
                    rows = [
                        r for r in data if r["name"] == name and r["version"] == version
                    ]
                    if [int(r["block"]) for r in rows] != list(range(8)):
                        raise ValueError((name, version))
                    v = [float(r[metric]) for r in rows]
                    values[(name, metric, version)] = v
                    arrays.append(v)
                wins = [
                    sum(x < y for x, y in zip(items, arrays[0])) for items in arrays[1:]
                ]
                writer.writerow(
                    [name, metric, *[round(median(a), 6) for a in arrays], *wins]
                )

    ink, cool, accent = "#173353", "#5581ac", "#00776b"
    fig, (left, right) = plt.subplots(
        1, 2, figsize=(13, 5.6), gridspec_kw={"width_ratios": [1, 1.25]}
    )
    fig.subplots_adjust(left=0.093, right=0.97, top=0.72, bottom=0.18, wspace=0.54)
    fig.text(
        0.02,
        0.91,
        "Qbook   /   Order book component",
        size=20,
        weight="bold",
        color=ink,
    )
    fig.text(
        0.02,
        0.84,
        "100 symbols    •    MBO seed 42    •    400,000 measured events per pass    •    8 balanced blocks",
        size=12,
        color=ink,
    )
    for a in (left, right):
        a.spines[:].set_visible(False)
        a.tick_params(length=0, pad=6, colors=ink)
        a.grid(axis="x", color="#dbe4ed")
        a.set_axisbelow(True)
        a.invert_yaxis()
    left.set_title(
        "A   Apply, no per-event clock reads",
        loc="left",
        pad=13,
        color=ink,
        weight="bold",
    )
    for i, version in enumerate(keys):
        vs = values[("Apply", "batch_ns", version)]
        left.scatter(vs, [i + (k - 3.5) * 0.052 for k in range(8)], color=cool, s=27)
        left.scatter([median(vs)], [i], color=accent, marker="D", s=55, zorder=4)
        left.text(137, i, f"{median(vs):.2f}", color=ink, va="center", weight="bold")
    left.set_xlim(117, 141)
    left.set_yticks(range(4), labels)
    left.set_ylim(3.65, -0.65)
    left.set_xlabel("Batch mean per event (ns)", labelpad=7, color=ink)
    right.set_title(
        "B   Business operations, F vs. Lookup",
        loc="left",
        pad=13,
        color=ink,
        weight="bold",
    )
    for i, name in enumerate(paths[1:-1]):
        x, y = [median(values[(name, "avg", version)]) for version in ("F", "lookup")]
        right.plot([x, y], [i, i], color="#98acc1", lw=2)
        right.scatter([x, y], [i, i], color=[cool, accent], s=60, zorder=3)
        right.text(
            252,
            i,
            f"{x:.1f}  →  {y:.1f}",
            color=ink,
            va="center",
            weight="bold" if name == "ModifyPrice" else "normal",
        )
    right.set_yticks(
        range(7),
        [
            "Add",
            "Modify quantity",
            "Modify price",
            "Full cancel",
            "Partial cancel",
            "Full trade",
            "Partial trade",
        ],
    )
    right.set_ylim(6.65, -0.65)
    right.set_xlim(105, 321)
    right.set_xticks([120, 150, 180, 210, 240])
    right.set_xlabel("Timed operation mean (ns)", labelpad=7, color=ink)
    fig.text(
        0.02,
        0.032,
        "A   Dots show runs, diamonds show medians.     B   Medians of run means, including timer overhead.     Lower is faster.",
        color=ink,
    )
    fig.savefig(out / "component.png", dpi=150)
    plt.close(fig)


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser()
    p.add_argument("stage", choices=["compile", "test", "run", "report"])
    p.add_argument("work", type=Path)
    p.add_argument("out", type=Path)
    args = p.parse_args()
    root = Path(__file__).resolve().parents[2]
    args.out.mkdir(parents=True, exist_ok=True)
    if args.stage == "compile":
        compile_component(root, args.work.resolve(), root / "build/f-research")
    elif args.stage == "test":
        test_component(args.work.resolve(), args.out)
    elif args.stage == "run":
        run_component(args.work.resolve(), args.out)
    else:
        report_component(args.out)
