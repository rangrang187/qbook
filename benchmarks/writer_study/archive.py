"""检查辅助组后归档小表。仅供本轮生成的目录使用。"""

from reduce import process, compact
import os, json, csv
from pathlib import Path

root = Path(os.environ["QW_RESULTS"])
for d in sorted(root.glob("test-*")):
    if not (d / "verified").exists():
        continue
    m = json.loads((d / "trial.json").read_text())
    assert m["phase"] == "probe" and m["status"] == "CHECKED"
    assert int((d / "verified").read_text()) == 120000
    with (d / "write.csv").open() as f:
        n = len(list(csv.DictReader(f)))
    with (d / "batches.csv").open() as f:
        assert n == len(list(csv.DictReader(f)))
    for p in [
        *d.glob("*.bin"),
        d / "final.txt",
        d / "waits.csv",
        *d.glob("parquet/*/*.parquet"),
    ]:
        p.unlink(missing_ok=True)
assert (root / "causal.png").exists()
for d in sorted(root.glob("cause-*")):
    if (d / "t2.bin").exists():
        process(d, False)
        assert (d / "causal_windows.csv").exists()
        compact(d)
