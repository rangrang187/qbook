#!/usr/bin/env bash
# 在 qbook 根目录运行。传入之前的 capture 目录可复用包含真实 recv_ns 的固定订单输入。
# 加 --redraw <已有结果目录> 可直接复核与重绘，不编译、不运行服务。
set -euo pipefail
root=$PWD
export study=$root/benchmarks/writer_study
export PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1
if [[ ${1:-} == --redraw ]]; then
    QW_RESULTS=$(realpath "${2:?需要完整实验目录}")
    export QW_RESULTS
    test -f "$QW_RESULTS/diagnosis/replay/stages/manifest.json"
else
    export QW_RESULTS=$root/results/benchmarks/writer-codec/$(date -u +%Y%m%dT%H%M%SZ)
    mkdir -p "$(dirname "$QW_RESULTS")"
    mkdir "$QW_RESULTS"
fi
QW_SCRATCH=$(mktemp -d)
export QW_SCRATCH
trap 'rm -r -- "$QW_SCRATCH"' EXIT
export QW_BUILD=$QW_SCRATCH/b MPLCONFIGDIR=$QW_SCRATCH/mpl
export PYTHONPATH="$root/build/e2e-python:$root/scripts:$study:$QW_SCRATCH/python${PYTHONPATH:+:$PYTHONPATH}"
python3 -c 'import numpy, matplotlib, PIL'
if ! python3 -c 'import xlsxwriter' 2>/dev/null; then
    python3 -m pip install --no-cache-dir --target "$QW_SCRATCH/python" XlsxWriter==3.3.7
fi
if [[ -z ${QW_FONT:-} ]]; then
    export QW_FONT="$QW_SCRATCH/NotoSansCJKsc-Regular.otf"
    curl -fsSL -o "$QW_FONT" https://raw.githubusercontent.com/notofonts/noto-cjk/Sans2.004/Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Regular.otf
    echo "2c76254f6fc379fddfce0a7e84fb5385bb135d3e399294f6eeb6680d0365b74b  $QW_FONT" | sha256sum -c -
fi

candidate=(--candidate V9 --codec fast)
verify_and_render() {
    python3 "$study/codec_replay.py" audit
    python3 "$study/codec_service.py" "${candidate[@]}" --check
    python3 "$study/codec_service.py" "${candidate[@]}" --rate 1000000 --pairs 2 --check
    python3 "$study/codec_diagnose.py" check
    python3 "$study/codec_diagnose.py" plot
    python3 "$study/codec_overview.py" "$QW_RESULTS"
    python3 "$study/codec_report.py" "$QW_RESULTS"
    python3 "$study/codec_bundle.py" "$QW_RESULTS"
    echo "$QW_RESULTS"
}
if [[ ${1:-} == --redraw ]]; then
    verify_and_render
    exit 0
fi
export lib="$root/.deps/arrow-26.0.0/usr/lib/x86_64-linux-gnu"
opts=()
link=()
if [[ -f "$lib/cmake/Arrow/ArrowConfig.cmake" ]]; then
    opts+=("-DArrow_DIR=$lib/cmake/Arrow" "-DParquet_DIR=$lib/cmake/Parquet")
    link+=(-isystem "$lib/../../include" "-L$lib" "-Wl,-rpath,$lib")
fi
cmake -S . -B "$QW_BUILD" -G Ninja -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF \
    -DQBOOK_BUILD_PIPELINE=ON -DQBOOK_BUILD_PERSISTENCE=ON -DQBOOK_BUILD_SERVICE=ON \
    -DQBOOK_BUILD_BENCHMARKS=ON -DCMAKE_EXPORT_COMPILE_COMMANDS=ON "${opts[@]}"
cmake --build "$QW_BUILD" -j 7 --target qbook_latency
python3 "$study/build.py" "$QW_BUILD"
c++ -std=c++23 -O2 -Wall -Wextra "${link[@]}" "$study/codec_pages.cpp" -lparquet -larrow -o "$QW_SCRATCH/pagecheck"
"$QW_SCRATCH/pagecheck" --capabilities > "$QW_RESULTS/capabilities.csv"
python3 "$study/codec_service_build.py" "$QW_BUILD"
python3 "$study/codec_replay.py" build
python3 "$study/codec_diagnose.py" build
bash "$study/codec_environment.sh"
python3 -c 'import run; run.trial("sender-check", kind="cal", rate=1250000, warm=5, seconds=15, guard=2, phase="codec")'
if [[ -n ${1:-} ]]; then
    mkdir "$QW_RESULTS/capture"
    cp -- "$1"/{selection.json,from.txt,orders.parquet} "$QW_RESULTS/capture/"
else
    python3 "$study/codec_capture.py"
fi
"$QW_SCRATCH/pagecheck" "$QW_RESULTS/capture/orders.parquet" V3 default > "$QW_RESULTS/capture/pagecheck.csv"
python3 "$study/codec_service.py" --smoke --candidate V9
python3 "$study/codec_replay.py" smoke
python3 "$study/codec_replay.py" smoke --input stress --arms V{3..10}:default V9:{fast,snappy,none} V10:{fast,snappy,none}
python3 "$study/codec_replay.py" run main
python3 "$study/codec_replay.py" run follow --arms V3:default V6:default V9:default V10:default \
    V6:fast V9:fast V10:fast V9:snappy V10:snappy V9:none V10:none
python3 "$study/codec_replay.py" run stress --input stress --arms V{3..10}:default V6:fast V9:fast V10:fast

# 固定本次复核用的版本。控制组和候选使用同一个二进制，先后顺序互换。
python3 "$study/codec_diagnose.py" run "${candidate[@]}"
python3 "$study/codec_service.py" "${candidate[@]}"
python3 "$study/codec_service.py" "${candidate[@]}" --rate 1000000 --pairs 2
python3 "$study/codec_files.py"
verify_and_render
