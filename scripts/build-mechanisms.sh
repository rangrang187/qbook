#!/usr/bin/env bash
# 用法 bash scripts/build-mechanisms.sh /tmp/空目录
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $# == 1 && -d $1 && ! -L $1 ]] || exit 2
D=$(realpath -- "$1")
bash scripts/build-zmq.sh "$D"
python3 -B - "$D" <<'PY'
from pathlib import Path
import sys,shutil
sys.path.insert(0,"scripts")
import zmq_variants,mechanism_rx,mechanism_tx
root = Path(sys.argv[1]).resolve()
lib = root / "src/third_party/libzmq"
src = lib / "src"
if root.is_relative_to(Path.cwd()) or src.resolve()!=src or not (src/"qz_policy.hpp").is_file():
    raise ValueError("请使用仓库外的专用临时构建目录")
# 从上一步的默认源码恢复到仅包含 I/O 策略的版本，排除旧详细诊断探针。
for name in ("epoll.cpp","session_base.cpp","stream_engine_base.cpp"):
    p = src / name
    if p.is_symlink() or p.stat().st_nlink != 1:
        raise ValueError(name)
    shutil.copyfile(zmq_variants.ORIGIN / name,p)
for name in ("qz_trace.hpp","qz_policy.hpp","qz_delivery.hpp"):
    (src/name).unlink(missing_ok=True)
zmq_variants.generate(lib)
mechanism_rx.apply(src)
mechanism_tx.apply(src)
PY
cmake --build "$D/b" --parallel 8 --target qbook_transport
mkdir "$D/mech"
cp -L "$D/b/third_party/libzmq/lib/libzmq.so.5" "$D/mech/libzmq.so.5"
sha256sum "$D"/{mech,original}/libzmq.so.5
