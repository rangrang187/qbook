"""串行对照 Writer 空闲等待和后台写入。重复执行时复核已完成的轮次。"""

import argparse
import json
import random

import run
from reduce import compact, process

KINDS = ("base", "spin", "async", "combo")
RATES = (100000, 500000, 1000000, 1200000, 1250000)


def plan(phase, confirm_rates=()):
    if phase == "diagnosis":
        for kind in KINDS:
            yield f"diagnosis-100000-{kind}-0", dict(
                phase=phase, kind=kind, rate=100000, warm=1, seconds=2, guard=1, stride=1
            )
        return

    rates = list(RATES if phase == "matrix" else confirm_rates)
    warm, seconds, guard = (1, 4, 1) if phase == "matrix" else (5, 15, 2)
    rng = random.Random(42)
    for rep in range(3):
        rng.shuffle(rates)
        for rate in rates:
            # 每个速率取平衡拉丁方的三行，三个重复中各版本占据三个不同位置。
            row = (RATES.index(rate) if rate in RATES else 0) + rep
            for offset in (0, 1, 3, 2):
                kind = KINDS[(row + offset) % 4]
                yield f"{phase}-{rate}-{kind}-{rep}", dict(
                    phase=phase, kind=kind, rate=rate, warm=warm,
                    seconds=seconds, guard=guard, stride=0,
                )


def check(d, params):
    meta = json.loads((d / "trial.json").read_text())
    expected = dict(params, status="CHECKED", exits=[0, 0], mode="C",
                    receive="low_latency", burst=0, pause=-1)
    if any(meta.get(k) != v for k, v in expected.items()):
        raise ValueError(f"{d} 参数不符或上次运行未完成，请保留并检查本轮证据")
    count = 100000 + meta["rate"] * (meta["warm"] + meta["seconds"] + meta["guard"])
    if int((d / "verified").read_text()) != count:
        raise ValueError(f"{d} 文件读回行数不符")
    if "receive_mode=low_latency" not in (d / "service.log").read_text():
        raise ValueError(f"{d} Feed 模式不符")
    if not (d / "summary.json").exists():
        # 子进程和读回已成功，但汇总被打断。恢复分析，无需再次发送。
        process(d)
    result = json.loads((d / "summary.json").read_text())
    if any(result.get(k) != v for k, v in meta.items()) or result["verified"] != count:
        raise ValueError(f"{d} 汇总与试验参数或读回不一致")
    bg = meta["kind"] in ("async", "combo")
    tid = d / "bg-tid"
    if tid.exists() != bg or (bg and int(tid.read_text()) <= 0):
        raise ValueError(f"{d} 后台线程不符")
    if (result["overlap_s"] > 0) != bg:
        raise ValueError(f"{d} WriteTable 与 Add 的重叠不符")
    if meta["stride"]:
        sleeps = json.loads((d / "idle.json").read_text())["sleep"]["n"]
        if (sleeps == 0) != (meta["kind"] in ("spin", "combo")):
            raise ValueError(f"{d} 空队列休眠次数异常")
        print(d.name, "bg", bg, "overlap/s", result["overlap_s"], "sleep", sleeps,
              flush=True)
    if not result["rate_ok"]:
        print(d.name, "速率筛查未通过，保留该轮统计并标注", flush=True)
    if (d / "parquet").exists() or any(d.glob("*.bin")):
        compact(d)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    phases = ("diagnosis", "matrix", "confirm")
    parser.add_argument("--phase", choices=(*phases, "all"), default="all")
    parser.add_argument("--confirm-rates", type=int, nargs="+", default=[])
    args = parser.parse_args()
    rates = args.confirm_rates
    if args.phase == "confirm" and not rates:
        parser.error("长测需提供 --confirm-rates")
    if len(set(rates)) != len(rates) or any(r <= 0 or r > 2000000 for r in rates):
        parser.error("长测速率须在 1 至 2000000 之间且不可重复")
    if not __debug__:
        parser.error("校验依赖 Python assert，请关闭 -O")
    run.out.mkdir(parents=True, exist_ok=True)
    for phase in phases if args.phase == "all" else [args.phase]:
        for name, params in plan(phase, rates):
            d = run.out / name
            if not d.exists():
                # trial 包含排他锁、磁盘预算、文件读回及 reduce.process。
                run.trial(name, **params)
            else:
                print("复核", name, flush=True)
            check(d, params)


if __name__ == "__main__":
    main()
