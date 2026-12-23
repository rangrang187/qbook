#!/usr/bin/env bash
# 只处理新建的临时目录。冻结原 V3+V6、分段诊断和候选库，切换只靠子进程 LD_PRELOAD。
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1
[[ $# == 2 && -d $1 && ! -L $1 && $2 =~ ^(init|trace|path|parts)$ ]] || exit 2
D=$(realpath -- "$1")
[[ "$D" != "$PWD"* && "$D" != / ]] || exit 2
if [[ $2 == init ]]; then
    bash scripts/build-mechanisms.sh "$D"
    cp -a "$D/src/third_party/libzmq/src" "$D/base"
    cp "$D/b/benchmarks/latency/qbook_transport" "$D/oldexe"
    exit 0
fi
python3 -B - "$D" "$2" <<'PY'
from pathlib import Path
import sys,shutil
sys.path.insert(0,"scripts")
root=Path(sys.argv[1])
src=root/"src/third_party/libzmq/src"
if not (root/"base/qtx.hpp").is_file() or src.resolve()!=src or root.is_relative_to(Path.cwd()):
    raise ValueError("请先完成 init")
if sys.argv[2]=="parts":
    # 在刚刚构建的 path 上附加探针，冻结的 path 库不重链。
    import path_probe
    if not (src/"qp7.hpp").exists() or not (root/"path/libzmq.so.5").is_file():
        raise ValueError("请先完成 path")
    path_probe.patch(src)
    sys.exit(0)
# 从冻结的 V3+V6 恢复，变动的文件用新 mtime，避免 ninja 复用旧目标。
for original in (root/"base").rglob("*"):
    if not original.is_file(): continue
    p=src/original.relative_to(root/"base")
    if p.is_symlink() or p.stat().st_nlink!=1: raise ValueError(p)
    if original.read_bytes()!=p.read_bytes(): shutil.copyfile(original,p)
if sys.argv[2]=="trace":
    import path_probe
    path_probe.patch(src)
else:
    import path_v7,path_buffers,path_pool,path_probe
    (src/"qp7.hpp").unlink(missing_ok=True)
    path_v7.patch(src)
    path_buffers.patch(src)
    path_probe.notify(src)
    shutil.copyfile("benchmarks/transport/PathPool.h",root/"src/benchmarks/transport/PathPool.h")
    pub=root/"b/benchmarks/latency/Publisher.cpp"
    orig=root/"base-publisher.cpp"
    if not orig.exists(): shutil.copyfile(pub,orig)
    shutil.copyfile(orig,pub)
    path_pool.patch(pub)
PY
target=libzmq
if [[ $2 == path ]]; then target=qbook_transport; fi
cmake --build "$D/b" --target "$target" --parallel 8
mkdir -p "$D/$2"
cp -L "$D/b/third_party/libzmq/lib/libzmq.so.5" "$D/$2/libzmq.so.5"
if [[ $2 == path ]]; then cp "$D/b/benchmarks/latency/qbook_transport" "$D/newexe"; fi
sha256sum "$D/$2/libzmq.so.5"
