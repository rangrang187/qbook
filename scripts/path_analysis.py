"""在清理前从逐笔记录独立重建统计，导出可重绘的表格。"""

import argparse
from collections import defaultdict
import csv
import hashlib
import importlib
import json
import math
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import numpy as np
from latency_analysis import check
from transport_analysis import tail_indices
import path_probe

run = importlib.import_module("run-path")
audit = run.audit
ROOT = run.ROOT


def table(path, rows):
    if not rows:
        return
    fields = list(dict.fromkeys(k for row in rows for k in row))
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    check(len(audit.read(tmp)) == len(rows), "写出行数不符")
    tmp.replace(path)


def recheck(values, st):
    """按 1 起始最近秩，采用完整排序，与测量脚本的 partition 交叉验证。"""
    v = np.sort(values)
    n = len(v)
    check(n == st["n"] and v[0] >= 0, "样本数或时序异常")
    check(math.isclose(float(v.mean()) / 1000, st["mean"], abs_tol=1e-9), "均值不符")
    for k, bp in zip(
        ("min", "p1", "p5", "p50", "p90", "p95", "p99", "p999", "p9999", "max"),
        (0, 100, 500, 5000, 9000, 9500, 9900, 9990, 9999, 10000),
        strict=True,
    ):
        x = v[max(0, (n * bp - 1) // 10000)] / 1000
        check(x == st[k], f"{k} 分位数不符")
    return v


def inspect(tmp, d, *, library=None, profile=None):
    result = json.loads((d / "result.json").read_text())
    row = result["row"]
    key = row["trial"]
    check(
        d.parent.name + "/" + d.name == key and d.resolve().is_relative_to(tmp / "runs"),
        "目录身份错误",
    )
    aa = d.parents[1].name == "aa"
    var = profile or row["variant"]
    lib = "mech" if aa or var == "REF" else "trace" if var == "TRACE" else "path"
    if row["phase"] == "parts":
        lib = "parts"
    exe = tmp / ("oldexe" if lib in ("mech", "trace") else "newexe")
    # 接收端系列复用 V7D128 及相同的逐笔校验，单独冻结常规库和分段库。
    check(row["lib_sha256"] == run.q.digest(tmp / (library or lib) / "libzmq.so.5"), "动态库不符")
    checksum = run.q.digest(exe)
    check(checksum == row.get("exe_sha256", run.q.digest(tmp / "oldexe")), "程序身份不符")
    check(
        run.q.digest(d / "production.yaml") == run.q.digest(ROOT / "config/config.yaml"),
        "生产配置变更",
    )
    check(result["decomposition"] == audit.trace(row, d), "逐笔复核不符")
    if lib in ("path", "parts"):
        params = run.options(var, row["phase"])
        for k, data in run.verify_path(d, row, params).items():
            check(data == result[k], f"{k} 计数与轮次不符")
    if var == "TRACE" or lib == "parts":
        result["segments"] = path_probe.summarize(d, row)
        total = next(x["mean_us"] for x in result["segments"] if x["stage"] == "total")
        check(total == row["mean_us"], "分段总耗时不符")
    r, w, s, g, b = [row[k] for k in ("rate", "warm", "seconds", "guard", "burst")]
    n = r * (w + s + g)
    sel = slice(w * r, (w + s) * r)
    due = audit.scheduled(int((d / "origin").read_text()), r, w, s, b)
    send = audit.times(d, "send", n, 2)[sel]
    recv = audit.times(d, "t2", n)[sel]
    book = audit.times(d, "t10", n)[sel]
    lat = recv - send[:, 0]
    v = recheck(lat, result["stats"]["transport"])
    recheck(book - send[:, 0], result["stats"]["send_book"])
    check(
        all(row[k + "_us"] == x for k, x in result["stats"]["transport"].items() if k != "n"),
        "通信指标不符",
    )
    check(
        all(
            row["send_book_" + k + "_us"] == x
            for k, x in result["stats"]["send_book"].items()
            if k != "n"
        ),
        "订单簿指标不符",
    )
    check(
        (np.diff(recv) >= 0).all()
        and (np.diff(book) >= 0).all()
        and (send[:, 1] >= send[:, 0]).all(),
        "到达乱序",
    )
    slow = tail_indices(book - send[:, 0])
    row.update(
        exe_sha256=checksum,
        slow_comm_us=lat[slow].mean() / 1000,
        slow_after_us=(book - recv)[slow].mean() / 1000,
        checked=1,
        late_mean_us=result["stats"]["late"]["mean"],
        call_mean_us=result["stats"]["call"]["mean"],
        after_mean_us=result["stats"]["market"]["mean"],
        plan_mean_us=result["decomposition"]["total_mean_us"],
        below5_pct=100 * int(np.searchsorted(v, 5000)) / len(v),
        below1_pct=100 * int(np.searchsorted(v, 1000)) / len(v),
    )
    if aa:
        row.update(phase="aa", variant="REF")
    for k in ("v7", "v8", "v9", "v10", "notify", "tx"):
        if k in result:
            row.update({k + "_" + a: v for a, v in result[k].items()})
    if lib in ("path", "parts"):
        row["notify_pct"] = 100 * int(row["notify_notify_timed"]) / row["n"]
        row["alloc_per_million"] = 1e6 * int(row["v9_allocs"]) / int(row["v9_calls"])
        row["first_solo_pct"] = (
            100
            * int(row["v8_f1"])
            / sum(int(vv) for kk, vv in result["v8"].items() if kk.startswith("f"))
        )
        row["generator_ns_per_frame"] = int(row["v10_generator_cpu_ns"]) / row["verified"]
    if b:
        # 同批计划时间相同，同时核对第 1、8、9、居中和最后一条。
        group = (book - due).reshape(-1, b)
        for i in (1, 8, 9, b // 2, b):
            p = result["positions"][i - 1]
            check(p["position"] == i, "位置错误")
            row[f"pos{i}_p95"] = p["p95_us"]
            check(
                np.sort(group[:, i - 1])[(95 * len(group) - 1) // 100] / 1000 == p["p95_us"],
                "批内 P95 不符",
            )
    row.update(parquet_bytes=json.loads((d / "trial.json").read_text())["parquet_bytes"])
    result["rates"] = [
        dict(trial=key, second=i + 1, **{k: v[i] for k, v in result["counts"].items()})
        for i in range(s)
    ]
    result["rates_check"] = all(
        sum(v) == round(row[k + "_s"] * s) for k, v in result["counts"].items()
    )
    check(result["rates_check"], "固定时间窗口速率不符")
    result["worst"] = []
    for i in (
        int(np.argmax(lat)),
        int(np.argmax(book - send[:, 0])),
        int(np.argmax(book - due)),
    ):
        result["worst"].append(
            dict(
                trial=key,
                boundary=("comm", "send_book", "plan_book")[len(result["worst"])],
                seq=100001 + w * r + i,
                planned_ns=int(due[i]),
                send_ns=int(send[i, 0]),
                returned_ns=int(send[i, 1]),
                recv_ns=int(recv[i]),
                book_ns=int(book[i]),
                late_us=float((send[i, 0] - due[i]) / 1000),
                comm_us=float(lat[i] / 1000),
                after_us=float((book[i] - recv[i]) / 1000),
            )
        )
    result["scheduling"] = list(audit.schedule(row, d))
    # 针对长测，单独追踪总耗时超过 1 ms 的连续序号段。
    if row["phase"] in ("confirm", "sustain", "repeat"):
        episodes = []
        delta = book - send[:, 0]
        cuts = np.flatnonzero(np.diff(np.r_[False, delta > 10**6, False]))
        origin = int((d / "origin").read_text()) + w * 10**9
        for lo, hi in cuts.reshape(-1, 2):
            i = int(lo + np.argmax(delta[lo:hi]))
            t = (int(due[i]) - origin) / 1e6
            overlap = [
                a
                for a in result["scheduling"]
                if a["start_ms"] <= t < a["end_ms"] and a["rq_ms"] != ""
            ]
            peak = max(overlap, key=lambda a: a["rq_ms"], default={})
            episode = dict(
                trial=key,
                first=int(lo) + 100001 + w * r,
                last=int(hi) + 100000 + w * r,
                messages=int(hi - lo),
                worst_seq=i + 100001 + w * r,
                scheduled_ms=t,
                start_ns=int(send[i, 0]),
                recv_ns=int(recv[i]),
                book_ns=int(book[i]),
                total_us=float(delta[i] / 1000),
                comm_us=float(lat[i] / 1000),
                after_us=float((book[i] - recv[i]) / 1000),
                max_wait_role=peak.get("role", ""),
                max_wait_ms=peak.get("rq_ms", ""),
                sample_start_ms=peak.get("start_ms", ""),
                sample_end_ms=peak.get("end_ms", ""),
            )
            check(episode["book_ns"] - episode["start_ns"] == int(delta[i]), "异常时间戳")
            episodes.append(episode)
        check(sum(x["messages"] for x in episodes) == row["over1ms_n"], "超过 1ms 的样本缺失")
        result["slow-episodes"] = episodes
    result["percentiles"] = [
        dict(trial=key, boundary=k, **v) for k, v in result["stats"].items()
    ]
    if (d / "hotspots.csv").exists():
        result["perf-stat"] = [dict(trial=key, **v) for v in audit.read(d / "perf-stat.csv")]
        result["hotspots"] = [dict(trial=key, **v) for v in audit.read(d / "hotspots.csv")]
    return result


FIELDS = (
    "min_us",
    "p1_us",
    "p5_us",
    "p50_us",
    "mean_us",
    "p90_us",
    "p95_us",
    "p99_us",
    "p999_us",
    "p9999_us",
    "max_us",
    "send_book_mean_us",
    "send_book_p50_us",
    "send_book99_us",
    "send_book999_us",
    "send_book_max_us",
    "plan_book99_us",
    "plan_book999_us",
    "plan_mean_us",
    "total_cpu",
    "feed_cpu",
    "pub_io_cpu",
    "sub_io_cpu",
    "pub_cpu",
    "book_cpu",
    "writer_cpu",
    "late_mean_us",
    "late99_us",
    "late999_us",
    "after_mean_us",
    "call_mean_us",
    "notify_pct",
    "alloc_per_million",
    "first_solo_pct",
    "generator_ns_per_frame",
    "below5_pct",
    "below1_pct",
    "pos1_p95",
    "pos8_p95",
    "pos9_p95",
    "pos50_p95",
    "pos100_p95",
    "pos500_p95",
    "pos1000_p95",
    "spill_pct",
    "over1ms_ppm",
    "slow_comm_us",
    "slow_after_us",
    "recv_book_peak",
    "book_add_peak",
    "sent_s",
    "received_s",
    "book_s",
    "added_s",
)


def aggregate(rows):
    groups = defaultdict(list)
    individual = {}
    for row in rows:
        k = (row["phase"], int(row["rate"]), int(row["burst"]), row["variant"])
        ident = (*k, int(row["rep"]))
        check(ident not in individual, "轮次重复")
        individual[ident] = row
        groups[k].append(row)
    summaries = []
    pairs = []
    for (phase, rate, burst, var), batch in sorted(groups.items()):
        valid = [r for r in batch if r["status"] == "OK"]
        info = dict(phase=phase, rate=rate, burst=burst, variant=var)
        out = dict(**info, runs=len(batch), ok=len(valid), n=sum(int(r["n"]) for r in valid))
        for field in FIELDS:
            values = [float(r[field]) for r in valid if r.get(field) not in (None, "")]
            if values:
                out[field] = statistics.median(values)
            if values and field in ("mean_us", "p999_us", "send_book999_us"):
                out["lo_" + field] = min(values)
                out["hi_" + field] = max(values)
        summaries.append(out)
        for r in valid:
            targets = ["REF"] if phase == "probe" else ["A", "REF"]
            if var == "L":
                targets += ["P"]
            if var == "D128":
                targets += ["D8"]
            if var == "D8+T8":
                targets += ["D8", "T8"]
            for name in targets:
                ref = individual.get((phase, rate, burst, name, int(r["rep"])))
                if ref is None or var == name or ref["status"] != "OK":
                    continue
                p = dict(
                    **info, rep=r["rep"], reference=name, trial=r["trial"], control=ref["trial"]
                )
                for field in FIELDS:
                    if r.get(field) not in ("", None) and ref.get(field) not in (
                        "",
                        None,
                        0,
                        "0",
                        "0.0",
                    ):
                        p[field + "_change_pct"] = 100 * (
                            float(r[field]) / float(ref[field]) - 1
                        )
                pairs.append(p)
    return summaries, pairs


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def redraw(out, rows):
    """清理前用内存与导出的 CSV 各生成一次窗口图，核对数值与绘制结果。"""
    import xml.etree.ElementTree as ET

    def chart(windows):
        groups = defaultdict(list)
        for w in windows:
            groups[w["trial"]].append(w)
        lines = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="1100" height="{len(groups)*97+76}" style="font:14px sans-serif;background:#f8fafc">',
            '<text x="28" y="25" fill="#123252">通信 P99.9 · 每行一轮，各点覆盖连续 100 ms，横轴按本轮时长展开</text>',
            '<text x="28" y="48" fill="#526479">纵轴为对数刻度，水平线从下到上为 1、10、100、1000、10000 μs。每行右侧是最慢窗口的 P99.9。</text>',
        ]
        for i, (key, val) in enumerate(groups.items()):
            y = i * 97 + 150
            lines.append(
                f'<text x="26" y="{y-41}">{key}</text><text x="26" y="{y-21}">{len(val)/10:g} s</text>'
            )
            for j in range(5):
                lines.append(f'<path d="M407 {y-17*j}h565" stroke="#d7e0e9"/>')
            v = [float(p["p999_us"]) for p in val]
            pts = " ".join(
                f"{407+565*j/(len(v)-1):.2f},{y-17*math.log10(max(x,.001)):.2f}"
                for j, x in enumerate(v)
            )
            lines.append(
                f'<polyline points="{pts}" stroke="#067e80" stroke-width="1.5" fill="none"/><text x="987" y="{y-31}">{max(v):.2f} μs</text>'
            )
        return "\n".join(lines + ["</svg>"])

    expected = chart(rows)
    actual = chart(audit.read(out / "windows.csv"))
    check(expected == actual, "重绘不一致")
    ET.fromstring(actual)
    (out / "windows.svg").write_text(actual)


def export(tmp, out, prune=False):
    tmp = tmp.resolve()
    out = out.resolve()
    out.mkdir(exist_ok=True, parents=True)
    check(
        not tmp.is_relative_to(ROOT)
        and not out.is_relative_to(tmp)
        and (tmp / "base/qtx.hpp").exists(),
        "独立临时根目录",
    )
    env = json.loads((tmp / "runs/aa/identity.json").read_text())
    check(
        env["executable"] == run.q.digest(tmp / "oldexe")
        and env["production"] == run.q.digest(ROOT / "config/config.yaml"),
        "A/A 身份",
    )
    env.update(
        config=run.CFG,
        compiler=subprocess.check_output(["c++", "--version"], text=True).splitlines()[0],
        python=platform.python_version(),
        numpy=np.__version__,
        release=True,
        build_type="Release",
        config_values=(ROOT / "config/config.yaml").read_text(),
        library_path="temporary LD_PRELOAD",
        transport="XPUB -> TCP loopback -> SUB",
        load="MBO / 100 symbols / seed 42",
    )
    for key in (
        "oldexe",
        "newexe",
        "trace/libzmq.so.5",
        "path/libzmq.so.5",
        "parts/libzmq.so.5",
    ):
        if (tmp / key).exists():
            env[key] = digest(tmp / key)
    table(
        out / "environment.csv",
        [dict(key=k, value=json.dumps(v, ensure_ascii=False)) for k, v in env.items()],
    )
    sources = {ROOT / "CMakeLists.txt", ROOT / "config/config.yaml"}
    for sub in (
        "src",
        "include",
        "cmake",
        "benchmarks/transport",
        "benchmarks/e2e",
        "benchmarks/latency",
        "benchmarks/support",
    ):
        sources.update(
            p
            for p in (ROOT / sub).rglob("*")
            if p.suffix in (".h", ".cpp", ".cmake", ".py", ".txt")
        )
    for pattern in (
        "scripts/*path*.py",
        "scripts/build-path.sh",
        "scripts/run-mechanisms.py",
        "scripts/run-zmq.py",
        "scripts/check-zmq.py",
        "scripts/mechanism_*.py",
        "scripts/zmq_*.py",
        "benchmarks/config/Transport-*.yaml",
        "benchmarks/config/E2E-baseline.yaml",
        "third_party/*.sha256",
    ):
        sources.update(ROOT.glob(pattern))
    table(
        out / "source-checks.csv",
        [dict(file=str(p.relative_to(ROOT)), sha256=digest(p)) for p in sorted(sources)],
    )
    entries = []
    to_archive = []
    for p in sorted((tmp / "runs").glob("*/*/*/result.json")):
        d = p.parent
        mark = d / "checked.json"
        if not mark.exists():
            result = inspect(tmp, d)
            mark.write_text(json.dumps(result, allow_nan=False))
        else:
            result = json.loads(mark.read_text())
        if (d / "send.bin").is_file():
            to_archive.append((d, result["row"]))
        entries.append(result)
    check(entries, "没有轮次")
    check(
        len(list((tmp / "runs").glob("*/*/*/trial.json"))) == len(entries),
        "存在未完成轮次，拒绝清理",
    )
    entries.sort(
        key=lambda x: x["row"].get(
            "started_ns",
            (
                tmp
                / "runs"
                / ("aa" if x["row"]["phase"] == "aa" else "path")
                / x["row"]["trial"]
                / "result.json"
            )
            .stat()
            .st_mtime_ns,
        )
    )
    rows = [x["row"] for x in entries]
    table(out / "trials.csv", rows)
    reloaded = audit.read(out / "trials.csv")
    for x, y in zip(rows, reloaded, strict=True):
        check(
            all(str(v) == y[k] or v is None and not y[k] for k, v in x.items()),
            "表格往返不一致",
        )
    summaries, pairs = aggregate(reloaded)
    table(out / "summary.csv", summaries)
    table(out / "paired.csv", pairs)
    differences = []
    for item in summaries:
        phase, rate, burst, var = (item[k] for k in ("phase", "rate", "burst", "variant"))
        matches = [
            p
            for p in pairs
            if (p["phase"], p["rate"], p["burst"], p["variant"]) == (phase, rate, burst, var)
        ]
        for ref in sorted({p["reference"] for p in matches}):
            sub = [p for p in matches if p["reference"] == ref]
            raw = [
                r
                for r in reloaded
                if r["phase"] == phase
                and r["variant"] == ref
                and int(r["rate"]) == rate
                and int(r["burst"]) == burst
                and r["status"] == "OK"
                and int(r["rep"]) in {int(u["rep"]) for u in sub}
            ]
            for k in (
                "mean_us",
                "p99_us",
                "p999_us",
                "send_book_mean_us",
                "send_book99_us",
                "send_book999_us",
                "plan_book999_us",
                "total_cpu",
                "pos1_p95",
                "pos100_p95",
                "pos1000_p95",
            ):
                changes = [p[k + "_change_pct"] for p in sub if k + "_change_pct" in p]
                if not changes:
                    continue
                actual = [r for r in reloaded if r["trial"] in {m["trial"] for m in sub}]
                base = statistics.median(float(r[k]) for r in raw)
                new = statistics.median(float(r[k]) for r in actual)
                differences.append(
                    dict(
                        phase=phase,
                        rate=rate,
                        burst=burst,
                        variant=var,
                        reference=ref,
                        metric=k,
                        paired=len(changes),
                        lower=sum(x < 0 for x in changes),
                        reference_median=base,
                        candidate_median=new,
                        median_change_pct=(new / base - 1) * 100,
                        median_pair_pct=statistics.median(changes),
                        best_pair_pct=min(changes),
                        worst_pair_pct=max(changes),
                    )
                )
    table(out / "changes.csv", differences)
    visits = defaultdict(list)
    bursts = {r["trial"]: r for r in reloaded if r["status"] == "OK" and int(r["burst"])}
    for entry in entries:
        key = entry["row"]["trial"]
        if key not in bursts:
            continue
        for sample in entry["positions"]:
            r = bursts[key]
            visits[(r["variant"], int(r["burst"]), sample["position"])].append(sample["p95_us"])
    table(
        out / "burst-positions.csv",
        [
            dict(
                variant=var,
                burst=b,
                position=i,
                low_p95_us=min(v),
                median_p95_us=statistics.median(v),
                high_p95_us=max(v),
                runs=len(v),
            )
            for (var, b, i), v in sorted(visits.items())
        ],
    )
    for key in (
        "slow-episodes",
        "segments",
        "rates",
        "windows",
        "positions",
        "scheduling",
        "worst",
        "percentiles",
        "perf-stat",
        "hotspots",
    ):
        data = [item for z in entries for item in z.get(key, [])]
        table(out / (key + ".csv"), data)
        if key == "windows":
            redraw(out, data)
    table(out / "decomposition.csv", [z["decomposition"] for z in entries])
    print(
        "verified",
        len(rows),
        sum(x["verified"] for x in rows),
        "timed",
        sum(x["n"] for x in rows),
        "excluded",
        sum(x["status"] != "OK" for x in rows),
        flush=True,
    )
    if not prune:
        return
    from latency_compress import compress

    for d, row in to_archive:
        check(
            d.resolve() == d
            and d.is_relative_to(tmp / "runs")
            and not any(x.is_symlink() for x in d.rglob("*")),
            "仅清理本实验独立目录",
        )
        abnormal = (
            row["status"] != "OK"
            or row["send_book_max_us"] >= 1000
            or row["late999_us"] >= 1000
        )
        if abnormal:
            evidence = out / "evidence" / row["trial"]
            check(
                evidence.resolve().is_relative_to(out) and not evidence.exists(), "证据目录重复"
            )
            shutil.copytree(
                d, evidence, ignore=shutil.ignore_patterns("perf.data", "checked.json")
            )
            compress(evidence)
        for path in d.glob("*.bin"):
            path.unlink()
        shutil.rmtree(d / "parquet")
        (d / "leaves/perf.data").unlink(missing_ok=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("tmp", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--prune", action="store_true", help="核验后清理本次正常轮次的临时大文件")
    a = p.parse_args()
    export(a.tmp, a.out, a.prune)
