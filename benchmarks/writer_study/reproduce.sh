#!/usr/bin/env bash
# 从仓库根目录执行。无参数复现初次研究，加 combo 复现等待 × 并行对照。
set -euo pipefail
root=$(pwd)
study=benchmarks/writer_study
export PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1
export PYTHONPATH="$root/build/e2e-python:$root/scripts${PYTHONPATH:+:$PYTHONPATH}"
python3 -c 'import numpy, matplotlib, PIL'
case "${1:-original}" in
    original) suite=writer-study ;;
    combo) suite=writer-combo ;;
    stages) suite=writer-stages ;;
    *) echo '用法：bash benchmarks/writer_study/reproduce.sh [original|combo|stages]' >&2; exit 2 ;;
esac
export QW_RESULTS="$root/results/benchmarks/$suite/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$(dirname "$QW_RESULTS")"
mkdir "$QW_RESULTS"
scratch=$(mktemp -d)
trap 'rm -r -- "$scratch"' EXIT
export QW_BUILD="$scratch/build" MPLCONFIGDIR="$scratch/mpl"
if [[ $suite == writer-combo || $suite == writer-stages ]]; then
    export PYTHONPATH="$PYTHONPATH:$scratch/python"
    if ! python3 -c 'import xlsxwriter' 2>/dev/null; then
        python3 -m pip install --no-cache-dir --target "$scratch/python" XlsxWriter==3.3.7
    fi
fi
lib="$root/.deps/arrow-26.0.0/usr/lib/x86_64-linux-gnu"
extra=()
if [[ -f "$lib/cmake/Arrow/ArrowConfig.cmake" ]]; then
    extra+=("-DArrow_DIR=$lib/cmake/Arrow" "-DParquet_DIR=$lib/cmake/Parquet")
fi
cmake -S . -B "$QW_BUILD" -G Ninja -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF \
    -DQBOOK_BUILD_PIPELINE=ON -DQBOOK_BUILD_PERSISTENCE=ON -DQBOOK_BUILD_SERVICE=ON \
    -DQBOOK_BUILD_BENCHMARKS=ON -DCMAKE_EXPORT_COMPILE_COMMANDS=ON "${extra[@]}"
cmake --build "$QW_BUILD" -j 7 --target qbook_latency qbook_e2e_bench
python3 "$study/build.py" "$QW_BUILD"
if [[ $suite == writer-stages ]]; then
    export QW_SCRATCH="$scratch"
    if [[ -z ${QW_FONT:-} ]]; then
        export QW_FONT="$scratch/NotoSansCJKsc-Regular.otf"
        curl -fsSL -o "$QW_FONT" https://raw.githubusercontent.com/notofonts/noto-cjk/Sans2.004/Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Regular.otf
        echo "2c76254f6fc379fddfce0a7e84fb5385bb135d3e399294f6eeb6680d0365b74b  $QW_FONT" | sha256sum -c -
    fi
    python3 "$study/stage_build.py" "$QW_BUILD"
    pages_flags=()
    if [[ ${#extra[@]} -gt 0 ]]; then
        pages_flags=("-I$root/.deps/arrow-26.0.0/usr/include" "-L$lib" "-Wl,-rpath,$lib")
    fi
    c++ -std=c++23 -O2 "$study/stage_pages.cpp" "${pages_flags[@]}" -lparquet -larrow -o "$scratch/pages"
    { git rev-parse HEAD; uname -a; lscpu; cat /sys/fs/cgroup/cpu.max 2>/dev/null || true
      ldd "$QW_BUILD/probed/study/study"
      sha256sum "$QW_BUILD"/{study/study,probed/study/study}
    } > "$QW_RESULTS/environment.txt"
    sha256sum "$study"/*.{py,inc,sh,cpp,csv} > "$QW_RESULTS/sources.sha256"
    python3 "$study/stage_run.py"
    "$scratch/pages" "$QW_RESULTS"
    python3 "$study/stage_reduce.py"
    python3 "$study/stage_report.py" "$QW_RESULTS"
    test -s "$QW_RESULTS/stages.png"
    test -s "$QW_RESULTS/writer-stages.xlsx"
    rm -- "$QW_RESULTS/probe-1-sample.parquet"
    gzip -1 "$QW_RESULTS"/probe-*/stages_raw.csv
    echo "$QW_RESULTS"
    exit 0
fi
if [[ $suite == writer-combo ]]; then
    { git rev-parse HEAD; uname -a; lscpu; cat /sys/fs/cgroup/cpu.max 2>/dev/null || true
      ldd "$QW_BUILD/study/study"
      sha256sum "$QW_BUILD/study/study" "$study"/{idle.py,parallel.inc,build.py}
    } > "$QW_RESULTS/environment.txt"
    sha256sum "$study"/*.{py,inc,sh} > "$QW_RESULTS/sources.sha256"
    python3 "$study/combo_run.py" --confirm-rates 1250000
    python3 "$study/build.py" "$QW_BUILD" --observe-drain
    python3 "$study/combo_drain.py"
    python3 "$study/combo_audit.py" --confirm-rates 1250000
    python3 "$study/combo_report.py"
    echo "$QW_RESULTS"
    exit 0
fi
{ git rev-parse HEAD; uname -a; lscpu; ldd "$QW_BUILD/study/study"; sha256sum "$QW_BUILD"/{study/study,qbook_e2e_bench}; } > "$QW_RESULTS/environment.txt"
run_writer_group() { python3 "$study/run.py" "$@"; }
run_writer_group probe
flock "$QW_RESULTS/.lock" python3 "$study/check_failure.py"
run_writer_group causal
PYTHONPATH="$PYTHONPATH:$study" python3 -c 'import causal, os; from pathlib import Path; causal.plot(Path(os.environ["QW_RESULTS"]))'
python3 "$study/archive.py"
run_writer_group detail
python3 "$study/idle.py"
run_writer_group idle
run_writer_group search 1000000 1250000
run_writer_group control 1250000
run_writer_group split 100000 3 base buffer handoff async defer
run_writer_group split 1250000 3 base async buffer handoff defer
run_writer_group standard 1250000 3 base async
run_writer_group final 1250000 3 base async
python3 "$study/per_file.py"
PYTHONPATH="$PYTHONPATH:$study" python3 -c 'import idle, os; from pathlib import Path; idle.plot(Path(os.environ["QW_RESULTS"]))'
python3 "$study/report.py"
python3 "$study/audit.py"
echo "$QW_RESULTS/index.html"
