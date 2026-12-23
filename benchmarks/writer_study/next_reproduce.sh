#!/usr/bin/env bash
# 从仓库根目录运行。默认完整实验，--redraw <结果目录> 只核对、重绘已有表格。
# 编码回放复用 writer-codec 的两个异常样本；没有旧样本可用 --service 仅复现完整服务。
set -euo pipefail
study=$PWD/benchmarks/writer_study
export study PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
QW_SCRATCH=$(mktemp -d)
export QW_SCRATCH QW_BUILD="$QW_SCRATCH/b" MPLCONFIGDIR="$QW_SCRATCH/mpl"
export PYTHONPATH="$PWD/build/e2e-python:$PWD/scripts:$study:$QW_SCRATCH/python${PYTHONPATH:+:$PYTHONPATH}"
finish() {
    if [[ $1 = 0 ]]; then rm -r -- "$QW_SCRATCH"; else echo "检查本次临时目录 $QW_SCRATCH" >&2; fi
}
trap 'finish $?' EXIT
python3 -c 'import numpy,matplotlib,PIL'
if ! python3 -c 'import openpyxl,xlsxwriter' 2>/dev/null; then
    python3 -m pip install --no-cache-dir --target "$QW_SCRATCH/python" XlsxWriter==3.3.7 openpyxl==3.1.5
fi
if [[ -z ${QW_FONT:-} ]]; then
    export QW_FONT="$QW_SCRATCH/Noto.otf"
    curl -fsSL -o "$QW_FONT" https://raw.githubusercontent.com/notofonts/noto-cjk/Sans2.004/Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Regular.otf
    echo "2c76254f6fc379fddfce0a7e84fb5385bb135d3e399294f6eeb6680d0365b74b  $QW_FONT" | sha256sum -c -
fi
if [[ ${1:-} == --redraw ]]; then
    QW_RESULTS=$(realpath "${2:?需要现有结果目录}")
    export QW_RESULTS
    test -d "$QW_RESULTS/trials"
else
    export QW_RESULTS=${QW_RESULTS:-"$PWD/results/benchmarks/writer-next-$(date -u +%Y%m%dT%H%M%SZ)"}
    mkdir -p "$(dirname "$QW_RESULTS")"
    mkdir "$QW_RESULTS"
    mkdir "$QW_RESULTS/checks"
    opts=()
    lib=$PWD/.deps/arrow-26.0.0/usr/lib/x86_64-linux-gnu
    if [[ -f "$lib/cmake/Arrow/ArrowConfig.cmake" ]]; then
        opts+=("-DArrow_DIR=$lib/cmake/Arrow" "-DParquet_DIR=$lib/cmake/Parquet")
    fi
    cmake -S . -B "$QW_BUILD" -G Ninja -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF \
        -DQBOOK_BUILD_PIPELINE=ON -DQBOOK_BUILD_PERSISTENCE=ON -DQBOOK_BUILD_SERVICE=ON \
        -DQBOOK_BUILD_BENCHMARKS=ON -DCMAKE_EXPORT_COMPILE_COMMANDS=ON "${opts[@]}"
    cmake --build "$QW_BUILD" -j 6 --target qbook_latency
    for script in build codec_service_build next_build; do python3 "$study/$script.py" "$QW_BUILD"; done
    python3 "$study/next_prepare.py"
    if [[ ${1:-} != --service ]]; then
        for action in build screen confirm stats; do python3 "$study/next_codec.py" "$action"; done
    fi
    python3 -c 'import reduce,os,pathlib; reduce.compact(pathlib.Path(os.environ["QW_SCRATCH"])/"base")'
    python3 "$study/next_slots_check.py" "$QW_BUILD/next/study/study" --integrated
    python3 "$study/next_slots_fail.py" "$QW_BUILD/next/study/ParquetWriter.cpp" >"$QW_RESULTS/checks/slots_mock.csv"
    python3 "$study/next_timeout_check.py"
    for phase in timer encode slots sync timegrid sparse burst mechanism cross guard detail normal high steady recheck; do
        python3 "$study/next_run.py" "$phase"
    done
fi
if [[ -e $QW_RESULTS/codec/replay_summary.csv ]]; then python3 "$study/next_codec.py" plot; fi
python3 "$study/next_deadline_audit.py"
python3 "$study/next_report.py"
echo "$QW_RESULTS"
