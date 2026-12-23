"""在仓库以外的临时 libzmq 4.3.5 副本生成 I/O 等待、分批发布对照。

只支持 qbook 的 Linux/x86-64 单行情流实验。先运行本脚本，再选择是否添加诊断探针。
"""

import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = ROOT / "third_party" / "libzmq" / "src"

DELIVERY = r"""#pragma once
#include "session_base.hpp"

namespace qz {
// 本实验每个行情 I/O 线程只有一条 TCP 连接。计数按成功读取的数据块重置，
// 重试同一块中的被拒帧时保留位置，绝不重新解码或发布未完成的消息。
struct state_t {
    int delivery;  // 0 原版，1 首条，8 每八条
    unsigned complete;
    unsigned long long early;
};
inline state_t &local () {
    static thread_local state_t state = {};
    return state;
}
inline void restart () {
    local ().complete = 0;
}
inline bool eligible (zmq::msg_t *msg) {
    return local ().delivery
      && !(msg->flags () & (zmq::msg_t::more | zmq::msg_t::command
                            | zmq::msg_t::routing_id | zmq::msg_t::credential));
}
inline void deliver (zmq::session_base_t *session, size_t bytes_left) {
    state_t &s = local ();
    ++s.complete;
    // 当前块已处理完时由原有末尾 flush 交付。若只剩半帧，末尾空发布也无害。
    if (bytes_left && ((s.delivery == 1 && s.complete == 1)
                       || (s.delivery == 8 && s.complete % 8 == 0))) {
        ++s.early;
        session->flush ();
    }
}
}
"""

POLICY = r"""#pragma once
#include "qz_delivery.hpp"
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <time.h>
#include <stdio.h>
#include <string>
namespace qz {
inline const char *env (const char *key, const char *fallback) {
    const char *value = getenv (key);
    return value ? value : fallback;
}
inline unsigned long long now_ns () {
    timespec ts;
    clock_gettime (CLOCK_MONOTONIC, &ts);
    return ts.tv_sec * 1000000000ULL + ts.tv_nsec;
}
struct policy_t {
    long tid = 0;
    bool spinning = false;
    unsigned long long budget_ns = 0, until = 0;
    unsigned long long zero = 0, empty = 0, events = 0;
    std::string prefix;

    policy_t () {
        const std::string role = env ("QZ_ROLE", "");
        const std::string dir = env ("QZ_DIR", "");
        const bool pub = role == "pub";
        if ((!pub && role != "full" && role != "iso") || dir.empty ())
            return;
        char name[16] = {};
        // Metrics 的 IO/0 无 7/ 前缀，Reaper 也使用 epoll，均不能误改。
        const char *wanted = role == "full" ? "7/ZMQbg/IO/0" : "ZMQbg/IO/0";
        if (prctl (PR_GET_NAME, name) || strcmp (name, wanted))
            return;
        const std::string wait = env ("QZ_WAIT", "base");
        const std::string delivery = env ("QZ_DELIVERY", "base");
        const char *duration = env ("QZ_SPIN_US", "0");
        char *end = NULL;
        const long us = strtol (duration, &end, 10);
        if (duration == end || *end || us < 0 || us > 1000000
            || (wait != "base" && wait != "pub" && wait != "sub" && wait != "both")
            || (delivery != "base" && delivery != "first" && delivery != "eight"))
            return;  // 无激活凭证的轮次必须由编排脚本拒绝。
        prefix = dir + "/" + role;
        tid = syscall (SYS_gettid);
        spinning = wait == "both" || wait == (pub ? "pub" : "sub");
        budget_ns = us * 1000ULL;
        if (!pub)
            local ().delivery = delivery == "first" ? 1 : (delivery == "eight" ? 8 : 0);
        FILE *f = fopen ((prefix + "-active.csv").c_str (), "wx");
        if (f) {
            fprintf (f, "role,tid,name,wait,delivery,spin_us,poll,early\n"
                     "%s,%ld,%s,%s,%s,%ld,%d,%d\n", role.c_str (), tid, name,
                     wait.c_str (), delivery.c_str (), us, spinning, local ().delivery != 0);
            fclose (f);
        }
    }

    // 只在刚处理完有效事件后开启有限轮询。阻塞超时、空轮询都不续期。
    bool poll () const {
        return spinning && (!budget_ns || (until && now_ns () < until));
    }
    void after (int n) {
        if (n > 0 && spinning && budget_ns)
            until = now_ns () + budget_ns;
    }

    ~policy_t () {
        if (!tid)
            return;
        FILE *f = fopen ((prefix + "-counts.csv").c_str (), "wx");
        if (f) {
            fprintf (f, "tid,zero_polls,empty_polls,events,early_flush\n"
                     "%ld,%llu,%llu,%llu,%llu\n", tid, zero, empty, events, local ().early);
            fclose (f);
        }
    }
};
}
"""


def replace(src, before, after):
    if src.count(before) != 1:
        raise ValueError(f"libzmq 锚点不唯一 {before!r}")
    return src.replace(before, after)


def epoll(src):
    src = replace(
        src, '#include "epoll.hpp"', '#include "epoll.hpp"\n#include "qz_policy.hpp"'
    )
    src = replace(
        src,
        "    epoll_event ev_buf[max_io_events];",
        "    qz::policy_t policy;\n    epoll_event ev_buf[max_io_events];",
    )
    src = replace(
        src,
        "        //  Wait for events.",
        """        // 保留定时器、EINTR、关闭与事件处理，空轮询仍然调用 epoll_wait。
        const bool qz_spin = policy.poll ();
        policy.zero += qz_spin;""",
    )
    src = replace(
        src,
        "                                  timeout ? timeout : -1);",
        "                                  qz_spin ? 0 : (timeout ? timeout : -1));",
    )
    src = replace(
        src,
        "        for (int i = 0; i < n; i++) {",
        """        if (qz_spin && n == 0) {
            ++policy.empty;
            __builtin_ia32_pause ();
        }
        policy.events += n;
        for (int i = 0; i < n; i++) {""",
    )
    return replace(
        src,
        "        _retired.clear ();",
        "        _retired.clear ();\n        policy.after (n);",
    )


def stream(src):
    src = replace(
        src,
        '#include "session_base.hpp"',
        '#include "session_base.hpp"\n#include "qz_delivery.hpp"',
    )
    src = replace(
        src,
        "_insize = static_cast<size_t> (rc);",
        "_insize = static_cast<size_t> (rc);\n        qz::restart ();",
    )
    # push_msg 成功后消息内容已重置，提前读取 flags，失败时不计数。
    src = replace(
        src,
        "    if (_session->push_msg (msg_) == -1) {",
        """    const bool qz_data = qz::eligible (msg_);
    if (_session->push_msg (msg_) == -1) {""",
    )
    src = replace(
        src,
        """    return 0;
}

int zmq::stream_engine_base_t::push_one_then_decode_and_push""",
        """    if (qz_data)
        qz::deliver (_session, _insize);
    return 0;
}

int zmq::stream_engine_base_t::push_one_then_decode_and_push""",
    )
    return replace(
        src,
        """    const int rc = _session->push_msg (msg_);
    if (rc == 0)
        _process_msg = &stream_engine_base_t::decode_and_push;""",
        """    const bool qz_data = qz::eligible (msg_);
    const int rc = _session->push_msg (msg_);
    if (rc == 0 && qz_data)
        qz::deliver (_session, _insize);
    if (rc == 0)
        _process_msg = &stream_engine_base_t::decode_and_push;""",
    )


def generate(dest):
    dest = Path(dest).resolve(strict=True)
    target = dest / "src"
    if dest.is_relative_to(ROOT) or target.is_symlink() or not target.is_dir():
        raise ValueError("必须指定仓库外的 libzmq 独立副本")
    generated = {"qz_delivery.hpp": DELIVERY, "qz_policy.hpp": POLICY}
    if any(
        (target / name).exists() or (target / name).is_symlink() for name in generated
    ):
        raise ValueError("实验头文件已存在")
    for name, transform in [("epoll.cpp", epoll), ("stream_engine_base.cpp", stream)]:
        path = target / name
        if path.is_symlink() or path.stat().st_nlink != 1 or not path.is_file():
            raise ValueError(f"拒绝覆盖链接或特殊文件 {name}")
        if path.read_bytes() != (ORIGIN / name).read_bytes():
            raise ValueError(f"与固定 libzmq 副本不符 {name}")
        generated[name] = transform(path.read_text())
    for name, content in generated.items():
        (target / name).write_text(content)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dest", type=Path)
    generate(parser.parse_args().dest)
