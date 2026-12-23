FROM cpp-dev:latest
USER root

# 优先使用构建机内核对应的 Ubuntu 包。WSL 等没有匹配包时使用发行版工具。
RUN set -eu; \
    apt-get -o Dir::Etc::sourcelist=/etc/apt/sources.list.d/ubuntu.sources \
        -o Dir::Etc::sourceparts=- -o Acquire::Retries=3 update; \
    tools="linux-tools-$(uname -r)"; \
    if ! apt-cache show "$tools" >/dev/null 2>&1; then tools=linux-tools-generic; fi; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        sudo libcap2-bin "$tools"; \
    rm -rf /var/lib/apt/lists/*

# /usr/bin/perf 是 Ubuntu 的分发脚本。只给专用组可执行的 ELF 副本赋予 PERFMON。
COPY perf.sh /usr/local/bin/perf
RUN set -eu; \
    binary="/usr/lib/linux-tools/$(uname -r)/perf"; \
    if [ ! -x "$binary" ]; then \
        binary="$(find -L /usr/lib/linux-tools -type f -name perf | sort -V | tail -n 1)"; \
    fi; \
    "$binary" --version; \
    groupadd --system qbook-perf; \
    install -D -o root -g qbook-perf -m 0750 "$binary" /usr/local/libexec/qbook/perf; \
    setcap cap_perfmon=ep /usr/local/libexec/qbook/perf; \
    setcap -v cap_perfmon=ep /usr/local/libexec/qbook/perf; \
    chmod 0755 /usr/local/bin/perf; \
    printf '%s\n' 'ubuntu ALL=(root) NOPASSWD: /usr/local/bin/perf' > /etc/sudoers.d/qbook-perf; \
    chmod 0440 /etc/sudoers.d/qbook-perf; \
    visudo -cf /etc/sudoers

USER ubuntu
