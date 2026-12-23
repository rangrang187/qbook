#!/usr/bin/env bash
# 用法 bash scripts/build-receive.sh "$D" init|rx|parts|interest
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1
[[ $# == 2 && -d $1 && ! -L $1 && $2 =~ ^(init|rx|parts|interest)$ ]] || exit 2
D=$(realpath -- "$1")
[[ "$D" != "$PWD"* && "$D" != / ]] || exit 2
if [[ $2 == init ]]; then
    bash scripts/build-path.sh "$D" init
    bash scripts/build-path.sh "$D" path
    cp -a "$D/src/third_party/libzmq/src" "$D/path-src"
    exit
fi
python3 - "$D" "$2" <<'PY'
import sys, shutil
from pathlib import Path
sys.path.insert(0, "scripts")
import rx_handoff, rx_tcp
d = Path(sys.argv[1])
src = d/"src/third_party/libzmq/src"
if (not (d/"path-src/qp7.hpp").exists() or src.resolve()!=src
        or d.is_relative_to(Path.cwd()) or (d/"path-src").resolve()!=d/"path-src"):
    raise ValueError("仅允许在临时构建目录生成")
# 在独立副本生成完整补丁，比较后再替换内容发生变化的文件。
import tempfile
with tempfile.TemporaryDirectory(dir=d) as sandbox:
    dst=Path(sandbox)/"src"
    shutil.copytree(d/"path-src", dst)
    if sys.argv[2] in ("parts","interest"):
        import path_probe
        path_probe.patch(dst)
    rx_handoff.apply(dst)
    rx_tcp.apply(dst)
    if sys.argv[2] in ("parts","interest"):
        import rx_probe
        rx_probe.apply(dst)
    if sys.argv[2]=="interest":
        import rx_interest
        rx_interest.apply(dst)
    for p in dst.rglob("*"):
        if not p.is_file(): continue
        target=src/p.relative_to(dst)
        if target.is_symlink() or (target.exists() and target.stat().st_nlink!=1):
            raise ValueError(target)
        if not target.exists() or target.read_bytes()!=p.read_bytes():
            shutil.copyfile(p,target)
PY
cmake --build "$D/b" --parallel 8 --target libzmq
mkdir -p "$D/$2"
cp -L "$D/b/third_party/libzmq/lib/libzmq.so.5" "$D/$2/libzmq.so.5"
sha256sum "$D/$2/libzmq.so.5"
