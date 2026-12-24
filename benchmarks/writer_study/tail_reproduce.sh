#!/usr/bin/env bash
# 从仓库根目录执行。默认创建新目录，只在临时目录中编译 Release。
# --redraw 复用汇总数据，--audit 先按原始时间戳重新验算。两者都不启动服务。
set -euo pipefail
study=$PWD/benchmarks/writer_study
test -f "$study/tail_run.py"
mode=${1:---run}
case $mode in
    --run) export QW_RESULTS=${QW_RESULTS:-"$PWD/results/benchmarks/writer-tail-$(date -u +%Y%m%dT%H%M%SZ)"}
        QW_RESULTS=$(realpath -m "$QW_RESULTS")
        mkdir -p "$(dirname "$QW_RESULTS")"
        mkdir "$QW_RESULTS" "$QW_RESULTS/checks" ;;
    --redraw|--audit) QW_RESULTS=$(realpath "${2:?指定已有的结果目录}")
        export QW_RESULTS
        test -d "$QW_RESULTS/trials";;
    *) echo "bash $0 [--redraw 结果目录 | --audit 结果目录]" >&2; exit 2;;
esac
QW_SCRATCH=$(mktemp -d)
export QW_SCRATCH QW_BUILD="$QW_SCRATCH/b" MPLCONFIGDIR="$QW_SCRATCH/mpl"
export PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
export PYTHONPATH="$QW_SCRATCH/python:$PWD/build/e2e-python:$PWD/scripts:$study${PYTHONPATH:+:$PYTHONPATH}"
finish() {
    if [[ $1 = 0 || $mode != --run ]]; then rm -r -- "$QW_SCRATCH"; else echo "本次未完成，保留 $QW_SCRATCH" >&2; fi
}
trap 'finish $?' EXIT
python3 -c 'import numpy,matplotlib,PIL; assert __debug__'
if ! python3 -c 'import openpyxl,xlsxwriter' 2>/dev/null; then
    python3 -m pip install --no-cache-dir --target "$QW_SCRATCH/python" XlsxWriter==3.3.7 openpyxl==3.1.5
fi
if [[ -z ${QW_FONT:-} ]]; then
    export QW_FONT="$QW_SCRATCH/Noto.otf"
    curl -fsSL -o "$QW_FONT" https://raw.githubusercontent.com/notofonts/noto-cjk/Sans2.004/Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Regular.otf
    echo "2c76254f6fc379fddfce0a7e84fb5385bb135d3e399294f6eeb6680d0365b74b  $QW_FONT" | sha256sum -c -
fi
if [[ $mode == --run ]]; then
    opts=()
    lib=$PWD/.deps/arrow-26.0.0/usr/lib/x86_64-linux-gnu
    if [[ -f "$lib/cmake/Arrow/ArrowConfig.cmake" ]]; then
        opts+=("-DArrow_DIR=$lib/cmake/Arrow" "-DParquet_DIR=$lib/cmake/Parquet")
    fi
    cmake -S . -B "$QW_BUILD" -G Ninja -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF \
        -DQBOOK_BUILD_PIPELINE=ON -DQBOOK_BUILD_PERSISTENCE=ON -DQBOOK_BUILD_SERVICE=ON \
        -DQBOOK_BUILD_BENCHMARKS=ON -DCMAKE_EXPORT_COMPILE_COMMANDS=ON "${opts[@]}"
    cmake --build "$QW_BUILD" -j7 --target qbook_latency
    for script in build codec_service_build next_build tail_build; do
        python3 "$study/$script.py" "$QW_BUILD"
    done
    python3 "$study/tail_replay.py" build
    python3 "$study/tail_deep.py" "$QW_BUILD"
    python3 "$study/tail_memory.py" --build
    python3 "$study/tail_book.py" "$QW_BUILD"
    python3 "$study/tail_env.py"
    history=${QW_HISTORY:-"$PWD/results/benchmarks/writer-next"}
    if [[ -f "$history/focus.csv" ]]; then
        python3 "$study/tail_history.py" "$history" "$QW_RESULTS/history"
    fi
    # 独立服务串行执行。普通文件与内存文件的实际顺序为磁、内、内、磁、磁、内。
    python3 -u "$study/tail_block.py" warmup first branchpilot deep files
    python3 -u "$study/tail_book.py" --run A 1 F 1 --seconds 15
    python3 -uc 'import tail_block; tail_block.paired([("disk",3),("ram",3)])'
    python3 -u "$study/tail_block.py" reverse third
    if sudo -n perf record -e dummy -k mono --switch-events --no-buildid -o "$QW_SCRATCH/switch.test" -- true >/dev/null 2>&1; then
        for arm in A F; do python3 -u "$study/tail_switch.py" run "$arm" 2; done
    else
        python3 -u "$study/tail_book.py" --run A 2 F 2 --seconds 60
    fi
    python3 -u "$study/tail_block.py" branch
    if sudo -n perf stat -e cycles,instructions -- true > "$QW_RESULTS/checks/perf-check.log" 2>&1 && grep -qE '[0-9]+ +cycles' "$QW_RESULTS/checks/perf-check.log"; then
        python3 -u "$study/tail_perf.py" run stat:A:1 stat:B:1 stat:B:2 stat:A:2 record:A:1 record:B:1
    else
        echo "Perf 权限或事件不可用，未采集线程计数及调用栈。" >&2
    fi
    python3 -u "$study/tail_block.py" replay
    (cd "$QW_BUILD" && sha256sum -c "$QW_RESULTS/checks/binaries.sha256")
fi
if [[ $mode != --redraw ]]; then
    python3 "$study/tail_audit.py" "$QW_RESULTS"
fi
for script in tail_plots tail_excel tail_package; do
    python3 "$study/$script.py" "$QW_RESULTS"
done
echo "$QW_RESULTS"
