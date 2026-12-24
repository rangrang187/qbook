"""从已有逐笔时间戳还原慢记录前方未完成的数量，不增加热路径计时。"""

import numpy as np
from pathlib import Path
import csv


def behind(d, begin, end, recv, book, add):
    data = []
    for key, x, y in [("market", recv, book), ("writer", book, add)]:
        delay = y[begin:end] - x[begin:end]
        for ns in [100000, 1000000]:
            ids = np.flatnonzero(delay > ns) + begin
            # 截至上一个阶段结束的时刻，有多少更早的序号尚未完成当前阶段。
            ahead = ids - np.searchsorted(y, x[ids], side="right")
            assert np.all(ahead >= 0)
            times = y[ids] - x[ids]
            waiting = np.maximum(0, y[ids - 1] - x[ids])
            data.append(
                dict(
                    stage=key,
                    above_us=ns // 1000,
                    n=len(ids),
                    median_ahead=float(np.median(ahead)) if len(ids) else None,
                    gt1024=int((ahead > 1024).sum()),
                    gt8192=int((ahead > 8192).sum()),
                    prev_over_half=int((2 * waiting >= times).sum()),
                    span_sum_ns=int(times.sum()),
                    prior_sum_ns=int(waiting.sum()),
                )
            )
    with (d / "tail.csv").open("w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=data[0].keys())
        wr.writeheader()
        wr.writerows(data)
