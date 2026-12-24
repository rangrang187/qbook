#!/bin/bash
set -eu
b=build/f-research
deps=$PWD/.deps/arrow-26.0.0/usr/lib/x86_64-linux-gnu/cmake
cmake -S . -B "$b" -G Ninja -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTING=ON -DQBOOK_BUILD_PIPELINE=ON -DQBOOK_BUILD_PERSISTENCE=ON -DQBOOK_BUILD_SERVICE=ON -DQBOOK_BUILD_BENCHMARKS=ON -DCMAKE_EXPORT_COMPILE_COMMANDS=ON -DArrow_DIR="$deps/Arrow" -DParquet_DIR="$deps/Parquet"
cmake --build "$b" -j 7 --target qbook_latency_component qbook_latency qbook_tests qbook_allocation_tests
