"""在固定的真实订单上重做独占计时。探针在独立构建中，不进入主成绩。"""

import argparse
import fcntl
import gzip
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import codec_replay as replay
from parallel import _once
from stage_reduce import FIELDS, rows, stats

SOURCE = Path(__file__).resolve().parent
STAGES = {
    "start": "批次准备",
    "codec": "压缩器管理",
    "prep": "列准备与编码",
    "dictionary": "字典页压缩",
    "data": "数据页压缩",
    "other": "组织页面与收尾",
    "write": "系统写入调用",
}


def generate(scratch):
    # 跟主回放共享输入、读取校验器和计时边界。在临时副本中增加动态库探针。
    target = scratch / "diag"
    target.mkdir(exist_ok=True)
    source = (SOURCE / "codec_replay.cpp").read_text()
    probe = (SOURCE / "stage_probe.inc").read_text()
    for old, new in [
        ("using qbook::e2e::Now;", "inline long Now() { return ::Now(CLOCK_MONOTONIC_RAW); }"),
        ("static Batch data[42000];", "static Batch data[2176];"),
        ("int nwrite, nz, nfree;", "int nwrite, nz, nfree, level;"),
        (
            "c->codec=Now()-t.begin;",
            "c->codec=Now()-t.begin;\n  c->level = r.ok() && *r ? (*r)->compression_level() : -999;",
        ),
        ("static void Save(size_t size)", "static void Save(size_t size, const std::string& file)"),
        ('qbook::e2e::Output("stages_raw.csv")', "::Output(file)"),
        (r"nz,nfree\n", r"nz,nfree,level\n"),
        (r"<<c.nfree<<'\n'", r"<<c.nfree<<','<<c.level<<'\n'"),
    ]:
        probe = _once(probe, old, new)
    (target / "probe.inc").write_text(probe)
    for old, new in [
        ("struct Timing {", '}\n#include "probe.inc"\nnamespace {\nstruct Timing {'),
        ("int64_t wall, cpu, bytes;", "int64_t wall, cpu, bytes, start;"),
        ("return {elapsed, busy, 0};", "return {elapsed, busy, 0, wall};"),
        (
            "std::vector<Timing> times(tables.size());",
            "std::vector<Timing> times(tables.size());\n  std::memset(qwstage::data, 0, sizeof(qwstage::data));",
        ),
        (
            "    times[i] = Measure([&] { return writer->WriteTable(table, kRows); });",
            """    qwstage::Begin(i);
    times[i] = Measure([&] { return writer->WriteTable(table, kRows); });
    qwstage::End();""",
        ),
        (
            "  Check(file->Close());",
            """  Check(file->Close());
  const std::string prefix = std::to_string(job.trial);
  qwstage::Save(times.size(), prefix + "-trace.csv");
  auto starts = Output(prefix + "-starts.csv");
  for (auto t : times) starts << t.start << '\\n';
  starts.close();""",
        ),
    ]:
        source = _once(source, old, new)
    path = target / "diagnose.cpp"
    path.write_text(source)
    replay.build(target, path, ["-I" + str(SOURCE), "-Wl,--export-dynamic", "-ldl"])


def collect(root, scratch, candidate, codec):
    # 除了最终方案，保留差分编码这一中间步骤，以分辨哪项修改带来了收益。
    controls = ["V3:default", "V6:default", candidate + ":default", candidate + ":" + codec]
    arms = list(dict.fromkeys(controls))
    d = root / "diagnosis"
    d.mkdir()
    os.symlink("../capture", d / "capture")
    try:
        args = SimpleNamespace(action="run", phase="stages", input="captured", sinks=["file"], arms=arms)
        replay.execute(d, scratch / "diag", args)
    finally:
        (d / "capture").unlink()


def split(path, job, n, warm, levels):
    import numpy as np

    idx = job["trial"]
    raw = path / f"{idx}-trace.csv"
    data = np.loadtxt(raw if raw.exists() else str(raw) + ".gz", delimiter=",", skiprows=1, dtype="i8")
    (
        i,
        j,
        cpu,
        start,
        make,
        pre,
        post,
        z2,
        w1end,
        zstart,
        zend,
        z,
        wstart,
        wend,
        w,
        release,
        nbytes,
        source,
        packed,
        z1,
        in1,
        out1,
        nw,
        nz,
        nfree,
        level,
    ) = data.T
    full = np.loadtxt(path / "batches.csv", delimiter=",", skiprows=1, dtype="i8")
    batch, wall, delta = full[full[:, 0] == idx][:, [1, 4, 6]].T
    begin = np.loadtxt(path / f"{idx}-starts.csv", dtype="i8")
    end = begin + wall
    pages = rows(path / "pages" / f"{idx}.csv")
    assert len(begin) == n + warm and np.array_equal(batch, np.arange(n + warm))
    assert np.all(end[:-1] < begin[1:]) and [p["column"] for p in pages] == FIELDS
    assert np.array_equal(i, np.repeat(batch, len(FIELDS)))
    assert np.array_equal(j, np.tile(np.arange(len(pages)), len(batch)))
    is_dict = np.array([p["data_encoding"] == "RLE_DICTIONARY" for p in pages])[j]
    # 需同时验证页结构、实际压缩器等级、每批和每列字节数，避免把唯一的压缩算作字典。
    assert np.all(level == levels[job["codec"]])
    assert np.all((nz == 1 + is_dict) & (nw == 2 * nz) & (pre + post == release))
    assert np.all(
        np.where(is_dict, (in1 < source) & (out1 < packed), (in1 == source) & (out1 == packed))
    )
    assert np.all(packed < nbytes)
    size = nbytes.reshape(-1, len(pages))
    assert np.array_equal(size.sum(axis=1), delta)
    assert np.array_equal(size.sum(axis=0), [int(p["chunk_bytes"]) for p in pages])
    stop = np.where(j + 1 < len(pages), np.roll(start, -1), end[i])
    assert np.all((begin[i] <= start) & (start + make + pre <= zstart) & (zstart + z1 <= wstart))
    assert np.all(
        np.where(
            is_dict,
            (w1end <= z2) & (z2 + z - z1 == zend) & (z > z1),
            (z2 == 0) & (z == z1) & (zstart + z == zend),
        )
    )
    assert np.all((wstart < w1end) & (zend <= wend) & (wend <= stop) & (w <= wend - wstart))
    prep, other = zstart - start - make - pre, stop - zstart - z - w - post
    assert np.all((prep >= 0) & (other >= 0) & (z1 > 0) & (w > 0))
    dictionary = np.where(is_dict, z1, 0)
    values = [make + release, prep, dictionary, z - dictionary, other, w]
    col = np.stack([x.reshape(-1, len(pages)) for x in values], axis=2)
    first = start[:: len(pages)] - begin
    parts = np.column_stack((first, col.sum(axis=1)))
    assert np.array_equal(parts.sum(axis=1), wall)
    times = parts[warm:]
    calls = [v.reshape(-1, len(pages))[warm:].sum(axis=1) for v in (nw, nz, nbytes)]
    return times, col[warm:], np.column_stack(calls)


def summarize(root, create):
    import numpy as np

    p = root / "diagnosis/replay/stages"
    plan = json.loads((p / "plan.json").read_text())
    weights = json.loads((p / "manifest.json").read_text())
    assert (
        weights["values_sha256"]
        == json.loads((root / "replay/main/manifest.json").read_text())["values_sha256"]
    )
    replay.audit(p)
    n, warm = plan["batches"], plan["warmup"]
    levels = {
        r["codec"]: int(r["level"]) for r in rows(root / "capabilities.csv") if r["algorithm"] == "ZSTD"
    }
    arms, trials, summaries, columns = {}, [], [], []

    def aggregate(v, c, t, calls):
        return dict(
            variant=v,
            codec=c,
            n=len(t),
            **stats(t.sum(axis=1)),
            **{key + "_us": value / 1000 for key, value in zip(STAGES, t.mean(axis=0), strict=True)},
            write_calls=calls[:, 0].mean(),
            compress_calls=calls[:, 1].mean(),
            compressed_bytes=calls[:, 2].mean(),
        )

    for job in plan["jobs"]:
        v, c, i = job["variant"], job["codec"], job["trial"]
        t, col, calls = split(p, job, n, warm, levels)
        trials.append(dict(trial=i, rep=job["rep"], **aggregate(v, c, t, calls)))
        arms.setdefault((v, c), []).append((t, col, calls))
    for (v, c), group in arms.items():
        assert len(group) == 3
        t, col, calls = [np.concatenate(a) for a in zip(*group, strict=True)]
        summaries.append(aggregate(v, c, t, calls))
        for f, values in zip(FIELDS, col.mean(axis=0), strict=True):
            columns.append(
                dict(
                    variant=v,
                    codec=c,
                    column=f,
                    mean_us=values.sum() / 1000,
                    **{
                        key + "_us": value / 1000
                        for key, value in zip(list(STAGES)[1:], values, strict=True)
                    },
                )
            )
    for name, records in [
        ("stage_summary", summaries),
        ("stage_trials", trials),
        ("stage_columns", columns),
    ]:
        replay.save_or_compare(root / (name + ".csv"), records, create)
    if create:
        for raw in p.glob("*-trace.csv"):
            archive = raw.with_suffix(".csv.gz")
            with raw.open("rb") as inp, gzip.open(archive, "xb", compresslevel=1) as out:
                shutil.copyfileobj(inp, out)
            with gzip.open(archive, "rb") as inp:
                import hashlib

                assert hashlib.file_digest(inp, "sha256").hexdigest() == replay.sha(raw)
            raw.unlink()
    for a in summaries:
        print(
            a["variant"],
            a["codec"],
            a["n"],
            round(a["mean_us"], 2),
            "us",
            a["compress_calls"],
            "compress",
            a["write_calls"],
            "write",
        )
    return summaries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["build", "run", "check", "plot"])
    parser.add_argument("--candidate", choices=[f"V{i}" for i in range(4, 11)])
    parser.add_argument("--codec", choices=["default", "fast"], default="default")
    args = parser.parse_args()
    if not __debug__:
        parser.error("请保留 Python 断言")
    if args.action == "build":
        generate(Path(os.environ["QW_SCRATCH"]))
        return
    root = Path(os.environ["QW_RESULTS"]).resolve()
    if args.action == "run":
        if not args.candidate:
            parser.error("需要指定候选编码策略")
        with (root / ".lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            collect(root, Path(os.environ["QW_SCRATCH"]), args.candidate, args.codec)
            summarize(root, True)
    elif args.action == "check":
        summarize(root, False)
    else:
        from codec_stage_plot import plot

        plot(root, STAGES)


if __name__ == "__main__":
    main()
