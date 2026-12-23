"""仅在仓库外的 Linux libzmq 副本试验 XPUB 的发送端读空路径。

B 先交付当前批次，再用原 ypipe 的 CAS 确认读空。C 在 CAS 前有限自旋。
D 在原 I/O 线程分段查看发布游标，段间仍回到非阻塞 epoll。
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HEADER = r"""#pragma once
#include "qtx.hpp"

namespace qp7 {
// 只由当前 epoll 线程访问。单槽已被占时，其他连接继续走 V6。
struct state {
    char mode = 0;
    unsigned wait_us = 12, every = 32;
    std::string dir;
    void *watched = NULL;
    void (*drive) (void *) = NULL;
    unsigned long long armed = 0, hits = 0, empty = 0, polls = 0, turns = 0;

    void init () {
        const char *role = getenv ("QZ_ROLE"), *path = getenv ("QP_DIR");
        if (!role || strcmp (role, "pub") || !path || !*path) return;
        const char *value = getenv ("QP_V7");
        if (value && strlen (value) == 1 && strchr ("BCD", *value))
            mode = *value;
        if (getenv ("QP_WAIT_US")) wait_us = atoi (getenv ("QP_WAIT_US"));
        if (getenv ("QP_EVERY")) every = atoi (getenv ("QP_EVERY"));
        if (!wait_us || wait_us > 1000 || !every || every > 4096) {
            mode = 0;
            return;
        }
        dir = path;
    }

    ~state () {
        if (dir.empty ()) return;
        FILE *file = fopen ((dir + "/v7.csv").c_str (), "wx");
        if (!file) return;
        fprintf (file, "mode,wait_us,every,armed,hits,empty,polls,turns\n"
                 "%s,%u,%u,%llu,%llu,%llu,%llu,%llu\n",
                 mode ? std::string (1, mode).c_str () : "off", wait_us, every,
                 armed, hits, empty, polls, turns);
        fclose (file);
    }
};
inline state &local () {
    static thread_local state t;
    return t;
}
}
"""

READY = """    // 比较发布游标，不将空队列设为休眠。真正消费仍由原 read 完成。
    bool qp_ready () {
        T *front = &_queue.front ();
        return (_r && _r != front) || _c.qrx_load () != front;
    }
"""

PIPE = """    bool qp_ready ();
    bool qp_confirm () {
        // 同线程未返回事件循环，active 状态未变。发布与此 CAS 竞争时，
        // 要么读到新数据，要么对端按原流程发送 activate_read。
        if (_in_pipe->check_read ()) return true;
        _in_active = false;
        return false;
    }
"""

PEEK = """bool zmq::pipe_t::qp_ready ()
{
    // pipepair 与 hiccup 仅对非 conflate 使用这一种 ypipe 类型。
    if (!qt_data_active ()) return true;
    return static_cast<ypipe_t<msg_t, message_pipe_granularity> *> (_in_pipe)
      ->qp_ready ();
}

"""

PREPARE = """    qp7::state &p7 = qp7::local ();
    if (p7.watched == this) p7.watched = NULL;
    unsigned continuations = 0;
qp_next:
    bool pending_empty = false;
"""

ATTEMPT = """            // 先发已编码数据。保留批满、控制帧及未确认接管时的原路径。
            if (normal && deferred && frames && p7.mode && !p7.watched
                && continuations < 8 && !_session->qp_ready ()) {
                pending_empty = true;
                break;
            }
"""

AFTER = """    // 未完全写入时继续使用 V6 的 EPOLLOUT 补登记。
    if (pending_empty && !_outsize) {
        ++_qt_tx.candidates;
        ++_qt_tx.skipped;
        ++p7.armed;
        _output_stopped = true;
        if (p7.mode == 'D') {
            // 只在持续非阻塞 epoll 的 XPUB I/O 线程上使用。unplug 撤销槽位。
            p7.watched = this;
            p7.drive = [] (void *arg) {
                stream_engine_base_t *engine = static_cast<stream_engine_base_t *> (arg);
                qp7::state &s = qp7::local ();
                ++s.turns;
                if (engine->_io_error || !engine->_plugged || !engine->_session) {
                    s.watched = NULL;
                    return;
                }
                for (unsigned i = 0; i < s.every; ++i) {
                    ++s.polls;
                    if (engine->_session->qp_ready ()) {
                        if (engine->_session->qt_data_active ()) ++s.hits;
                        s.watched = NULL;
                        engine->restart_output ();
                        return;
                    }
                    __builtin_ia32_pause ();
                }
                ++s.empty;
            };
            return;
        }
        if (p7.mode == 'C') {
            const auto until = qtx::now () + 1000ULL * p7.wait_us;
            do {
                ++p7.polls;
                if (_session->qp_ready ()) break;
                __builtin_ia32_pause ();
            } while (qtx::now () < until);
        }
        if (!_session->qp_confirm ()) {
            ++p7.empty;
            return;
        }
        ++p7.hits;
        ++continuations;
        _output_stopped = false;
        _qt_tx.starting = true;
        if (_qt_tx.trace) _qt_tx.start_ns = qtx::now ();
        goto qp_next; // 最多连续接管 8 批，随后必须走原事件循环。
    }
"""


def patch(src: Path):
    """依次应用 zmq_variants、mechanism_rx 和 mechanism_tx 之后调用。"""
    src = Path(src).resolve(strict=True)
    if src.is_relative_to(ROOT) or src.name != "src":
        raise ValueError("仅允许修改仓库外临时 libzmq/src")
    edits = {
        "ypipe.hpp": [("    bool check_read ()", READY)],
        "pipe.hpp": [("    bool qt_data_active () const", PIPE)],
        "pipe.cpp": [("bool zmq::pipe_t::check_read ()", PEEK)],
        "session_base.hpp": [
            (
                "    bool qt_data_active () const",
                "    bool qp_ready () { return !_pipe || _pipe->qp_ready (); }\n"
                "    bool qp_confirm () { return _pipe->qp_confirm (); }\n",
            )
        ],
        "epoll.cpp": [
            ('#include "qz_policy.hpp"', '#include "qp7.hpp"\n'),
            (
                "    epoll_event ev_buf[max_io_events];",
                "    qp7::state &p7 = qp7::local ();\n"
                "    if (policy.tid && policy.spinning && !policy.budget_ns) p7.init ();\n",
            ),
            (
                "        policy.zero += qz_spin;",
                "        if (p7.watched) p7.drive (p7.watched);\n",
            ),
        ],
        "stream_engine_base.cpp": [
            ('#include "qz_delivery.hpp"', '#include "qp7.hpp"\n'),
            (
                "    _plugged = false;",
                "    if (qp7::local ().watched == this) qp7::local ().watched = NULL;\n",
            ),
            ("    const bool trying = _qt_tx.starting;", PREPARE),
            ("            if ((this->*_next_msg) (&_tx_msg) == -1)", ATTEMPT),
            ("    if (drained && !_outsize) {", AFTER),
        ],
    }
    changed = {}
    for name, anchors in edits.items():
        file = src / name
        if file.is_symlink() or file.stat().st_nlink != 1:
            raise ValueError("禁止修改链接文件")
        text = file.read_text()
        for marker, prefix in anchors:
            if text.count(marker) != 1:
                raise ValueError(f"V7 锚点不唯一 {marker!r}")
            text = text.replace(marker, prefix + marker)
        if name == "stream_engine_base.cpp":
            marker = "if (drained && !_qt_tx.injection.empty ()"
            if text.count(marker) != 1:
                raise ValueError("未找到 V6 故障注入点")
            text = text.replace(marker, marker.replace("drained", "(drained || pending_empty)"))
        changed[file] = text
    with (src / "qp7.hpp").open("x") as out:
        out.write(HEADER)
    for file, text in changed.items():
        file.write_text(text)
