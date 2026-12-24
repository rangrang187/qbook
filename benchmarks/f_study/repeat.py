"""非达标轮仍保留原值。另补完整配对，不允许只补一边。"""

import json
from run import trial, out
from inspect_rows import load
from collections import Counter


def qualify():
    counts = Counter(
        r["idx"] for r in load(out) if r["phase"] == "long" and r["status"] == "OK"
    )
    return sum(n == 2 for n in counts.values())


if __name__ == "__main__":
    # 最多两次补测，若仍未达到六对，汇报真实有效数。
    for i in [7, 8]:
        if qualify() >= 6:
            break
        arms = ["F", "combine+lookup+pair2"]
        for arm in arms[:: 1 if i % 2 == 0 else -1]:
            trial("long", arm, 1250000, i, seconds=60)
    print("qualifying pairs", qualify(), flush=True)
