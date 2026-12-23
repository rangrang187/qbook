"""串行执行 V3 与订单列编码候选的服务对照。--check 可在已清理构建目录后复核。"""

import argparse
import fcntl
import hashlib
import json
import os
import subprocess
from pathlib import Path

import combo_audit
from codec_service_metrics import ORDERS, PERCENTILES, metrics, table
from combo_audit import NS, need, read, rows


def plan(args):
    if args.smoke:
        groups = [(100_000, 1, (1, 2, 1))]
    elif args.rate:
        groups = [(args.rate, args.pairs or 2, (5, 15, 2))]
    else:
        groups = [(100_000, 1, (1, 4, 1)), (1_250_000, 4, (5, 15, 2))]
    for rate, pairs, (warm, seconds, guard) in groups:
        for pair, order in enumerate(("AB", "BA", "BA", "AB")[:pairs], 1):
            for position, arm in enumerate(order, 1):
                variant, codec = ("V3", "default") if arm == "A" else (args.candidate, args.codec)
                yield {
                    "name": f"codec-{rate}-{pair}-{arm}",
                    "rate": rate,
                    "warm": warm,
                    "seconds": seconds,
                    "guard": guard,
                    "pair": pair,
                    "order": order,
                    "position": position,
                    "arm": arm,
                    "variant": variant,
                    "codec": codec,
                }


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def check_pages(d, expected):
    (orders,) = [x for x in rows(d / "compression.csv") if x["file"] == ORDERS]
    pages = rows(d / "pagecheck.csv")
    fields = [
        "seq",
        "order_id",
        "price",
        "qty",
        "new_qty",
        "event_ns",
        "recv_ns",
        "instrument_id",
        "side",
        "type",
        "action",
    ]
    need([x["column"] for x in pages] == fields and int(orders["rows"]) == expected, "订单列或行数")
    groups = (expected + 1023) // 1024
    for x in pages:
        dictionary = x["data_encoding"] == "RLE_DICTIONARY"
        need(
            int(x["rows"]) == expected
            and int(x["chunks"]) == int(x["data_pages"]) == groups
            and int(x["dictionary_pages"]) == (groups if dictionary else 0)
            and x["dictionary_encoding"] == ("PLAIN" if dictionary else "NONE")
            and int(x["recv_verified"]) == (expected if x["column"] == "recv_ns" else 0)
            and x["codec"] == "ZSTD",
            f"页或 recv_ns 核验异常 {x['column']}",
        )
    need(sum(int(x["chunk_bytes"]) for x in pages) == int(orders["compressed"]), "列块字节数")
    return int(orders["bytes"])


def inspect(d, job, create=False):
    combo_audit.TIMING["codec"] = job["warm"], job["seconds"], job["guard"]
    m, audit = combo_audit.inspect(d, "codec", job["rate"], "combo")
    need(all(m[key] == value for key, value in job.items()), "轮次身份异常")
    n = combo_audit.event_rows(m["rate"] * sum(combo_audit.TIMING["codec"]))[ORDERS]
    size = check_pages(d, n)
    start = audit["origin"] + m["warm"] * NS
    details = metrics(d, m, start, create)
    keys = (
        "verified",
        "n",
        "send_ok",
        "rate_ok",
        "sent_s",
        "received_s",
        "book_s",
        "added_s",
        "written_s",
        "writer_cpu",
        "bg_cpu",
        "writer_total_cpu",
        "service_cpu",
        "feed_cpu",
        "book_cpu",
        "peak_mib",
        "write_pct",
        "record_blocks",
        "feed_blocks",
        "record_failures",
        "feed_failures",
        "peak_unadded",
        "peak_unwritten",
        "pending_delta",
        "over_1ms",
        "tail_closed",
        "tail_write_ms",
        "close_ms",
        "parquet_bytes",
    )
    result = {
        **job,
        **{k: m[k] for k in keys},
        **details,
        "orders_bytes": size,
        "recv_verified": n,
        "tail_add_ms": m["drain_ms"],
        "late_growth_ms": audit["growth_ns"] / 1e6,
    }
    for key in (
        "market",
        "writer",
        "batch",
        "send_book",
        "send_add",
        "late",
        "scheduled_book",
        "send_batch",
    ):
        for tag in PERCENTILES:
            result[f"{key}_{tag}_us"] = m["stats"][key][tag]
    for key, count in audit["unfinished_at_cutoff"].items():
        result["unfinished_" + key] = count
    for key in ("sent", "received", "book", "added", "written"):
        result["off_seconds_" + key] = len(audit["off_seconds"].get(key, []))
    files = sorted(
        p
        for p in d.iterdir()
        if p.suffix in (".csv", ".log", ".yaml", ".json") and p.name not in ("waits.csv", "audit.json")
    )
    record = {**audit, "files": {p.name: digest(p) for p in files}, "result": result}
    if create:
        (d / "audit.json").write_text(json.dumps(record, indent=2, allow_nan=False))
    need(read(d / "audit.json") == record, "轮次审计、校验和或结果不符")
    print(
        d.name,
        m["variant"],
        "verified",
        m["verified"],
        "rate_ok",
        m["rate_ok"],
        "record block ms",
        round(result["record_block_ms"], 2),
        "writer P99 us",
        result["writer_p99_us"],
        flush=True,
    )
    return result, audit["origin"]


def execute(root, job):
    import reduce
    import run

    run.build = Path(os.environ["QW_BUILD"]) / "codec"
    run.out = root
    checker = Path(os.environ["QW_SCRATCH"]) / "pagecheck"
    n = combo_audit.event_rows(job["rate"] * (job["warm"] + job["seconds"] + job["guard"]))[ORDERS]
    tags = {"binary_sha256": digest(run.build / "study/study"), "checker_sha256": digest(checker)}
    process = reduce.process

    def before_cleanup(d):
        # run.trial 已完成五文件 schema、逐笔、快照和最终订单状态读回。
        # 页级验证和独立审计结束前禁止 compact，出现错误保留全部现场。
        (orders,) = (d / "parquet").glob("*/orders.parquet")
        recv = d / "recv_orders.bin"
        need(recv.stat().st_size == 8 * n, "recv_ns 原始序列长度")
        with (d / "pagecheck.csv").open("xb") as out, (d / "pagecheck.log").open("xb") as err:
            subprocess.run(
                [checker, orders, job["variant"], job["codec"], recv],
                stdout=out,
                stderr=err,
                check=True,
                timeout=900,
            )
        tags.update(recv_sha256=digest(recv), orders_sha256=digest(orders))
        path = d / "trial.json"
        path.write_text(json.dumps({**read(path), **job, **tags}, indent=2))
        process(d, clean=False)

    reduce.process = before_cleanup
    try:
        os.environ.update(QW_VARIANT=job["variant"], QW_CODEC=job["codec"], QW_ORDER_ROWS=str(n))
        run.trial(
            job["name"],
            kind="combo",
            phase="codec",
            stride=0,
            **{k: job[k] for k in ("rate", "warm", "seconds", "guard")},
        )
    finally:
        reduce.process = process


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--candidate", required=True, choices=[f"V{i}" for i in range(3, 11)])
    cli.add_argument("--codec", choices=("default", "fast"), default="default")
    cli.add_argument("--check", action="store_true")
    group = cli.add_mutually_exclusive_group()
    group.add_argument("--smoke", action="store_true")
    group.add_argument("--rate", type=int, help="追加独立长测的目标速率")
    cli.add_argument("--pairs", type=int, choices=range(1, 5), help="追加长测的配对数，默认两对")
    args = cli.parse_args()
    if not __debug__ or (args.pairs and not args.rate):
        cli.error("需要启用 Python 断言，--pairs 需和 --rate 一起使用")
    if args.rate is not None and (not 100_000 <= args.rate <= 2_000_000 or args.rate % 100):
        cli.error("速率应为 100,000 至 2,000,000 间的整百数")
    folder = "service_smoke" if args.smoke else f"service_{args.rate}" if args.rate else "service"
    root = Path(os.environ["QW_RESULTS"]).resolve()
    out = root / folder
    path = root / (folder + ".csv")
    jobs = list(plan(args))
    if not args.check:
        out.mkdir(exist_ok=True)
    with (root / ".lock").open("rb" if args.check else "ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = out / "plan.json"
        if not args.check and not saved.exists():
            saved.write_text(json.dumps(jobs, indent=2))
        need(read(saved) == jobs, "试验计划发生变化，保留原有轮次")
        results, previous, binaries = [], 0, set()
        for job in jobs:
            d = out / job["name"]
            create = not args.check and not d.exists()
            if create:
                execute(out, job)
            result, origin = inspect(d, job, create)
            need(origin > previous, "试验执行顺序与配对计划不符")
            previous = origin
            tags = read(d / "trial.json")
            binaries.add((tags["binary_sha256"], tags["checker_sha256"]))
            need(len(binaries) == 1, "实验中途替换了二进制")
            results.append(result)
            if create:
                from reduce import compact

                compact(d)
            if not args.check:
                pending = path.with_suffix(".tmp")
                pending.write_text(table(results))
                pending.replace(path)
        need(path.read_text() == table(results), "服务 CSV 与逐轮复核不符")


if __name__ == "__main__":
    main()
