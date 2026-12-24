#!/usr/bin/env bash
# 记录实测的主机、库文件、工具和实验副本指纹，不采集用户环境变量。
set -euo pipefail
{
    git rev-parse HEAD
    uname -a
    lscpu
    cat /sys/fs/cgroup/cpu.max 2>/dev/null || true
    cat /sys/fs/cgroup/memory.max 2>/dev/null || true
    getconf CLK_TCK
    grep 'CMAKE_BUILD_TYPE:\|CMAKE_CXX_FLAGS_RELEASE:\|^\(Arrow\|Parquet\)_DIR:' "$QW_BUILD/CMakeCache.txt"
    c++ --version
    python3 --version
    python3 -c 'from importlib.metadata import version; print({i:version(i) for i in ("numpy","matplotlib","Pillow","XlsxWriter")})'
    ldd "$QW_BUILD/codec/study/study"
    sha256sum "$QW_BUILD"/{study/study,codec/study/study} "$QW_SCRATCH"/{pagecheck,codec_replay,diag/codec_replay}
    sha256sum "$QW_FONT"
} > "$QW_RESULTS/environment.txt"
sha256sum benchmarks/writer_study/*.{py,h,inc,sh,cpp} src/{ParquetWriter.cpp,Threads/*.cpp} \
    benchmarks/e2e/MarketGenerator.{cpp,h} benchmarks/writer_study/baseline.yaml > "$QW_RESULTS/sources.sha256"
