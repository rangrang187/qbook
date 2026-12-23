"""V12D 独立诊断。只改变稳定 SUB 连接提交给 epoll 的可读关注位。

在 rx_tcp.apply 和可选的 rx_probe.apply 后调用。两组均设置 QT_TRY=4，
每轮先处理控制、错误和其他连接事件，随后直接试读被观察的连接。
QT_INTEREST=on/off 分别保留/移除该连接的内核 EPOLLIN 关注。用户态
pe->ev 保留完整意图，背压暂停和恢复仍走原逻辑。此诊断不参加 V12B/C 排名。
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 所有 MOD 都经过这里，包括重启 POLLOUT 时的修改。只屏蔽副本，
# 不能把关闭内核关注误当成已暂停解码，也不能误改其他 fd 的关注。
MODIFY = """static int q12_modify (int pollfd_, void *handle_, int fd_, const epoll_event &wanted_)
{
    q12::state &rx12 = q12::local ();
    const bool target = rx12.interest >= 0 && rx12.watched == handle_;
    epoll_event actual = wanted_;
    const bool mask = target && !rx12.interest && (actual.events & EPOLLIN);
    if (mask)
        actual.events &= ~static_cast<uint32_t> (EPOLLIN);
    const int rc = epoll_ctl (pollfd_, EPOLL_CTL_MOD, fd_, &actual);
    if (target && rc == 0) {
        ++rx12.interest_updates;
        rx12.interest_masked += mask;
        rx12.interest_pending = false;
    }
    return rc;
}

"""

POLL = """        // 激活后若还没有发生 MOD，两组都先提交一次初始关注。
        // 每轮至多四次读，命中即停。回调可能销毁连接，不再访问 pe。
        if (rx12.interest >= 0 && rx12.watched) {
            poll_entry_t *pe = static_cast<poll_entry_t *> (rx12.watched);
            if (rx12.interest_pending) {
                const int rc = q12_modify (_epoll_fd, pe, pe->fd, pe->ev);
                errno_assert (rc != -1);
            }
            if (pe->fd != retired_fd && (pe->ev.events & EPOLLIN)) {
                ++rx12.interest_polls;
                rx12.current = pe;
                rx12.source = 2;
                __builtin_ia32_pause ();
                pe->events->in_event ();
                rx12.current = NULL;
            } else
                ++rx12.interest_paused;
        }

"""


def apply(src: Path):
    """只接受仓库外已安装接收试读的临时副本，先检查全部锚点。"""
    src = Path(src).resolve(strict=True)
    if src.is_relative_to(ROOT) or src.name != "src" or not (src / "qp7.hpp").is_file():
        raise ValueError("需要仓库外临时 V12 副本")
    files = {}
    for name in ("q12.hpp", "epoll.cpp"):
        path = src / name
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError(f"禁止修改链接或特殊文件 {path}")
        files[name] = path.read_text()

    def change(name, before, after, count=1):
        if files[name].count(before) != count:
            raise ValueError(f"V12D 锚点失配 {name} {before!r}")
        files[name] = files[name].replace(before, after)

    h, c = "q12.hpp", "epoll.cpp"
    k = "    bool active = false, received = false;"
    change(
        h,
        k,
        k + """
    int interest = -1;
    bool interest_pending = false;
    count interest_updates = 0, interest_masked = 0, interest_ready = 0;
    count interest_polls = 0, interest_paused = 0;""",
    )
    k = "        drain_budget = d;"
    change(
        h,
        k,
        k + """
        const char *mode = std::getenv ("QT_INTEREST");
        if (mode && t == 4 && !d) {
            if (!std::strcmp (mode, "on")) interest = 1;
            if (!std::strcmp (mode, "off")) interest = 0;
        }""",
    )
    k = "        watched = handle;"
    change(h, k, k + "\n        interest_pending = interest >= 0;")
    k = "            watched = NULL;"
    change(h, k, k + "\n            interest_pending = false;")
    k = r'            "\"bytes\":%llu,\"buffers\":%llu,\"reused\":%llu}\n",'
    change(
        h,
        k,
        r"""            "\"bytes\":%llu,\"buffers\":%llu,\"reused\":%llu,"
            "\"interest\":%d,\"interest_updates\":%llu,\"interest_masked\":%llu,"
            "\"interest_ready\":%llu,\"interest_polls\":%llu,\"interest_paused\":%llu}\n",""",
    )
    k = "hit_bytes, reads, read_calls, bytes, buffers, reused);"
    change(
        h,
        k,
        """hit_bytes, reads, read_calls, bytes, buffers, reused,
            interest, interest_updates, interest_masked, interest_ready,
            interest_polls, interest_paused);""",
    )

    k = "void zmq::epoll_t::set_pollin (handle_t handle_)"
    change(c, k, MODIFY + k)
    k = "epoll_ctl (_epoll_fd, EPOLL_CTL_MOD, pe->fd, &pe->ev)"
    change(c, k, "q12_modify (_epoll_fd, pe, pe->fd, pe->ev)", count=4)
    k = "            if (rx12.try_budget && rx12.watched) {"
    change(c, k, "            if (rx12.interest < 0 && rx12.try_budget && rx12.watched) {")
    k = "            ++policy.empty;\n            __builtin_ia32_pause ();"
    change(
        c,
        k,
        """            ++policy.empty;
            if (rx12.interest < 0 || !rx12.watched) __builtin_ia32_pause ();""",
    )
    k = "            if (ev_buf[i].events & EPOLLIN) {"
    change(
        c,
        k,
        k + """
                if (rx12.interest >= 0 && rx12.watched == pe) {
                    ++rx12.interest_ready;
                    continue;
                }""",
    )
    k = "        //  Destroy retired event sources."
    change(c, k, POLL + k)
    # 源自主动读取的帧不使用 epoll 时间戳。避免 on 组独有的计时调用。
    if '#include "PathTrace.h"' in files[c]:
        k = "if (n>0 && rx12.active) qp_trace::T().ready"
        change(c, k, "if (n>0 && rx12.active && rx12.interest<0) qp_trace::T().ready")
    for name, contents in files.items():
        (src / name).write_text(contents)
