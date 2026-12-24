#!/usr/bin/env bash
# 在仓库根执行。保留 CSV、图、Excel 和核验证据，成功时只移除新建的临时构建树。
set -euo pipefail
export study=$PWD/benchmarks/writer_study
export QW_SCRATCH=$(mktemp -d)
export QW_BUILD=$QW_SCRATCH/b MPLCONFIGDIR=$QW_SCRATCH/mpl
export PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
export PYTHONPATH=$QW_SCRATCH/python:$PWD/build/e2e-python:$PWD/scripts:$study
export QW_RESULTS=$(realpath -m "${QW_RESULTS:-$PWD/results/benchmarks/writer-cde-$(date -u +%Y%m%dT%H%M%SZ)}")
trap 'if [ $? = 0 ]; then rm -r -- "$QW_SCRATCH"; else echo "未完成，检查 $QW_SCRATCH" >&2; fi' EXIT
python3 -c "import numpy,matplotlib,PIL; assert __debug__"
if ! python3 -c 'import openpyxl,xlsxwriter' 2>/dev/null; then
 python3 -m pip install --no-cache-dir --target "$QW_SCRATCH/python" XlsxWriter==3.3.7 openpyxl==3.1.5
fi
if test -z "${QW_FONT:-}"; then
 export QW_FONT=$QW_SCRATCH/Noto.otf
 curl -fsSL -o "$QW_FONT" https://raw.githubusercontent.com/notofonts/noto-cjk/Sans2.004/Sans/OTF/SimplifiedChinese/NotoSansCJKsc-Regular.otf
 echo "2c76254f6fc379fddfce0a7e84fb5385bb135d3e399294f6eeb6680d0365b74b  $QW_FONT" | sha256sum -c -
fi
if [ "${1:-}" != "--redraw" ]; then
 mkdir -p "$(dirname "$QW_RESULTS")"
 mkdir "$QW_RESULTS"
 lib=$PWD/.deps/arrow-26.0.0/usr/lib/x86_64-linux-gnu
 opts=()
 if test -e "$lib/cmake/Arrow/ArrowConfig.cmake"; then
   opts+=("-DArrow_DIR=$lib/cmake/Arrow" "-DParquet_DIR=$lib/cmake/Parquet")
 fi
 cmake -S . -B "$QW_BUILD" -G Ninja -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=OFF \
 -DQBOOK_BUILD_PIPELINE=ON -DQBOOK_BUILD_PERSISTENCE=ON -DQBOOK_BUILD_SERVICE=ON \
 -DQBOOK_BUILD_BENCHMARKS=ON -DCMAKE_EXPORT_COMPILE_COMMANDS=ON "${opts[@]}"
 cmake --build "$QW_BUILD" -j7 --target qbook_latency
 for script in build codec_service_build next_build tail_build; do
   python3 "$study/$script.py" "$QW_BUILD"
 done
 python3 "$study/cde_stall.py" --build
 { date -u; uname -a; git rev-parse HEAD; lscpu | grep -vi flags; cmake --version; g++ --version; sha256sum "$QW_BUILD"/{next/study/study,cde-stall/study}; ldd "$QW_BUILD"/next/study/study | grep -E "libqbook_zmq|parquet|arrow"; sudo -n perf --version || true; } > "$QW_RESULTS/environment.txt"
 python3 -u "$study/cde_run.py" pilot main
 python3 -u "$study/cde_stall.py" --run C D E
 python3 -u "$study/cde_run.py" stages switch stat pin burst
fi
python3 "$study/cde_cpu_join.py"
python3 "$study/cde_pace_report.py" "$QW_RESULTS"
python3 "$study/cde_stall.py" --summarize
python3 "$study/cde_report.py"
