"""离线检查统计定义、阶段边界、缺测和批次关联。"""

import hashlib
import json
import runpy
from pathlib import Path
import tempfile
import unittest
import numpy as np

helpers = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/analyse-e2e-benchmarks.py")
)
stats, completion_times = helpers["stats"], helpers["completion_times"]
compact = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/compact-e2e.py")
)


class CompactTests(unittest.TestCase):
    def test_distribution_preserves_extremes_and_counts(self):
        for samples in ([0, 0], [0, 1, 1, 2000000]):
            result = helpers["distribution"](np.array(samples))
            self.assertEqual(sum(result["counts"]), len(samples))
            self.assertEqual(len(result["edges_ns"]), len(result["counts"]) + 1)
            self.assertEqual(len(result["quantiles_us"]), 500)
            self.assertEqual(result["quantiles_us"][0], 0)
            self.assertEqual(result["quantiles_us"][-1], samples[-1] / 1000)

    def test_restore_checks_digest_and_trial(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            meta = dict(status="CHECKED", rate=10000)
            data = dict(status="VALID", rate=10000, added_s=10000)
            digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
            archive = dict(trial=d.name, sha256=digest, measurement=data)
            path = d / "compact.json"
            path.write_text(json.dumps(archive))
            self.assertEqual(helpers["archived"](d, meta), data)
            with self.assertRaisesRegex(ValueError, "轮次"):
                helpers["archived"](d, dict(meta, rate=50000))
            data["added_s"] = 0
            path.write_text(json.dumps(archive))
            with self.assertRaisesRegex(ValueError, "校验和"):
                helpers["archived"](d, meta)

    def test_cleanup_filters_files_and_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp).resolve()
            keep, raw = d / "keep.bin", d / "send.bin"
            keep.write_bytes(b"test")
            raw.write_bytes(b"data")
            self.assertEqual(compact["files"](d, dict(mode="cal")), [raw])
            raw.unlink()
            raw.symlink_to(keep)
            with self.assertRaisesRegex(ValueError, "异常路径"):
                compact["files"](d, dict(mode="cal"))

    def test_failed_exit_prevents_cleanup(self):
        with self.assertRaisesRegex(ValueError, "进程失败"):
            compact["validate"](
                None, dict(rate=1, warm=1, seconds=1, guard=1, exits=[0, 1])
            )


class MeasurementTests(unittest.TestCase):
    def test_rank(self):
        values = stats(np.arange(1, 1001, dtype=np.int64) * 1000)
        self.assertEqual(
            values, dict(mean=500.5, p50=500, p95=950, p99=990, p999=999, max=1000)
        )

    def test_bad_times(self):
        for a in ([], [-1, 2]):
            with self.assertRaises(ValueError):
                stats(np.array(a))

    def test_mixed_and_close(self):
        # 初始化占 1023 行，首条订单触发写入，其他记录分别在 Close 写出。
        batches = [
            dict(file=f + ".parquet", rows=n, time=t)
            for f, n, t in [
                ("orders", 1024, 3),
                ("orders", 1, 7),
                ("trades", 1, 8),
                ("cancels", 1, 9),
            ]
        ]
        result = completion_times(np.array([0, 2, 1, 0]), batches, 1023)
        self.assertEqual(result.tolist(), [3, 9, 8, 7])
        with self.assertRaises(ValueError):
            completion_times(np.array([0, 2, 1, 0]), batches[:-1], 1023)

    def test_invalid_type(self):
        with self.assertRaises(ValueError):
            completion_times(np.array([3]), [], 0)

    def test_bad_batch_order(self):
        with self.assertRaises(ValueError):
            completion_times(
                np.array([0, 0]),
                [dict(file="orders.parquet", rows=1, time=i) for i in (1, 2)],
                0,
            )


if __name__ == "__main__":
    unittest.main()
