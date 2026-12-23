"""仅在 Linux 临时 libzmq 4.3.5 副本中试验延后登记 EPOLLOUT。

QT_TX=shadow 观察原流程；diag 启用并计时；on 启用但不读时钟。
tx.csv 每行对应一条 XPUB TCP 连接，含初始化、预热和保护窗。
QT_INJECT 只用于末帧正确性测试，不能用于性能比较。
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HEADER = r"""#pragma once
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <mutex>
#include <string>
#include <time.h>
#include <unistd.h>

// 计数由该连接的 I/O 线程独占。只在连接析构时写出。
namespace qtx {
typedef unsigned long long ns_t;

inline ns_t now () {
    timespec ts;
    clock_gettime (CLOCK_MONOTONIC, &ts);
    return ts.tv_sec * 1000000000ULL + ts.tv_nsec;
}

struct tx_t {
    std::string dir, mode, injection;
    bool enabled = false, active = false, trace = false;
    bool starting = false, expected_empty = false;
    ns_t idle = 0, candidates = 0, skipped = 0, refills = 0, unsafe = 0;
    ns_t empty_after = 0, ctl_add = 0, ctl_del = 0, writes = 0;
    ns_t short_writes = 0, zero_writes = 0, injected = 0, inject_timeout = 0;
    ns_t delay_ns = 0, delay_n = 0, ctl_ns = 0, start_ns = 0;

    void init () {
        const char *role = getenv ("QZ_ROLE");
        const char *path = getenv ("QZ_DIR");
        const char *tx = getenv ("QT_TX");
        if (!role || strcmp (role, "pub") || !path || !*path || !tx)
            return;
        mode = tx;
        dir = path;
        enabled = mode == "diag" || mode == "on";
        trace = mode == "diag" || mode == "shadow";
        active = enabled || trace;
        if (enabled && getenv ("QT_INJECT"))
            injection = getenv ("QT_INJECT");
    }

    // 仅对第一条单独、可延迟登记的 81 字节数据帧做一次故障注入。
    void hold () {
        std::ofstream (dir + "/tx-ready") << "ready\n";
        const ns_t until = now () + 5000000000ULL;
        const std::string go = dir + "/tx-go";
        while (access (go.c_str (), F_OK) != 0) {
            if (now () >= until) {
                ++inject_timeout;
                break;
            }
            usleep (100);
        }
    }

    ~tx_t () {
        if (!active)
            return;
        static std::mutex lock;
        std::lock_guard<std::mutex> guard (lock);
        std::ofstream f (dir + "/tx.csv", std::ios_base::app);
        if (f.tellp () == 0)
            f << "mode,idle,candidates,skipped,refills,unsafe,empty_after,ctl_add,ctl_del,writes,"
                 "short_writes,zero_writes,injected,inject_timeout,delay_ns,delay_n,ctl_ns\n";
        f << mode << ',' << idle << ',' << candidates << ',' << skipped << ','
          << refills << ',' << unsafe << ',' << empty_after << ',' << ctl_add << ','
          << ctl_del << ',' << writes << ',' << short_writes << ',' << zero_writes << ','
          << injected << ',' << inject_timeout << ',' << delay_ns << ',' << delay_n
          << ',' << ctl_ns << '\n';
    }
};
}
"""

# 区分确实读空（active -> inactive）和因断连、分隔符、控制路径而读不到。
PIPE = r"""
    bool qt_data_active () const {
        return _state == active && !_conflate && _in_active;
    }
    bool qt_data_empty () const {
        return _state == active && !_conflate && !_in_active;
    }
"""

SESSION = r"""
    bool qt_data_active () const { return _pipe && _pipe->qt_data_active (); }
    bool qt_data_empty () const { return _pipe && _pipe->qt_data_empty (); }
"""


def _poll(verb, counter):
    return f"""    void {verb}_pollout () {{
        const qtx::ns_t start = _qt_tx.trace ? qtx::now () : 0;
        io_object_t::{verb}_pollout (_handle);
        if (_qt_tx.active) ++_qt_tx.{counter};
        if (_qt_tx.trace) _qt_tx.ctl_ns += qtx::now () - start;
    }}"""


START = r"""    // 不改变握手、心跳、控制消息以及已有待发数据的处理。
    if (_qt_tx.expected_empty) {
        ++_qt_tx.refills;
        _qt_tx.expected_empty = false;
    }
    if (likely (_output_stopped)) {
        _qt_tx.starting = _qt_tx.active && !_handshaking && !_outsize
          && _encoder && _next_msg == &stream_engine_base_t::pull_and_encode
          && _session && _session->qt_data_active ();
        if (_qt_tx.starting) {
            ++_qt_tx.idle;
            if (_qt_tx.trace) _qt_tx.start_ns = qtx::now ();
        }
        if (!(_qt_tx.starting && _qt_tx.enabled))
            set_pollout ();
        _output_stopped = false;
    }"""

OUT = r"""    const bool trying = _qt_tx.starting;
    _qt_tx.starting = false;
    const bool deferred = trying && _qt_tx.enabled;
    const bool check_empty = _qt_tx.expected_empty;
    _qt_tx.expected_empty = false;
    bool saw_empty = false, normal = trying;
    size_t frames = 0, frame_size = 0;
"""

WRITE = r"""    // shadow: 下一次没有新激活的 POLLOUT 必须是空回调，否则拒绝优化。
    if (check_empty) ++_qt_tx.unsafe;
    const bool drained = normal && saw_empty && frames
      && _outsize < static_cast<size_t> (_options.out_batch_size);
    size_t requested = _outsize;
    if (drained && !_qt_tx.injection.empty () && !_qt_tx.injected
        && frames == 1 && frame_size == 81) {
        ++_qt_tx.injected;
        if (_qt_tx.injection == "zero") requested = 0;
        if (_qt_tx.injection == "partial") requested /= 2;
        if (_qt_tx.injection == "pause") _qt_tx.hold ();
    }
    if (trying && _qt_tx.trace) {
        _qt_tx.delay_ns += qtx::now () - _qt_tx.start_ns;
        ++_qt_tx.delay_n;
    }
    const int nbytes = requested ? write (_outpos, requested) : 0;
    if (_qt_tx.active) {
        ++_qt_tx.writes;
        if (nbytes == 0) ++_qt_tx.zero_writes;
        if (nbytes > 0 && static_cast<size_t> (nbytes) < _outsize)
            ++_qt_tx.short_writes;
    }"""

AFTER = r"""
    // 不能只检查 write 成功。只有已确认下一帧需要重新激活、
    // 编码批未满且无残余时才允许取消本次登记。
    if (drained && !_outsize) {
        ++_qt_tx.candidates;
        if (deferred) {
            ++_qt_tx.skipped;
            _output_stopped = true;
        } else {
            _qt_tx.expected_empty = true;
        }
    } else if (deferred) {
        // 批满、未明确读空、部分写和 0 字节写均保留可写回调。
        set_pollout ();
    }"""


def _stream(text):
    changes = [
        (
            "    //  Put the socket into non-blocking mode.",
            """    if (_options.type == ZMQ_XPUB && _options.mechanism == ZMQ_NULL
        && _options.heartbeat_interval == 0
        && _endpoint_uri_pair.local.compare (0, 6, "tcp://") == 0)
        _qt_tx.init ();

    //  Put the socket into non-blocking mode.""",
        ),
        (
            """    if (likely (_output_stopped)) {
        set_pollout ();
        _output_stopped = false;
    }""",
            START,
        ),
        (
            "    //  If write buffer is empty, try to read new data from the encoder.",
            OUT
            + "    //  If write buffer is empty, try to read new data from the encoder.",
        ),
        (
            "_outsize = _encoder->encode (&_outpos, 0);",
            """_outsize = _encoder->encode (&_outpos, 0);
        if (_outsize) normal = false;""",
        ),
        (
            """                else
                    break;
            }
            _encoder->load_msg (&_tx_msg);""",
            """                if (normal && errno == EAGAIN)
                    saw_empty = _session->qt_data_empty ();
                break;
            }
            if (trying) {
                ++frames;
                frame_size = _tx_msg.size ();
                if (_tx_msg.flags () & (msg_t::more | msg_t::command
                                         | msg_t::credential | msg_t::routing_id))
                    normal = false;
            }
            _encoder->load_msg (&_tx_msg);""",
        ),
        (
            """            _output_stopped = true;
            reset_pollout ();""",
            """            _output_stopped = true;
            if (check_empty) ++_qt_tx.empty_after;
            if (!deferred) reset_pollout ();""",
        ),
        ("    const int nbytes = write (_outpos, _outsize);", WRITE),
        ("    _outsize -= nbytes;", "    _outsize -= nbytes;\n" + AFTER),
    ]
    return _patch(text, changes)


def _patch(text, changes):
    for old, new in changes:
        if text.count(old) != 1:
            raise ValueError(f"libzmq V6 锚点不唯一 {old!r}")
        text = text.replace(old, new)
    return text


def apply(src: Path):
    """仅接受仓库外临时 src 目录，预检全部锚点后再写入。"""
    src = Path(src).resolve(strict=True)
    if ROOT in src.parents or src == ROOT or src.name != "src":
        raise ValueError("仅允许修改仓库外临时 libzmq/src")
    files = {}
    for name in (
        "pipe.hpp",
        "session_base.hpp",
        "stream_engine_base.hpp",
        "stream_engine_base.cpp",
    ):
        path = src / name
        if path.is_symlink() or path.stat().st_nlink != 1:
            raise ValueError("禁止修改链接文件")
        files[name] = path.read_text()
    for name, body in (("pipe.hpp", PIPE), ("session_base.hpp", SESSION)):
        anchor = (
            "    void set_event_sink ("
            if name == "pipe.hpp"
            else "    void attach_pipe ("
        )
        files[name] = _patch(files[name], [(anchor, body + "\n" + anchor)])
    headers = [
        ('#include "tcp.hpp"', '#include "tcp.hpp"\n#include "qtx.hpp"'),
        ("    bool _io_error;", "    bool _io_error;\n    qtx::tx_t _qt_tx;"),
    ]
    for verb, counter in (("set", "ctl_add"), ("reset", "ctl_del")):
        headers.append(
            (
                f"    void {verb}_pollout () {{ io_object_t::{verb}_pollout (_handle); }}",
                _poll(verb, counter),
            )
        )
    files["stream_engine_base.hpp"] = _patch(files["stream_engine_base.hpp"], headers)
    files["stream_engine_base.cpp"] = _stream(files["stream_engine_base.cpp"])
    with (src / "qtx.hpp").open("x") as out:
        out.write(HEADER)
    for name, text in files.items():
        (src / name).write_text(text)
