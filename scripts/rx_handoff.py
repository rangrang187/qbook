"""仅在临时 V7D libzmq 副本里试验 SUB 读空后继续观察发布游标。

QR_EVERY=1 保留每次读空后的信箱检查；8/32/128 只在空转达到预算时检查。
QR_LOG 是接收进程的 JSON 输出文件。所有计数覆盖 SUB 的完整生命周期，
activate 统计处理过的 activate_read 命令，不代表线程实际唤醒次数。
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

HEADER = r"""#pragma once
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

namespace qr11 {
typedef unsigned long long count_t;

// 热路径的计数器由一个 socket 的当前所有者独占。仅在销毁时原子汇总。
struct state {
    count_t calls = 0, empty = 0, hits = 0, skipped = 0, checks = 0,
            commands = 0, activate = 0, fd = 0, max_skipped = 0;
    unsigned gap = 0, every = 0;
    bool probe = false, saw_empty = false;
};

struct report {
    std::string path;
    unsigned every = 0;
    std::atomic<count_t> calls{0}, empty{0}, hits{0}, skipped{0}, checks{0},
                         commands{0}, activate{0}, fd{0}, max_skipped{0};

    report () {
        const char *role = std::getenv ("QZ_ROLE");
        if (!role || (std::strcmp (role, "iso") && std::strcmp (role, "full")))
            return;
        const char *log = std::getenv ("QR_LOG");
        if (log && *log) path = log;
        const char *v = std::getenv ("QR_EVERY");
        if (!v) return;
        if (!std::strcmp (v, "1")) every = 1;
        else if (!std::strcmp (v, "8")) every = 8;
        else if (!std::strcmp (v, "32")) every = 32;
        else if (!std::strcmp (v, "128")) every = 128;
    }

    void merge (const state &s) {
        calls += s.calls;
        empty += s.empty;
        hits += s.hits;
        skipped += s.skipped;
        checks += s.checks;
        commands += s.commands;
        activate += s.activate;
        fd += s.fd;
        count_t peak = max_skipped.load ();
        while (peak < s.max_skipped
               && !max_skipped.compare_exchange_weak (peak, s.max_skipped)) {}
    }

    ~report () {
        if (path.empty ()) return;
        FILE *f = std::fopen (path.c_str (), "wx");
        if (!f) return;
        std::fprintf (f, "{\"every\":%u,\"calls\":%llu,\"empty\":%llu,\"hits\":%llu,"
                      "\"skipped\":%llu,\"checks\":%llu,\"commands\":%llu,"
                      "\"activate\":%llu,\"fd\":%llu,\"max_skipped\":%llu}\n",
                      every, calls.load (), empty.load (), hits.load (), skipped.load (),
                      checks.load (), commands.load (), activate.load (), fd.load (),
                      max_skipped.load ());
        std::fclose (f);
    }
};
inline report &totals () {
    static report s;
    return s;
}
}
"""


def edits():
    return {
        "socket_base.hpp": [
            ('#include "endpoint.hpp"', '#include "endpoint.hpp"\n#include "qr11.hpp"'),
            ("    mutex_t _sync;", "    mutex_t _sync;\n    qr11::state _qr;"),
        ],
        "socket_base.cpp": [
            (
                "    options.socket_id = sid_;",
                "    _qr.every = qr11::totals ().every;\n    options.socket_id = sid_;",
            ),
            (
                "zmq::socket_base_t::~socket_base_t ()\n{",
                """zmq::socket_base_t::~socket_base_t ()
{
    if (options.type == ZMQ_SUB) qr11::totals ().merge (_qr);""",
            ),
            (
                "    if (option_ == ZMQ_FD) {",
                """    if (option_ == ZMQ_FD) {
        // 首次暴露 fd 前用原 has_in：有数据时预取，空时恢复发布通知。
        // 后续所有 recv 退回原路径，防止 poll 等不到下一条独立消息。
        if (options.type == ZMQ_SUB && !(_qr.fd++) && _qr.every && _qr.empty)
            has_in ();""",
            ),
            (
                "    if (rx_watch) qrx::current () = &rx_ticket;\n    int rc = xrecv (msg_);",
                """    if (options.type == ZMQ_SUB) ++_qr.calls;
    const bool qr_allowed = _qr.every && rx_sub && !_rcvmore && !_qr.fd
                            && !rx_watch && (flags_ & ZMQ_DONTWAIT);
    // 不保留任何 pipe 指针。两次 xrecv 之间可能收到管道变更命令。
    const auto qr_fetch = [&] () {
        _qr.probe = qr_allowed;
        _qr.saw_empty = false;
        const int result = xrecv (msg_);
        _qr.probe = false;
        return result;
    };
    if (rx_watch) qrx::current () = &rx_ticket;
    int rc = qr_fetch ();""",
            ),
            (
                """    if ((flags_ & ZMQ_DONTWAIT) || options.rcvtimeo == 0) {
        if (unlikely (process_commands (0, false) != 0)) {
            return -1;
        }
        _ticks = 0;

        rc = xrecv (msg_);""",
                """    if ((flags_ & ZMQ_DONTWAIT) || options.rcvtimeo == 0) {
        // 只有单活动管道确认空，才允许跳过本次信箱检查。即便期间收到了
        // 消息，也仅在检查信箱后重置空转计数。命令不会被间歇到包饿死。
        if (_qr.saw_empty && _qr.gap + 1 < _qr.every) {
            ++_qr.skipped;
            ++_qr.gap;
            if (_qr.gap > _qr.max_skipped) _qr.max_skipped = _qr.gap;
            // 原有每 100 次检查仍覆盖连续收帧。刚在入口检查过时 _ticks 为 0。
            if (_ticks > 0) --_ticks;
            errno = EAGAIN;
            return -1;
        }
        if (unlikely (process_commands (0, false) != 0)) {
            return -1;
        }
        _ticks = 0;

        rc = qr_fetch ();""",
            ),
            (
                "    int rc = _mailbox->recv (&cmd, timeout_);",
                """    if (options.type == ZMQ_SUB) {
        ++_qr.checks;
        _qr.gap = 0;
    }
    int rc = _mailbox->recv (&cmd, timeout_);""",
            ),
            (
                "            cmd.destination->process_command (cmd);",
                """            if (options.type == ZMQ_SUB) {
                ++_qr.commands;
                if (cmd.type == command_t::activate_read) ++_qr.activate;
            }
            cmd.destination->process_command (cmd);""",
            ),
        ],
        "xsub.cpp": [
            (
                "        int rc = _fq.recv (msg_);",
                "        int rc = _fq.recvpipe (msg_, NULL, _qr.probe ? &_qr : NULL);",
            ),
        ],
        "fq.hpp": [
            ('#include "blob.hpp"', '#include "blob.hpp"\n#include "qr11.hpp"'),
            (
                "    int recvpipe (msg_t *msg_, pipe_t **pipe_);",
                "    int recvpipe (msg_t *msg_, pipe_t **pipe_, qr11::state *qr = NULL);",
            ),
        ],
        "fq.cpp": [
            (
                "int zmq::fq_t::recvpipe (msg_t *msg_, pipe_t **pipe_)",
                "int zmq::fq_t::recvpipe (msg_t *msg_, pipe_t **pipe_, qr11::state *qr)",
            ),
            (
                "        qrx::ticket *rx = qrx::current ();",
                """        const bool qr_single = qr && _pipes.size () == 1 && !_more
                               && _pipes[_current]->qt_data_active ();
        if (qr_single && !_pipes[_current]->qp_ready ()) {
            // 空时直接落到原有的空消息初始化和 EAGAIN。保留 _active，
            // 也不触发 ypipe 的读空 CAS。命中时仍然走原 pipe_t::read。
            qr->saw_empty = true;
            ++qr->empty;
            break;
        }
        qrx::ticket *rx = qrx::current ();""",
            ),
            (
                "        if (fetched) {",
                "        if (fetched) {\n            if (qr_single) ++qr->hits;",
            ),
        ],
    }


def apply(src: Path):
    """修改仓库外已启用 V7 的临时副本。所有锚点通过后才写入。"""
    src = Path(src).resolve(strict=True)
    if src.is_relative_to(ROOT) or src.name != "src" or not (src / "qp7.hpp").is_file():
        raise ValueError("V11 要求仓库外的 V7 临时 libzmq/src")
    if (src / "qr11.hpp").exists() or (src / "qr11.hpp").is_symlink():
        raise ValueError("V11 已生成或目标是链接")
    updates = {}
    for name, changes in edits().items():
        p = src / name
        if p.is_symlink() or not p.is_file() or p.stat().st_nlink != 1:
            raise ValueError(f"禁止修改链接或特殊文件 {p}")
        body = p.read_text()
        for before, after in changes:
            if body.count(before) != 1:
                raise ValueError(f"V11 锚点失配 {name} {before!r}")
            body = body.replace(before, after)
        updates[p] = body
    with (src / "qr11.hpp").open("x") as stream:
        stream.write(HEADER)
    for p, body in updates.items():
        p.write_text(body)
