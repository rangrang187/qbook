"""为仓库外、已应用 V6 的 libzmq 副本添加 V8 首次写入及 V9 备用缓冲。

QP_V8=0/1/4/8/16 只对 XPUB 从空闲恢复的首次写入生效。QP_V9=0/2/4/8
只对实验行情接收线程生效。QP_DIAG=1 才采集取块和 malloc 的嵌套耗时。
每个文件每连接一行，计数覆盖初始化、预热、正式、保护和退出。
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TX_SAVE = r"""
        const char *qp_dir = getenv ("QP_DIR");
        const std::string path = qp_dir && *qp_dir ? qp_dir : dir;
        std::ofstream f8 (path + "/v8.csv", std::ios_base::app);
        if (f8.tellp () == 0) {
            f8 << "limit,starts,limited,full";
            for (unsigned i = 1; i <= 16; ++i) f8 << ",f" << i;
            f8 << ",f17p\n";
        }
        f8 << qp_limit << ',' << idle << ',' << qp_limited;
        for (unsigned i = 0; i <= 17; ++i) f8 << ',' << qp_first[i];
        f8 << '\n';
"""

TX_CAP = r"""
            // 稳定连接从空闲恢复后的第一轮，达到条数即提交。
            // 未调用下一次 pull，因此不能把这里当作队列读空。
            // V6 的 saw_empty 仍为 false，保留 EPOLLOUT 继续发送。
            if (normal && frames == _qt_tx.qp_limit
                && _outsize < static_cast<size_t> (_options.out_batch_size)) {
                ++_qt_tx.qp_limited;
                break;
            }
"""

TX_HIST = r"""
    // 记录首次提交 write 前完整编码的帧数。批满可能包含半帧，单列。
    if (normal && frames) {
        const bool full = _outsize >= static_cast<size_t> (_options.out_batch_size);
        ++_qt_tx.qp_first[full ? 0 : frames > 16 ? 17 : frames];
    }
"""

RX_STATS = r"""
    struct stats_t {
        typedef unsigned long long ns_t;
        std::string file;
        unsigned limit = 0, used = 0;
        bool diag = false;
        unsigned char *spare[8] = {};
        ns_t calls = 0, reads = 0, hits = 0, fallback = 0, allocs = 0;
        ns_t alloc_ns = 0, elapsed_ns = 0, borrowed = 0, spill = 0;
        static ns_t now () {
            timespec ts;
            clock_gettime (CLOCK_MONOTONIC, &ts);
            return ts.tv_sec * 1000000000ULL + ts.tv_nsec;
        }
        stats_t ();
        ~stats_t ();
    } qp9;
"""

RX_INIT = r"""
zmq::shared_message_memory_allocator::stats_t::stats_t ()
{
    const char *dir = getenv ("QP_DIR");
    if (!dir || !*dir) dir = getenv ("QZ_DIR");
    const char *role = getenv ("QZ_ROLE");
    if (!dir || !*dir || !role) return;
    char name[16] = {};
    if (prctl (PR_GET_NAME, name)) return;
    const bool full = !strcmp (role, "full") && !strcmp (name, "7/ZMQbg/IO/0");
    const bool iso = !strcmp (role, "iso") && !strcmp (name, "ZMQbg/IO/0");
    if (!full && !iso) return;
    file = std::string (dir) + "/v9.csv";
    const char *cap = getenv ("QP_V9");
    if (cap && (!strcmp (cap, "2") || !strcmp (cap, "4") || !strcmp (cap, "8")))
        limit = static_cast<unsigned> (atoi (cap));
    const char *d = getenv ("QP_DIAG");
    diag = d && !strcmp (d, "1");
}

zmq::shared_message_memory_allocator::stats_t::~stats_t ()
{
    // 每个备用块只释放自己的一份引用，消息仍在使用时由原回调最终释放。
    for (unsigned i = 0; i < used; ++i)
        shared_message_memory_allocator::call_dec_ref (NULL, spare[i]);
    if (file.empty ()) return;
    static std::mutex lock;
    std::lock_guard<std::mutex> guard (lock);
    std::ofstream out (file, std::ios_base::app);
    if (out.tellp () == 0)
        out << "limit,diag,calls,reuse,hits,fallback,allocs,alloc_ns,elapsed_ns,"
               "reads,borrowed,spill,used\n";
    out << limit << ',' << diag << ',' << calls << ',' << calls - hits - allocs
        << ',' << hits << ',' << fallback << ',' << allocs << ',' << alloc_ns
        << ',' << elapsed_ns << ',' << reads << ',' << borrowed << ',' << spill
        << ',' << used << '\n';
}
"""

RX_SWAP = r"""
    const stats_t::ns_t start = qp9.diag ? stats_t::now () : 0;
    ++qp9.calls;
    // 只有该 I/O 线程能够增加块的引用。其他持有者只能释放。
    // 仍有引用的当前块留给既有消息，只有计数为 1 的备用块可交换。
    if (qp9.limit && _buf && reinterpret_cast<atomic_counter_t *> (_buf)->get () > 1) {
        unsigned i = 0;
        for (; i < qp9.used; ++i) {
            if (reinterpret_cast<atomic_counter_t *> (qp9.spare[i])->get () == 1) {
                std::swap (qp9.spare[i], _buf);
                ++qp9.hits;
                break;
            }
        }
        if (i == qp9.used) {
            if (i < qp9.limit) {
                qp9.spare[qp9.used++] = _buf;
                _buf = NULL;
            } else {
                ++qp9.fallback;  // 全部繁忙，沿用原 release/malloc，不等待。
            }
        }
    }
"""


def patch(src: Path):
    """仅修改临时源码，逐一确认锚点后才写入。"""
    src = Path(src).resolve(strict=True)
    if src.name != "src" or ROOT in src.parents:
        raise ValueError("仅允许仓库外的临时 libzmq/src")
    edits = {}

    def change(name, old, new):
        p = src / name
        if p.is_symlink() or p.stat().st_nlink != 1:
            raise ValueError("拒绝修改链接文件")
        t = edits[p] if p in edits else p.read_text()
        if p not in edits and name == "qtx.hpp" and "qp_limit" in t:
            raise ValueError("V8/V9 已应用")
        if t.count(old) != 1:
            raise ValueError(f"V8/V9 锚点不唯一 {name} {old!r}")
        edits[p] = t.replace(old, new)

    tx = "qtx.hpp"
    change(
        tx,
        "    void init () {",
        """    size_t qp_limit = 0;
    ns_t qp_limited = 0;
    ns_t qp_first[18] = {};
    void init () {
        const char *limit = getenv ("QP_V8");
        if (limit && (!strcmp (limit, "1") || !strcmp (limit, "4")
                      || !strcmp (limit, "8") || !strcmp (limit, "16")))
            qp_limit = static_cast<size_t> (atoi (limit));""",
    )
    k = '        std::ofstream f (dir + "/tx.csv", std::ios_base::app);'
    change(tx, k, TX_SAVE + k)
    k = "            _outsize += n;"
    change("stream_engine_base.cpp", k, k + TX_CAP)
    k = "    size_t requested = _outsize;"
    change("stream_engine_base.cpp", k, TX_HIST + k)

    h = "decoder_allocators.hpp"
    c = "decoder_allocators.cpp"
    k = '#include "atomic_counter.hpp"'
    change(h, k, k + "\n#include <string>\n#include <time.h>")
    k = "    unsigned char *allocate ();"
    change(h, k, RX_STATS + k)
    k = "void resize (std::size_t new_size_) { _buf_size = new_size_; }"
    change(h, k, k.replace("_buf_size =", "++qp9.reads; _buf_size ="))
    k = '#include "decoder_allocators.hpp"'
    change(
        c,
        k,
        k + """
#include <cstring>
#include <fstream>
#include <mutex>
#include <sys/prctl.h>
#include <time.h>
#include <utility>
""" + RX_INIT,
    )
    k = "unsigned char *zmq::shared_message_memory_allocator::allocate ()\n{"
    change(c, k, k + RX_SWAP)
    k = "        _buf = static_cast<unsigned char *> (std::malloc (allocationsize));"
    change(
        c,
        k,
        """        ++qp9.allocs;
        const stats_t::ns_t t = qp9.diag ? stats_t::now () : 0;
"""
        + k
        + """
        if (qp9.diag) qp9.alloc_ns += stats_t::now () - t;""",
    )
    k = "    return _buf + sizeof (zmq::atomic_counter_t);\n}\n\nvoid zmq::shared_message_memory_allocator::deallocate ()"
    change(c, k, "    if (qp9.diag) qp9.elapsed_ns += stats_t::now () - start;\n" + k)
    k = "            allocator.inc_ref ();"
    change("v2_decoder.cpp", k, k + "\n            ++allocator.qp9.borrowed;")
    k = "        rc = _in_progress.init_size (static_cast<size_t> (msg_size_));"
    change("v2_decoder.cpp", k, "        if (_zero_copy) ++allocator.qp9.spill;\n" + k)
    for p, text in edits.items():
        p.write_text(text)
