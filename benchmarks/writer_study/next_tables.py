"""用固定配对顺序生成比较表和图表底稿，短时筛查与长测分别统计。"""

from collections import defaultdict
from statistics import median

from combo_audit import need, read, rows
from next_audit import write
from next_plan import BASE, ENC, FINAL, S4

# 名称、数值单位、从列值转为显示值的除数
FIELDS = {
    "market_p999_us": ("Feed 接收 → 订单簿更新  P99.9", "µs", 1),
    "writer_p99_us": ("订单簿更新 → Writer Add  P99", "µs", 1),
    "trades_due_batch_p999_us": ("计划发送 → 成交批写  P99.9", "ms", 1000),
    "batch_p999_us": ("订单簿更新 → 全部批写  P99.9", "ms", 1000),
    "write_pct": ("后台批写时间占比", "%", 1),
    "drain_pct": ("前台等交接位置的时间占比", "%", 1),
    "bg_cpu": ("后台线程 CPU", "%", 1),
    "writer_total_cpu": ("前台与后台合计 CPU", "%", 1),
    "bytes_event": ("五个文件合计 ÷ 行情总数", "字节/条", 1),
    "market_mean_us": ("Feed 接收 → 订单簿更新  平均", "µs", 1),
    "market_p99_us": ("Feed 接收 → 订单簿更新  P99", "µs", 1),
    "market_max_us": ("Feed 接收 → 订单簿更新  最慢", "µs", 1),
    "over_ms_pct": ("Feed 接收 → 订单簿更新超 1 ms 比例", "%", 1),
    "send_book_p999_us": ("实际发送 → 订单簿更新  P99.9", "µs", 1),
    "scheduled_book_p999_us": ("计划发送 → 订单簿更新  P99.9", "µs", 1),
    "writer_p999_us": ("订单簿更新 → Writer Add  P99.9", "µs", 1),
    "orders_due_batch_p999_us": ("计划发送 → 订单批写  P99.9", "ms", 1000),
    "cancels_due_batch_p999_us": ("计划发送 → 撤单批写  P99.9", "ms", 1000),
    "batch_mean_us": ("订单簿更新 → 全部批写  平均", "ms", 1000),
    "send_batch_p999_us": ("实际发送 → 全部批写  P99.9", "ms", 1000),
    "write_mean_us": ("每批 WriteTable 平均耗时", "µs", 1),
    "post_mean_us": ("交出 → 后台开写 平均", "µs", 1),
    "calls_s": ("每秒开始批写次数", "批/秒", 1),
    "writer_cpu": ("前台线程 CPU", "%", 1),
    "service_cpu": ("服务进程 CPU", "%", 1),
    "peak_mib": ("进程峰值 RSS 抽样", "MiB", 1),
    "peak_unadded": ("已更新尚未 Add 的抽样峰值", "条", 1),
    "peak_unwritten": ("已更新尚未批写的抽样峰值", "条", 1),
    "record_block_ms": ("Record Queue 满累计等待", "ms", 1),
    "feed_block_ms": ("Feed Queue 满累计等待", "ms", 1),
    "close_ms": ("关闭写入器耗时", "ms", 1),
    "sent_s": ("发送速率", "条/秒", 1),
    "book_s": ("更新速率", "条/秒", 1),
    "written_s": ("批写回调速率", "条/秒", 1),
}
SCENES = {
    "timer": "10 ms 应用范围",
    "encode": "撤单与成交编码",
    "slots": "交接容量",
    "sync": "三类文件同时到期",
    "timegrid": "等待时限",
    "sparse": "清淡行情",
    "burst": "突发 1,250 条/ms",
    "mechanism": "同一机制对照",
    "cross": "编码与容量交叉",
    "guard": "100 万复核",
    "detail": "逐笔诊断",
    "normal": "常态复验",
    "high": "高负载复验",
    "steady": "60 秒持续验证",
    "recheck": "60 秒反序补测",
}
HEADLINE = list(FIELDS)[:9]


def difference(a, b):
    return None if a == 0 else 100 * (b - a) / a


def paired(root, data):
    groups = defaultdict(dict)
    for x in data:
        groups[x["phase"], x["rate"], x["index"]][x["label"]] = x

    def pick(phase):
        return {
            "timer": [
                (BASE, other) for other in ("V9_0_clock_10", "V9_0_T_10", "V9_0_CT_10", "V9_0_OCT_10")
            ],
            "encode": [(BASE, other) for other in ("C_0_none_0", "T_0_none_0", ENC)],
            "slots": [(ENC, other) for other in ("E_1_none_0", "E_2_none_0", S4)]
            + [("E_2_none_0", S4)],
            "mechanism": [("E_1_OCT_10", "E_2_OCT_10")],
            "burst": [(BASE, S4), ("E_2_none_0", S4)],
            "sparse": [(BASE, FINAL), (S4, FINAL)],
            "sync": [("E_0_OCT_10", "E_2_OCT_10"), ("E_0_OCT_10", FINAL)],
            "timegrid": [
                (FINAL, other) for other in ("E_4_OCT_5", "E_4_OCT_20", "E_4_T_10", "E_4_CT_10")
            ],
            "cross": [(BASE, "V9_4_none_0"), (BASE, ENC), (ENC, S4), ("V9_4_none_0", S4), (BASE, S4)],
            "normal": [(BASE, FINAL), (BASE, S4), (S4, FINAL)],
            "guard": [(BASE, FINAL), (BASE, S4), (S4, FINAL)],
        }.get(phase, [(BASE, FINAL)])

    pairs = []
    by = defaultdict(list)
    for (phase, rate, index), arms in groups.items():
        for old, new in pick(phase):
            if not old in arms or not new in arms:
                continue
            a, b = arms[old], arms[new]
            need(a["seconds"] == b["seconds"] and a["burst"] == b["burst"], "对照条件不一致")
            for key, (name, unit, scale) in FIELDS.items():
                prev = a[key] / scale
                now = b[key] / scale
                entry = dict(
                    phase=phase,
                    rate=rate,
                    baseline=old,
                    candidate=new,
                    metric=key,
                    metric_cn=name,
                    unit=unit,
                    index=index,
                    baseline_value=prev,
                    candidate_value=now,
                    difference=now - prev,
                    change_pct=difference(prev, now),
                    both_windows_ok=a["all_ok"] and b["all_ok"],
                    earlier=old if a["epoch"] < b["epoch"] else new,
                )
                pairs.append(entry)
                by[phase, rate, old, new, key].append(entry)
    comparison = []
    for (phase, rate, old, new, key), trial in by.items():
        a = [x["baseline_value"] for x in trial]
        b = [x["candidate_value"] for x in trial]
        left = median(a)
        right = median(b)
        comparison.append(
            dict(
                phase=phase,
                rate=rate,
                baseline=old,
                candidate=new,
                metric=key,
                metric_cn=FIELDS[key][0],
                unit=FIELDS[key][1],
                pairs=len(trial),
                valid_pairs=sum(x["both_windows_ok"] for x in trial),
                baseline_median=left,
                candidate_median=right,
                delta=right - left,
                change_pct=difference(left, right),
                median_paired_delta=median(x["difference"] for x in trial),
                lower_count=sum(x["difference"] < 0 for x in trial),
                baseline_min=min(a),
                baseline_max=max(a),
                candidate_min=min(b),
                candidate_max=max(b),
            )
        )
    write(root / "paired.csv", pairs)
    write(root / "comparisons.csv", comparison)
    return comparison


def summary_rows(comparison):
    return [
        v
        for v in comparison
        if v["phase"] in ("normal", "high", "steady", "recheck")
        and v["baseline"] == BASE
        and v["candidate"] == FINAL
        and v["metric"] in HEADLINE
    ]


def validation(root, data):
    calibration = read(root / "checks/sender/summary.json")
    tests = rows(root / "checks/timeout.csv")
    failures = rows(root / "checks/slots_integrated.csv")
    mock = rows(root / "checks/slots_mock.csv")
    need(
        calibration["send_ok"]
        and len(tests) == 52
        and all(x["passed"] == "1" and x["files_read"] == "5" for x in tests),
        "预检未通过",
    )
    need(
        len(failures) == 4
        and all(
            x["binary_sha"] == data[0]["binary_sha"]
            and x["injected_error"] == "EFBIG"
            and int(x["worker_exit"]) != 0
            and x["success_before_failure"] == x["callbacks_before_failure"]
            and int(x["verified"]) == 200000
            for x in failures
        ),
        "错误传播回归失败",
    )
    need(
        len(mock) == 3
        and all(t["foreground_failure_propagated"] == "true" and t["joined"] == "true" for t in mock),
        "满额异常回归",
    )
    # 正式窗口内各阶段的完成速率和停机后全量读回是两项独立检查。
    checks = []
    configs = set()
    for x in data:
        path = root / "trials" / x["name"]
        configs.add((path / "production.yaml").read_text())
        samples = rows(path / "counts.csv")
        need(len(samples) == x["seconds"], "每秒统计数量")
        need(x["all_ok"] == (x["rate_ok"] and x["written_ok"]), "窗口判定不一致")
        need(abs(x["written_s"] - x["rate"]) <= 0.01 * x["rate"] or not x["written_ok"], "批写速率")
        need(
            all(
                abs(x[k + "_s"] - sum(int(y[k]) for y in samples) / len(samples)) < 0.00001
                for k in ["sent", "received", "book", "added", "written"]
            ),
            "每秒完成速度",
        )
        checks.append(
            dict(
                name=x["name"],
                phase=x["phase"],
                rate=x["rate"],
                label=x["label"],
                measured=x["n"],
                verified=x["verified"],
                data_readback="PASS",
                sender=x["send_ok"],
                whole_window=x["all_ok"],
                record_blocks=x["record_blocks"],
                feed_blocks=x["feed_blocks"],
                sec_outside_1pct_received=x["off_received"],
                sec_outside_1pct_book=x["off_book"],
                sec_outside_1pct_add=x["off_added"],
                sec_outside_1pct_write=x["windows_off"],
                after_window=x["after_cut"],
                after_close_start=x["tail_closed"],
                over_ms=x["over_1ms"],
                timeout_batches=x["timeout_calls"],
                max_batch_age_us=x["max_oldest_us"],
                batch_count=x["physical_groups"],
                peak_inflight=x["peak_inflight"],
                peak_unwritten=x["peak_unwritten"],
            )
        )
    need(len(configs) == 1, "实验配置发生变化")
    write(root / "checks/validation.csv", checks)
    valid = []
    for phase in SCENES:
        for rate in sorted({x["rate"] for x in data if x["phase"] == phase}):
            batch = [x for x in data if x["phase"] == phase and x["rate"] == rate]
            valid.append(
                dict(
                    phase=phase,
                    scenario=SCENES[phase],
                    rate=rate,
                    variants=len({x["label"] for x in batch}),
                    runs=len(batch),
                    warm=batch[0]["warm"],
                    seconds=batch[0]["seconds"],
                    guard=batch[0]["guard"],
                    total_measured=sum(x["n"] for x in batch),
                    total_verified=sum(x["verified"] for x in batch),
                    sender_ok=sum(x["send_ok"] for x in batch),
                    window_ok=sum(x["all_ok"] for x in batch),
                    runs_with_record_full=sum(x["record_blocks"] > 0 for x in batch),
                    runs_with_feed_full=sum(x["feed_blocks"] > 0 for x in batch),
                    runs_with_any_close=sum(x["tail_closed"] > 0 for x in batch),
                )
            )
    write(root / "checks/scenarios.csv", valid)
    return valid
