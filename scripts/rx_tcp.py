"""V12 仅在仓库外的 ZeroMQ 实验副本试读 TCP。

QT_TRY=1/4 在 epoll 空返回时主动读取，命中即回事件循环。QT_DRAIN=1/4
在普通可读回调完成后追加读取，读空即止。二者互斥，0/0 为同库对照。
原来的 EPOLLIN 仍负责控制、背压与回退。接收端 QT_LOG 是整个 I/O
线程生存期的计数，含建簿、预热、保护和关闭，不能当成正式窗口计数。
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HEADER = r"""#pragma once
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

namespace q12 {
// 只由本 epoll 线程访问。保存的是 poll_entry，移除 fd 时先撤销观察。
struct state {
    typedef unsigned long long count;
    bool active = false, received = false;
    std::string log;
    void *watched = NULL, *current = NULL;
    size_t unused_capacity = 0;
    unsigned source = 0, try_budget = 0, drain_budget = 0;
    count arms = 0, disarms = 0, skipped = 0;
    count epoll = 0, epoll_empty = 0;
    count tries = 0, hits = 0, empty = 0, errors = 0, hit_bytes = 0;
    count reads = 0, read_calls = 0, bytes = 0, buffers = 0, reused = 0;

    static unsigned budget (const char *key) {
        const char *v = std::getenv (key);
        if (!v || !std::strcmp (v, "0")) return 0;
        if (!std::strcmp (v, "1")) return 1;
        if (!std::strcmp (v, "4")) return 4;
        return 5;
    }
    void init () {
        const char *role = std::getenv ("QZ_ROLE");
        if (!role || (std::strcmp (role, "full") && std::strcmp (role, "iso")))
            return;
        const unsigned t = budget ("QT_TRY"), d = budget ("QT_DRAIN");
        if (t > 4 || d > 4 || (t && d)) return;
        active = true;
        try_budget = t;
        drain_budget = d;
        if (const char *f = std::getenv ("QT_LOG")) log = f;
    }
    void arm (void *handle) {
        if (!active) return;
        if (watched) {
            ++skipped;
            return;  // 同一线程上的其他连接始终走原路径。
        }
        ++arms;
        watched = handle;
        unused_capacity = 0;
    }
    void remove (void *handle) {
        if (handle == watched) {
            ++disarms;
            watched = NULL;
            unused_capacity = 0;
        }
    }
    void record (unsigned origin, int rc, int err) {
        ++read_calls;
        received = rc > 0;
        if (received) {
            ++reads;
            bytes += rc;
        }
        if (origin < 2) return;
        ++tries;
        if (received) {
            ++hits;
            hit_bytes += rc;
        } else if (err == EAGAIN)
            ++empty;
        else
            ++errors;
    }
    ~state () {
        if (log.empty ()) return;
        std::FILE *f = std::fopen (log.c_str (), "wx");
        if (!f) return;
        std::fprintf (f, "{\"try_budget\":%u,\"drain_budget\":%u,"
            "\"arms\":%llu,\"disarms\":%llu,\"skipped\":%llu,"
            "\"epoll\":%llu,\"epoll_empty\":%llu,"
            "\"tries\":%llu,\"hits\":%llu,\"empty\":%llu,\"errors\":%llu,"
            "\"hit_bytes\":%llu,\"reads\":%llu,\"read_calls\":%llu,"
            "\"bytes\":%llu,\"buffers\":%llu,\"reused\":%llu}\n",
            try_budget, drain_budget, arms, disarms, skipped, epoll, epoll_empty,
            tries, hits, empty, errors, hit_bytes, reads, read_calls, bytes, buffers, reused);
        std::fclose (f);
    }
};
inline state &local () {
    static thread_local state s;
    return s;
}
}
"""

EMPTY = """            // V12B 的预算只在 epoll 没有任何事件时生效，控制事件照常优先。
            if (rx12.try_budget && rx12.watched) {
                const poll_entry_t *pe = static_cast<const poll_entry_t *> (rx12.watched);
                if (pe->fd != retired_fd && (pe->ev.events & EPOLLIN)) {
                    rx12.current = rx12.watched;
                    rx12.source = 2;
                    pe->events->in_event ();
                    rx12.current = NULL;
                }
            }
"""

EVENT = """            if (ev_buf[i].events & EPOLLIN) {
                rx12.current = ev_buf[i].data.ptr;
                rx12.source = 1;
                rx12.received = false;
                pe->events->in_event ();
                // V12C 每次都先走完原解码及 flush。回调可能销毁 engine，
                // 必须在下一次回调前重查撤销和 HWM 停读状态。
                for (unsigned j = 0; j < rx12.drain_budget && rx12.received
                      && rx12.watched == pe && pe->fd != retired_fd
                      && (pe->ev.events & EPOLLIN); ++j) {
                    rx12.source = 3;
                    rx12.received = false;
                    pe->events->in_event ();
                }
                rx12.current = NULL;
            }"""

READ = """        q12::state &rx12 = q12::local ();
        const bool observed = rx12.watched == _handle;
        const unsigned q12_source = rx12.current == _handle ? rx12.source : 0;
        // EAGAIN 后未推进解码器，保留本连接尚未写入的缓冲。
        // 只保存容量，缓冲地址仍归当前 engine 的 _inpos 所有。
        size_t bufsize = observed ? rx12.unused_capacity : 0;
        if (bufsize) {
            ++rx12.reused;
        } else {
            _decoder->get_buffer (&_inpos, &bufsize);
            if (observed) ++rx12.buffers;
        }
        const unsigned attempts = observed && q12_source == 2 ? rx12.try_budget : 1;
        int rc = -1;
        for (unsigned j = 0; j < attempts; ++j) {
            // Q12_READ_BEGIN
            rc = read (_inpos, bufsize);
            const int saved_error = rc < 0 ? errno : 0;
            // Q12_READ_DONE
            if (observed) rx12.record (q12_source, rc, saved_error);
            if (rc >= 0) break;
            errno = saved_error;
            if (saved_error != EAGAIN) break;
        }
        if (observed)
            rx12.unused_capacity = (rx12.try_budget || rx12.drain_budget)
                && rc < 0 && errno == EAGAIN ? bufsize : 0;"""


def apply(src: Path):
    """须先构建 path 完整副本。支持在 path_probe 探针之前或之后安装。"""
    src = Path(src).resolve(strict=True)
    if src.is_relative_to(ROOT) or src.name != "src" or not (src / "qp7.hpp").is_file():
        raise ValueError("需要仓库外临时 V7 实验副本")
    changes = {}

    def edit(name, key, value):
        path = src / name
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("拒绝修改链接或特殊文件")
        text = changes.get(path)
        if text is None:
            text = path.read_text()
        if text.count(key) != 1:
            raise ValueError(f"V12 锚点不唯一 {name} {key!r}")
        changes[path] = text.replace(key, value)

    poller = "epoll.cpp"
    engine = "stream_engine_base.cpp"
    for name in (poller, engine):
        k = '#include "qp7.hpp"'
        edit(name, k, k + '\n#include "q12.hpp"')
    k = "    pe->fd = retired_fd;"
    edit(poller, k, "    q12::local ().remove (handle_);\n" + k)
    k = "    epoll_event ev_buf[max_io_events];"
    edit(
        poller,
        k,
        """    q12::state &rx12 = q12::local ();
    if (policy.tid && policy.spinning && !policy.budget_ns) rx12.init ();
""" + k,
    )
    k = "        if (n == -1) {"
    edit(poller, k, "        // Q12_EPOLL_RETURN\n" + k)
    k = "            ++policy.empty;"
    edit(poller, k, EMPTY + k)
    k = "            if (ev_buf[i].events & EPOLLIN)\n                pe->events->in_event ();"
    edit(poller, k, EVENT)
    k = "        policy.after (n);\n    }"
    edit(poller, k, k + "\n    rx12.epoll = policy.zero;\n    rx12.epoll_empty = policy.empty;")
    k = "    _socket->event_handshake_succeeded (_endpoint_uri_pair, 0);"
    edit(
        engine,
        k,
        k + """
    if (_options.type == ZMQ_SUB && _options.mechanism == ZMQ_NULL
        && !_options.conflate && !_options.heartbeat_interval
        && _endpoint_uri_pair.local.compare (0, 6, "tcp://") == 0)
        q12::local ().arm (_handle);""",
    )
    k = """        size_t bufsize = 0;
        _decoder->get_buffer (&_inpos, &bufsize);

        const int rc = read (_inpos, bufsize);"""
    edit(engine, k, READ)
    with (src / "q12.hpp").open("x") as output:
        output.write(HEADER)
    for path, text in changes.items():
        path.write_text(text)
