"""只在临时构建清理前运行。核验实验配置、逐窗数据、归档证据以及可复现信息。"""

from pathlib import Path
import argparse
import csv
import importlib
import json
import math
import os
import platform
import subprocess
import statistics as st

import numpy as np
import path_analysis as pa
import path_evidence
import rx_results
import rx_decision
from latency_analysis import check
from latency_compress import restore
from variant_cpu import ROLES

runner = importlib.import_module("run-receive")
CFG = runner.CFG


def identity(tmp, out):
    root = pa.ROOT
    # 对照编译前的生产源码与固定依赖，防止把临时实验修改写回工作区。
    checks = {}
    for line in (root / "third_party/libzmq.sha256").read_text().splitlines():
        sha, name = line.split("  ", 1)
        checks[name] = sha
    sources = {root / "CMakeLists.txt", root / "config/config.yaml"}
    for sub in (
        "src",
        "include",
        "cmake",
        "benchmarks/transport",
        "benchmarks/e2e",
        "benchmarks/latency",
        "benchmarks/support",
        "tests/support",
        "third_party/libzmq/src",
    ):
        for path in (root / sub).rglob("*"):
            if not path.is_file() or path.suffix not in (
                ".h",
                ".hpp",
                ".cpp",
                ".cmake",
                ".py",
                ".txt",
            ):
                continue
            if sub in ("src", "include", "cmake", "third_party/libzmq/src"):
                if sub == "third_party/libzmq/src":
                    key = str(path.relative_to(root / "third_party/libzmq"))
                    check(pa.digest(path) == checks[key], f"固定 libzmq 清单不符 {key}")
                else:
                    reference = tmp / "src" / path.relative_to(root)
                    check(reference.read_bytes() == path.read_bytes(), str(path) + " 源码变动")
            sources.add(path)
    for pattern in (
        "scripts/*.py",
        "scripts/build-*.sh",
        "tests/test_rx*.py",
        "tests/test_receive*.py",
        "tests/check_rx_paths.py",
        "benchmarks/config/Transport-*.yaml",
        "benchmarks/config/E2E-baseline.yaml",
        "third_party/*.sha256",
    ):
        sources.update(root.glob(pattern))
    pa.table(
        out / "source-checks.csv",
        [dict(file=str(p.relative_to(root)), sha256=pa.digest(p)) for p in sorted(sources)],
    )
    opts = (tmp / "b/CMakeCache.txt").read_text().splitlines()
    fields = (
        "CMAKE_BUILD_TYPE",
        "CMAKE_CXX_FLAGS_RELEASE",
        "QBOOK_BUILD_PIPELINE",
        "QBOOK_BUILD_PERSISTENCE",
        "QBOOK_BUILD_SERVICE",
        "QBOOK_BUILD_BENCHMARKS",
        "Arrow_DIR",
        "Parquet_DIR",
    )

    def command(*args):
        return subprocess.check_output(list(args), text=True).strip()

    env = dict(
        system=platform.platform(),
        architecture=platform.machine(),
        compiler=command("c++", "--version").splitlines()[0],
        python=platform.python_version(),
        numpy=np.__version__,
        kernel=platform.release(),
        cpu_ids=sorted(os.sched_getaffinity(0)),
        cpu_model=next(
            line.split(":", 1)[1].strip()
            for line in Path("/proc/cpuinfo").read_text().splitlines()
            if line.startswith("model name")
        ),
        cpu_limit=(
            Path("/sys/fs/cgroup/cpu.max").read_text().strip()
            if Path("/sys/fs/cgroup/cpu.max").exists()
            else "N/A"
        ),
        clock="CLOCK_MONOTONIC",
        transport="XPUB NODROP -> TCP loopback -> SUB",
        source="MBO 100 symbols, seed 42",
        config=CFG,
        production_config=(root / "config/config.yaml").read_text(),
        library="libzmq 4.3.5, LD_PRELOAD (experimental copy)",
        receiver="nonblocking + PAUSE",
        lib_path=command("ldd", str(tmp / "newexe")).splitlines(),
    )
    # ldd 的地址随加载变化，保留库路径而非运行时基址。
    env["lib_path"] = [
        line.strip().split(" (0x")[0]
        for line in env["lib_path"]
        if "arrow" in line or "parquet" in line
    ]
    env.update(
        {
            s.split(":")[0]: s.split("=", 1)[1]
            for s in opts
            if s.startswith(tuple(f + ":" for f in fields))
        }
    )
    check(
        env["CMAKE_BUILD_TYPE"] == "Release" and all(env[f] == "ON" for f in fields[2:6]),
        "Release 或服务能力不符",
    )
    for name in [
        "newexe",
        "path/libzmq.so.5",
        "rx/libzmq.so.5",
        "parts/libzmq.so.5",
        "interest/libzmq.so.5",
    ]:
        env[name] = pa.digest(tmp / name)
    pa.table(
        out / "environment.csv",
        [dict(key=k, value=json.dumps(v, ensure_ascii=False)) for k, v in env.items()],
    )


def controls(out):
    modes = {
        "control-checks": {
            (e, t, f, -1, -1)
            for e in (0, 1, 8, 32, 128)
            for t, f in [(0, 0), (1, 0), (4, 0), (0, 1), (0, 4)]
        },
        "interest-checks": {(e, 4, 0, i, -1) for e in (0, 128) for i in (0, 1)},
        "pool-checks": {(128, 1, 0, -1, p) for p in (0, 2)},
    }
    for name, expected in modes.items():
        a = pa.audit.read(out / f"{name}.csv")
        check(len(a) == len(expected) and all(r["status"] == "PASS" for r in a), "控制测试不完整")
        check(
            {
                tuple(int(r.get(k, -1)) for k in ("every", "direct", "drain", "interest", "pool"))
                for r in a
            }
            == expected,
            "控制组合",
        )
        check(
            all(
                int(r["max_skipped"]) == max(0, int(r["every"]) - 1)
                and int(r["largest_bytes"]) > 65536
                and int(r["received"]) == 1247
                for r in a
            ),
            "控制校验",
        )


def audit_trial(tmp, out, d, z):
    r = z["row"]
    tag = r["trial"]
    w, s, g, _ = CFG["windows"][r["phase"]]
    check(
        (w, s, g, CFG["rate"]) == (r["warm"], r["seconds"], r["guard"], r["rate"]), "窗口与配置不符"
    )
    check(
        tag == str(d.relative_to(tmp / "runs/receive"))
        and d.parent.name == f'{r["variant"]}-{r["burst"]}'
        and d.name == f'{r["phase"]}-full-{r["rate"]}-{r["rep"]}',
        "身份不符",
    )
    check((r["every"], r["attempt"], r["drain"]) == runner.budgets(r["variant"]), "预算不符")
    check(
        r["exe_sha256"] == pa.digest(tmp / "newexe")
        and r["lib_sha256"] == pa.digest(tmp / r["library"] / "libzmq.so.5"),
        "SHA",
    )
    lib = (
        "interest"
        if r["variant"] in ("IOn", "IOff")
        else "parts" if r["phase"] == "parts" else "path" if r["variant"] == "REF" else "rx"
    )
    check(lib == r["library"], "库阶段错误")
    check(
        pa.digest(d / "production.yaml") == pa.digest(pa.ROOT / "config/config.yaml"),
        "生产配置变动",
    )
    trial = json.loads((d / "trial.json").read_text())
    check(
        trial["exits"] == [0, 0]
        and trial["status"] == "CHECKED"
        and trial["parquet_bytes"] == r["parquet_bytes"],
        "进程退出或文件读回失败",
    )
    if lib != "path":
        orig = dict(r)
        rx_results.counters(d, orig)
        check(orig == r, "运行时计数与归档不符")
    target = r["rate"]
    check(
        r["n"] == s * target
        and r["verified"] == int((d / "verified").read_text()) == (w + s + g) * target + 100000,
        "验证计数",
    )
    check(
        r["checked"] == 1 and z["rates_check"] and len(z["rates"]) == s and r["parquet_bytes"] > 0,
        "速率/文件校验",
    )
    check(len(z["windows"]) == 10 * s and all(x["trial"] == tag for x in z["windows"]), "窗口")
    check(math.isclose(st.mean(x["mean_us"] for x in z["windows"]), r["mean_us"]), "窗口均值")
    check(math.isclose(r["after_mean_us"] + r["mean_us"], r["send_book_mean_us"]), "Book 分段")
    for label, ref in [("comm", "below5_pct"), ("book", "book_below5_pct")]:
        hist = [a for a in z["cdf"] if a["boundary"] == label]
        check(
            len(hist) > 550
            and hist[-1]["below_n"] == r["n"]
            and all(
                a["threshold_ns"] < b["threshold_ns"] and a["below_n"] <= b["below_n"]
                for a, b in zip(hist, hist[1:])
            ),
            "CDF",
        )
        (limit,) = [a for a in hist if a["threshold_ns"] == 5000]
        check(math.isclose(100 * limit["below_n"] / r["n"], r[ref]), "5 微秒阈值")
    if r["phase"] == "parts":
        x = {a["stage"]: a["mean_us"] for a in z["segments"] + z["detail"]}
        check(
            math.isclose(x["flush_fetch"] + x["fetch_feed"], x["feed_handoff"])
            and math.isclose(x["write_before_read"] + x["remaining_read"], x["write_read"]),
            "分段闭合",
        )
        check(math.isclose(x["total"], r["mean_us"]), "探针总计")
    if r["phase"] == "perf":
        verify_perf(z["perf-stat"], z["hotspots"])
    expected = r["send_book_max_us"] >= 1000 or r["status"] != "OK" or r["late999_us"] >= 1000
    ev = out / "evidence" / tag
    check(ev.exists() == expected, "异常证据数量")
    if expected:
        check(
            len(list(ev.glob("parquet/*/*.parquet"))) == 5
            and sum(a.stat().st_size for a in ev.glob("parquet/*/*.parquet")) == r["parquet_bytes"],
            "异常证据文件",
        )
        for name in ["send", "add", "t2", "t10"] + (
            ["trace-feed", "trace-block", "trace-app", "trace-rx", "trace-tx"]
            if r["phase"] == "parts"
            else []
        ):
            check(
                (ev / (name + ".delta.json")).is_file() and (ev / (name + ".delta.zst")).is_file(),
                "缺失压缩证据",
            )
    return dict(
        trial=tag,
        phase=r["phase"],
        status=r["status"],
        verified=r["verified"],
        timed=r["n"],
        rate_ok=int(r["status"] == "OK"),
        five_parquet_readback=1,
        bytes=r["parquet_bytes"],
        windows=len(z["windows"]),
        evidence=int(expected),
        lib=r["library"],
        sha256=r["lib_sha256"],
    )


def verify_perf(counters, hotspots):
    # 两份原表都从 CSV 读回。核对每个线程的样本数，避免总计相等掩盖错误归属。
    expected = {(r["role"], int(r["tid"])): int(r["samples"]) for r in counters}
    check(
        len(counters) == len(expected) == len(ROLES)
        and {k[0] for k in expected} == set(ROLES)
        and len({k[1] for k in expected}) == len(ROLES),
        "Perf 线程身份",
    )
    actual = dict.fromkeys(expected, 0)
    for r in hotspots:
        key = r["role"], int(r["tid"])
        check(
            key in expected and int(r["total"]) == expected[key] and int(r["samples"]) > 0,
            "Perf 热点归属",
        )
        actual[key] += int(r["samples"])
    check(expected == actual and min(actual.values()) > 0, "Perf 各线程采样数")


def verify_design(rows, h, t):
    """所选版本进入确认组之后，额外的诊断轮与资格轮始终单列。"""
    quartet = ["D128", h, t, h + "+" + t]
    selected = ["D128", h, h + "+" + t]
    expected = {}

    def add(phase, versions, burst=0, reps=None):
        for i in reps or range(1, CFG["windows"][phase][3] + 1):
            for j, name in enumerate(runner.sequence(phase, versions, i, burst)):
                key = phase, burst, i, name
                check(key not in expected, "实验设计有重复")
                expected[key] = j

    add("smoke", ["D128", "C128+T4", "B+F4"])
    add("aa", ["D128", "AA", "REF"])
    add("parts", ["D128"])
    add("screen", ["D128", "B", "C8", "C32", "C128", "T1", "T4"])
    add("confirm", quartet)
    add("sustain", selected)
    add("parts", quartet, reps=[4, 5, 6])
    add("parts", ["IOn", "IOff"])
    for b in (100, 1000):
        add("parts", ["D128"], burst=b, reps=[1])
        add("burst", quartet + ["F1", "F4"], burst=b)
    add("repeat", selected)
    add("pool", ["C128+T1", "Pool2"])
    add("perf", quartet)
    got = {key: int(row["order"]) for key, row in rx_decision.index(rows).items()}
    check(
        got == expected,
        f"缺失或出场顺序不同 {expected.items()-got.items()}，多余 {got.items()-expected.items()}",
    )
    for row in rows:
        check(
            int(row["v9_limit"]) == (2 if row["variant"] == "Pool2" else 0)
            and int(row["v9_diag"]) == 0,
            "备用缓冲身份不符",
        )
        check(row["status"] == "OK", "存在未达目标输入或完成率的轮次，不能作为有效成绩")


def timestamps(d, name):
    meta = json.loads((d / (name + ".delta.json")).read_text())
    return restore(d / (name + ".delta.zst"), meta).view("<i8")


def stalls(out, rows):
    """对同一条超时行情逐笔拆分耗时。连续序号段仅为观察单位，不代表独立的原因。"""
    data = []
    windows = pa.audit.read(out / "windows.csv")
    episodes = (
        pa.audit.read(out / "slow-episodes.csv") if (out / "slow-episodes.csv").exists() else []
    )
    for r in rows:
        if r["phase"] not in ("confirm", "sustain", "repeat"):
            continue
        tag = r["trial"]
        series = [w for w in windows if w["trial"] == tag]
        runs = [z for z in episodes if z["trial"] == tag]
        n = int(r["n"])
        slow = int(r["over1ms_n"])
        check(
            sum(int(w["over1ms_n"]) for w in series)
            == slow
            == sum(int(z["messages"]) for z in runs),
            "异常数量不符",
        )
        rec = dict(
            trial=tag,
            phase=r["phase"],
            variant=r["variant"],
            rep=r["rep"],
            n=n,
            slow=slow,
            episodes=len(runs),
            longest=int(r["longest_ms_run"]),
            windows=len(series),
            affected=sum(int(w["over1ms_n"]) > 0 for w in series),
            peak_in_window=max(int(w["over1ms_n"]) for w in series),
        )
        if slow:
            d = out / "evidence" / tag
            begin = int(r["warm"]) * int(r["rate"])
            sel = slice(begin, begin + n)
            send = timestamps(d, "send").reshape(-1, 2)[sel, 0]
            book = timestamps(d, "t10")[sel]
            mask = (book - send) > 1_000_000
            check(
                mask.sum() == slow
                and np.isclose((book - send).mean() / 1000, float(r["send_book_mean_us"])),
                "还原后超时样本或均值不符",
            )
            ranges = (
                np.flatnonzero(np.diff(np.r_[False, mask, False])).reshape(-1, 2) + begin + 100001
            )
            check(
                [(int(z["first"]), int(z["last"])) for z in runs]
                == [(i, j - 1) for i, j in ranges],
                "异常序号不符",
            )
            feed = timestamps(d, "t2")[sel][mask]
            comm = feed - send[mask]
            after = book[mask] - feed
            check((comm >= 0).all() and (after >= 0).all(), "时序错误")
            del feed, send, book
        else:
            comm = after = np.empty(0, dtype=np.int64)
        pre = int((10 * comm > 9 * (comm + after)).sum())
        post = int((10 * after > 9 * (comm + after)).sum())
        rec.update(
            communication_dominates=pre,
            after_feed_dominates=post,
            mixed=slow - pre - post,
            slow_contribution_us=(comm + after).sum() / n / 1000,
            slow_comm_contribution_us=comm.sum() / n / 1000,
            slow_after_contribution_us=after.sum() / n / 1000,
        )
        data.append(rec)
    pa.table(out / "stalls.csv", data)


def incidents(out, rows):
    """各取正式对照里首次出现明显单阶段慢行情的轮次，保留前后帧和 CPU 采样。"""
    path = out / "slow-episodes.csv"
    if not path.exists():
        return
    events = pa.audit.read(path)
    examples = []
    counts = []
    for field, tag in (("comm_us", "communication"), ("after_us", "after")):
        choices = [
            x
            for x in events
            if "/confirm-" in x["trial"] and float(x[field]) > 0.90 * float(x["total_us"])
        ]
        if not choices:
            continue
        trial = choices[0]["trial"]
        event = max((x for x in choices if x["trial"] == trial), key=lambda x: float(x[field]))
        (row,) = [r for r in rows if r["trial"] == trial]
        d = out / "evidence" / trial
        send = timestamps(d, "send").reshape(-1, 2)[:, 0]
        feed = timestamps(d, "t2")
        book = timestamps(d, "t10")
        ix = int(event["worst_seq"]) - 100001
        check(
            send[ix] == int(event["start_ns"])
            and feed[ix] == int(event["recv_ns"])
            and book[ix] == int(event["book_ns"]),
            "异常时间戳",
        )
        rate = int(row["rate"])
        lo = max(rate * int(row["warm"]), ix - rate // 1000)
        hi = min(rate * (int(row["warm"]) + int(row["seconds"])), ix + rate // 200 + 1)
        for i in range(lo, hi):
            examples.append(
                dict(
                    example=tag,
                    trial=trial,
                    seq=100001 + i,
                    reference=int(ix == i),
                    offset_ms=1000 * (i - ix) / rate,
                    total_us=(book[i] - send[i]) / 1000,
                    comm_us=(feed[i] - send[i]) / 1000,
                    after_us=(book[i] - feed[i]) / 1000,
                    send_ns=int(send[i]),
                    recv_ns=int(feed[i]),
                    book_ns=int(book[i]),
                )
            )
        prior = {}
        for r in pa.audit.read(d / "cpu.csv"):
            left = prior.get(r["role"])
            prior[r["role"]] = r
            if not left or not int(left["time_ns"]) <= send[ix] < int(r["time_ns"]):
                continue

            def diff(key):
                return int(r[key]) - int(left[key])

            counts.append(
                dict(
                    example=tag,
                    trial=trial,
                    seq=ix + 100001,
                    role=r["role"],
                    span_ms=diff("time_ns") / 1e6,
                    runtime_ms=(
                        diff("runtime_ns") / 1e6 if left["runtime_ns"] and r["runtime_ns"] else ""
                    ),
                    voluntary=diff("voluntary"),
                    involuntary=diff("involuntary"),
                )
            )
    pa.table(out / "incident.csv", examples)
    pa.table(out / "incident-cpu.csv", counts)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("tmp", type=Path)
    p.add_argument("out", type=Path)
    a = p.parse_args()
    tmp, out = a.tmp.resolve(), a.out.resolve()
    base = tmp / "runs/receive"
    checks = []
    files = list(base.glob("*/*/checked.json"))
    check(len(files) == len(list(base.glob("*/*/trial.json"))), "存在未完成轮次")
    for f in sorted(files):
        checks.append(audit_trial(tmp, out, f.parent, json.loads(f.read_text())))
    pa.table(out / "checks.csv", checks)
    controls(out)
    identity(tmp, out)
    rx_results.export(tmp, out, CFG, final=True)
    rx_decision.export(out, CFG)
    rows = pa.audit.read(out / "trials.csv")
    h, t = rx_decision.pick(pa.audit.read(out / "summary.csv"))
    verify_design(rows, h, t)
    for rep in range(1, 5):
        seq = [r["variant"] for r in rows if r["phase"] == "confirm" and int(r["rep"]) == rep]
        check(
            seq == runner.sequence("confirm", ["D128", h, t, h + "+" + t], rep, 0), "四组交错顺序"
        )
    check(len(checks) == len(rows), "试验总数不符")
    stalls(out, rows)
    incidents(out, rows)
    path_evidence.verify(out)
    print("正式四格，控制检查，动态库，证据、窗口和阈值交叉核验完成")


if __name__ == "__main__":
    main()
