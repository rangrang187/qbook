"""从逐批原始表独立核验交接。避免复用 NumPy 汇总及运行时配置函数。"""

from collections import deque

# 冻结本次实验的标签约定。第一组为撤单，第二组为成交。
_CODEC = {"V9": "V9", "C": "DPF:KKKZ", "T": "KKZ:DPBF", "E": "DPF:DPBF"}
_RANKS = {
    "p1": 100,
    "p5": 500,
    "p50": 5000,
    "p90": 9000,
    "p95": 9500,
    "p99": 9900,
    "p999": 9990,
    "p9999": 9999,
}


def _check(x, key, expected):
    if x[key] != expected:
        raise ValueError(f"{x['label']} {key} 期望 {expected}，收到 {x[key]}")


def _latency(x, prefix, delays):
    delays.sort()
    n = len(delays)
    values = {"min": delays[0] / 1000, "max": delays[-1] / 1000, "mean": sum(delays) / n / 1000}
    # 最近秩定义。所需的尾部样本不足一条时，原汇总应保留缺失值。
    for name, rank in _RANKS.items():
        pos = (rank * n - 1) // 10000
        values[name] = delays[pos] / 1000 if n * (10000 - rank) >= 10000 else None
    for name, value in values.items():
        _check(x, f"{prefix}_{name}_us", value)


def audit(x, groups, lo, hi):
    """lo、hi 为单调钟的纳秒时间戳。每个交接样本整段归属申请时刻所在的窗口。"""
    arm, k, mask, ms = x["label"].split("_")
    _check(x, "QN_CODEC", _CODEC[arm])
    _check(x, "QN_K", k)
    _check(x, "QN_MASK", mask)
    _check(x, "QN_MS", ms)
    # row.json 只保留 QN_*，同时传入 trial.json 字段时也核对订单参数。
    if "QW_VARIANT" in x or "QW_CODEC" in x:
        _check(x, "QW_VARIANT", "V9")
        _check(x, "QW_CODEC", "fast")
    if k not in {"0", "1", "2", "4", "8"} or hi - lo != x["seconds"] * 10**9:
        raise ValueError("交接容量或测量窗口错误")
    capacity = max(1, int(k))
    active = deque()
    previous_post = previous_done = peak = request_peak = 0
    overlap = drain = full = writes_over_ms = 0
    waits, posts = [], []
    for index, group in enumerate(groups):
        req, grant, post, begin, end, done = (
            int(group[field]) for field in ("request", "grant", "post", "write", "end", "callback")
        )
        if not (
            previous_post <= req <= grant <= post <= begin <= end <= done and previous_done <= begin
        ):
            raise ValueError(f"交接时间或顺序错误，批号 {index}")
        previous_post, previous_done = post, done
        selected = lo <= req < hi
        # 先扣掉申请前已成功回调的批次。如果正好满，最老的那批决定何时能再提交。
        while active and active[0][2] <= req:
            active.popleft()
        if len(active) == capacity:
            first, last, release = active[0]
            if release > grant:
                raise ValueError(f"未获得额度就开始准备，批号 {index}")
            full += int(selected)
            overlap += max(0, min(hi, grant, last) - max(lo, req, first))
        drain += max(0, min(hi, grant) - max(lo, req))
        active.append((begin, end, done))
        while active and active[0][2] <= post:
            active.popleft()
        peak = max(peak, len(active))
        if selected:
            request_peak = max(request_peak, len(active))
            waits.append(grant - req)
            posts.append(begin - post)
            writes_over_ms += int(end - begin > 1_000_000)
    if not waits or peak > capacity:
        raise ValueError("正式窗口无申请记录或在途峰值越界")
    _check(x, "peak_inflight", peak)
    _check(x, "drain_pct", 100 * drain / (hi - lo))
    _check(x, "full_overlap_pct", 100 * overlap / (hi - lo))
    _latency(x, "drain", waits)
    _latency(x, "post", posts)
    late = sum(t > 1_000_000 for t in posts)
    return dict(
        request_batches=len(waits),
        request_full=full,
        request_post_peak=request_peak,
        request_drain_over_100us=sum(t > 100_000 for t in waits),
        request_post_over_ms=late,
        request_write_over_ms=writes_over_ms,
        request_post_over_ms_pct=100 * late / len(waits),
    )
