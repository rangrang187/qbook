"""核对交付物，并将可直接阅读的表格、图像打包。归档不含临时二进制或原始行情。"""

from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
from zipfile import ZipFile, ZIP_DEFLATED
from xml.etree import ElementTree

from PIL import Image

from codec_replay import sha
from stage_reduce import rows


def verify(root):
    # 正式计数不含校准、捕获、短测和诊断。前两张汇总表不得重复计数。
    rounds = rows(root / "service_trials.csv")
    assert len({r["name"] for r in rounds}) == len(rounds) == 14
    assert Counter(int(r["rate"]) for r in rounds) == {100000: 2, 1000000: 4, 1250000: 8}
    for r in rounds:
        assert 100000 + int(r["rate"]) * (int(r["warm"]) + int(r["seconds"]) + int(r["guard"])) == int(
            r["verified"]
        )
    expected = sum(int(r["n"]) for r in rounds)
    assert sum(int(r["rows"]) for r in rows(root / "batch_plans.csv")) == expected
    assert len(rows(root / "by_file.csv")) == len(rounds) * 5
    assert len(rows(root / "blocked.csv")) == len(rounds)
    plans = [root / "replay" / phase for phase in ("main", "follow", "stress")]
    diag = root / "diagnosis/replay/stages"
    assert (
        len({json.loads((p / "manifest.json").read_text())["values_sha256"] for p in [*plans[:2], diag]})
        == 1
    )
    assert len({json.loads((p / "plan.json").read_text())["executable_sha256"] for p in plans}) == 1
    physical = {sha(p) for p in (plans[1] / "pages").glob("*.csv")}
    assert all(sha(p) in physical for p in (diag / "pages").glob("*.csv"))
    trials = sum(len(rows(p / "trials.csv")) for p in plans)
    assert trials == 186 and len(rows(diag / "trials.csv")) == 12
    captured = root / "capture/orders.parquet"
    assert sha(captured) == json.loads((root / "capture/selection.json").read_text())["sha256"]
    charts = sorted(root.glob("*.png"))
    for p in charts:
        with Image.open(p) as im:
            assert im.width >= 1600 and im.height >= 800
            im.verify()
    with ZipFile(root / "writer-codec.xlsx") as workbook:
        assert workbook.testzip() is None
        for path in workbook.namelist():
            if path.endswith(".xml"):
                ElementTree.fromstring(workbook.read(path))
        images = [p for p in workbook.namelist() if p.startswith("xl/media/")]
        assert {sha(p) for p in charts} == {hashlib.sha256(workbook.read(p)).hexdigest() for p in images}
    return dict(
        replays=trials,
        probed_replays=12,
        service_runs=len(rounds),
        service_events_checked=sum(int(r["verified"]) for r in rounds),
        service_events_measured=expected,
        plots=len(charts),
        panels_embedded=len(images),
    )


def package(root):
    result = verify(root)
    (root / "checks.json").write_text(json.dumps(result, indent=2) + "\n")
    # 用相对路径存表，便于解压复核。ZIP 里的图与单独提供的 PNG 逐字节一致。
    files = [
        p
        for pattern in [
            "*.png",
            "*.csv",
            "*.sha256",
            "*.txt",
            "*.xlsx",
            "checks.json",
            "capture/selection.json",
            "capture/pagecheck.csv",
            "sender-check/summary.json",
            "replay/*/trials.csv",
            "replay/*/summary.csv",
            "replay/*/plan.json",
            "replay/*/pages/*.csv",
            "diagnosis/replay/stages/trials.csv",
        ]
        for p in root.glob(pattern)
    ]
    for d in ["service", "service_1000000"]:
        files.extend((root / d).glob("*/series.csv"))
        files.extend((root / d).glob("*/pagecheck.csv"))
        files.extend((root / d).glob("*/resources.csv"))
        files.append(root / d / "plan.json")
    filename = root / "writer-codec.zip"
    with ZipFile(filename, "w", compression=ZIP_DEFLATED, compresslevel=3) as z:
        for f in sorted(set(files)):
            z.write(f, f.relative_to(root))
    with ZipFile(filename) as z:
        assert z.testzip() is None
        assert all(z.read(p.relative_to(root).as_posix()) == p.read_bytes() for p in files)
    print(result, filename.stat().st_size, "bytes")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("请启用 Python 断言")
    package(Path(sys.argv[1]).resolve())
