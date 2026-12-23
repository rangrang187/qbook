"""每一轮均为全新进程。每组版本交替执行，命名依次为编码、槽位、计时文件、毫秒数。"""

BASE = "V9_0_none_0"
ENC = "E_0_none_0"
# 按短测结果考察 10 ms，作为实验条件；没有把它当作业务 SLA。
S4 = "E_4_none_0"
FINAL = "E_4_OCT_10"
PHASES = (
    "timer",
    "encode",
    "slots",
    "sync",
    "timegrid",
    "sparse",
    "burst",
    "mechanism",
    "cross",
    "guard",
    "detail",
    "normal",
    "high",
    "steady",
    "recheck",
)


def matrix(phase, rate, arms, reps=3, duration=(1, 4, 1), burst=0, detail=False):
    for i in range(reps):
        if len(arms) == 2:
            seq = arms[::-1] if i % 4 in (1, 2) else arms
        else:
            j = i % len(arms)
            seq = arms[j:] + arms[:j]
            if len(arms) != 3 and i % 2:
                seq = seq[::-1]
        for label in seq:
            yield dict(
                phase=phase,
                label=label,
                rate=rate,
                index=i + 1,
                duration=duration,
                burst=burst,
                detail=detail,
            )


def plan(name):
    if name == "timer":
        yield from matrix(
            "timer", 100000, [BASE, "V9_0_T_10", "V9_0_OCT_10", "V9_0_clock_10", "V9_0_CT_10"]
        )
    elif name == "encode":
        yield from matrix("encode", 1250000, [BASE, "C_0_none_0", "T_0_none_0", ENC])
    elif name == "slots":
        yield from matrix("slots", 1250000, [ENC, "E_1_none_0", "E_2_none_0", "E_4_none_0"])
    elif name == "sync":
        yield from matrix("sync", 100000, ["E_0_OCT_10", "E_2_OCT_10", "E_4_OCT_10", "E_4_none_0"])
    elif name == "timegrid":
        # 比较各类都设期限与只动稀疏类型；只对计时门槛做扫描。
        yield from matrix(
            "timegrid", 100000, ["E_4_OCT_5", "E_4_OCT_10", "E_4_OCT_20", "E_4_CT_10", "E_4_T_10"]
        )
    elif name == "sparse":
        yield from matrix("sparse", 10000, [BASE, "E_4_none_0", "E_4_OCT_10", "E_4_OCT_20"])
    elif name == "burst":
        yield from matrix("burst", 1250000, [BASE, ENC, "E_2_none_0", "E_4_none_0"], burst=1250)
    elif name == "mechanism":
        yield from matrix("mechanism", 100000, ["E_1_OCT_10", "E_2_OCT_10"])
    elif name == "cross":
        # 交叉验证旧编码/新编码与原单槽/多槽，其他因素不变。
        yield from matrix("cross", 1250000, [BASE, "V9_4_none_0", ENC, S4])
    elif name == "guard":
        yield from matrix("guard", 1000000, [BASE, S4, FINAL])
    elif name == "detail":
        for rate in (100000, 1250000):
            yield from matrix("detail", rate, [BASE, FINAL], reps=1, detail=True)
    elif name == "normal":
        yield from matrix("normal", 100000, [BASE, S4, FINAL], duration=(5, 15, 2))
    elif name == "high":
        yield from matrix("high", 1250000, [BASE, FINAL], reps=4, duration=(5, 15, 2))
    elif name == "steady":
        yield from matrix("steady", 1250000, [BASE, FINAL], reps=1, duration=(5, 60, 2))
    elif name == "recheck":
        # 首轮长测有两次超过 100 毫秒的批写。另列反序复验，不覆盖原轮次。
        yield from matrix("recheck", 1250000, [FINAL, BASE], reps=1, duration=(5, 60, 2))
    else:
        raise ValueError(name)
