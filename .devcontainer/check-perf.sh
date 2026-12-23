#!/usr/bin/env bash
# 重建后以 VS Code 的普通用户运行。只检查权限和计数，不测量 qbook。
set -euo pipefail
export LC_ALL=C

if ! command -v sudo >/dev/null; then
    echo "未找到 sudo，请先在 VS Code 中重建 qbook 开发容器。" >&2
    exit 1
fi

diagnose() {
    echo "sudo perf 未能取得正数 cycles。请检查容器权限、内核策略和虚拟机 PMU。" >&2
    grep -E '^(CapBnd|NoNewPrivs|Seccomp):' /proc/self/status >&2
    printf 'perf_event_paranoid=%s\n' "$(cat /proc/sys/kernel/perf_event_paranoid)" >&2
    exit 1
}

tmp=$(mktemp -d)
trap 'rm -r -- "$tmp"' EXIT
sudo -n perf --version || diagnose
sudo -n perf stat -x ';' -e cycles -o "$tmp/stat" -- \
    /usr/bin/python3 -IS -c 'import os; print(os.geteuid()); sum(range(200000))' \
    > "$tmp/uid" || diagnose

if [[ $(<"$tmp/uid") != "$(id -u)" || $EUID == 0 ]]; then
    echo "被测程序应以当前普通用户运行，请检查 sudo perf 入口。" >&2
    exit 1
fi

# perf 在事件不受支持或没有实际计数时也可能返回 0。
cycles=$(awk -F ';' '$3 == "cycles" && $1 ~ /^[0-9]+$/ && $1 > 0 {print $1; exit}' "$tmp/stat")
if [[ -z $cycles ]]; then
    cat "$tmp/stat" >&2
    diagnose
fi
printf 'sudo perf 通过，cycles=%s，工作负载 UID=%s\n' "$cycles" "$EUID"
