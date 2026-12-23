#!/usr/bin/env bash
# 用法：D=$(mktemp -d) && bash scripts/build-zmq.sh "$D"
# 默认构建库会在 probe 阶段重链。逐轮用 LD_PRELOAD 从三份冻结库中选定一份。
set -euo pipefail

if [[ $# != 1 || ! -d "$1" || -L "$1" ]]; then
    echo '需要一个已存在的仓库外临时空目录' >&2
    exit 2
fi
work=$(realpath -- "$1")
cd -- "$(dirname -- "$0")/.."
root=$(pwd -P)
if [[ "$work/" == "$root/"* || -n "$(find "$work" -mindepth 1 -print -quit)" ]]; then
    echo '拒绝写入仓库或者复用非空目录' >&2
    exit 2
fi
deps="$root/.deps/arrow-26.0.0/usr/lib/x86_64-linux-gnu/cmake"
if [[ ! -f "$deps/Arrow/ArrowConfig.cmake" || ! -f "$deps/Parquet/ParquetConfig.cmake" ]]; then
    deps=/usr/lib/x86_64-linux-gnu/cmake
fi
mkdir "$work"/{src,original,main,probe}
cp -a CMakeLists.txt cmake include src config tests scripts benchmarks third_party "$work/src/"
cmake -S "$work/src" -B "$work/b" -G Ninja \
    -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF -DQBOOK_STOCK_ZMQ_EXPERIMENT=ON -DQLIB_BUILD_TESTS=OFF \
    -DQBOOK_BUILD_PIPELINE=ON -DQBOOK_BUILD_PERSISTENCE=ON \
    -DQBOOK_BUILD_SERVICE=ON -DQBOOK_BUILD_BENCHMARKS=ON \
    -DArrow_DIR="$deps/Arrow" -DParquet_DIR="$deps/Parquet"

lib="$work/b/third_party/libzmq/lib/libzmq.so.5"
zmq_src="$work/src/third_party/libzmq"
cmake --build "$work/b" --parallel "${CMAKE_BUILD_PARALLEL_LEVEL:-8}" --target qbook_transport
cp -L "$lib" "$work/original/libzmq.so.5"

# 由原仓库内的生成器校验固定 src 内容，再原地改临时副本。
python3 -B scripts/zmq_variants.py "$zmq_src"
cmake --build "$work/b" --parallel "${CMAKE_BUILD_PARALLEL_LEVEL:-8}" --target libzmq
cp -L "$lib" "$work/main/libzmq.so.5"

python3 -B scripts/zmq_probe.py "$zmq_src"
cmake --build "$work/b" --parallel "${CMAKE_BUILD_PARALLEL_LEVEL:-8}" --target libzmq
cp -L "$lib" "$work/probe/libzmq.so.5"

sha256sum "$work"/{original,main,probe}/libzmq.so.5
