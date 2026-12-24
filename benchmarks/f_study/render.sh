#!/bin/bash
set -eu
export OPENBLAS_NUM_THREADS=1
python3 -B benchmarks/f_study/files.py
python3 -B benchmarks/f_study/stalls.py
python3 -B benchmarks/f_study/pairs.py
python3 -B benchmarks/f_study/report.py
