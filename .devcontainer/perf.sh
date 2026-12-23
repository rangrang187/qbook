#!/bin/sh
set -eu

if [ "$(/usr/bin/id -u)" != 0 ]; then
    exec /usr/bin/perf "$@"
fi

# perf 可以执行任意被测程序，先放弃 root 身份，避免以 root 运行工作区代码。
# 只有 perf 本身拥有文件能力，执行普通程序后该能力不会随之传递。
exec /usr/bin/setpriv --reuid=ubuntu --regid=ubuntu --groups=qbook-perf \
    --inh-caps=-all --reset-env -- /usr/local/libexec/qbook/perf "$@"
