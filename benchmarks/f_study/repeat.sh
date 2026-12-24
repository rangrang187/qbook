#!/bin/bash
set -eu
export OPENBLAS_NUM_THREADS=1 PYTHONPATH=build/e2e-python
python3 -Bu benchmarks/f_study/gaps.py &
pid=$!
trap 'touch build/f-research/monitor-done; wait "$pid"' EXIT
python3 -Bu benchmarks/f_study/repeat.py
