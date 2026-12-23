// 只给实验副本使用。一条 XPUB/SUB 连接，非加密 ZMTP 3，短单帧，禁用心跳。
// 每个线程独占数组，退出时一次落盘。额外时钟和写内存会扰动结果。
#pragma once
#include "msg.hpp"
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <string>
#include <time.h>
#include <vector>

namespace qp_trace {
typedef int64_t I;
inline I Now() {
    timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) abort();
    return t.tv_sec * 1000000000LL + t.tv_nsec;
}
struct Event {
    I seq, a, b, c, d, e;
};
static_assert(sizeof(Event) == 48, "layout");
struct Trace {
    bool pub, enabled;
    std::string path;
    std::vector<Event> entries;
    size_t count, edge;
    I last_read, available, written, begin;
    Trace() : pub(false), enabled(false), count(0), edge(0), last_read(0),
              available(0), written(0), begin(0) {
        const char *role = getenv("QZ_ROLE"), *dir = getenv("QZ_DIR"), *n = getenv("QZ_COUNT");
        if (!role || !dir || !n) return;
        pub = !strcmp(role, "pub");
        enabled = pub || !strcmp(role, "full");
        path = std::string(dir) + "/trace-";
    }
    static I Seq(const void *v, size_t n) {
        if (n != 81 && n != 65 && n != 49) return 0;
        const unsigned char *p = static_cast<const unsigned char *>(v);
        if (!((p[0] == 0 && n == 81) || (p[0] == 1 && n == 65)
              || (p[0] == 3 && n == 49))) return 0;
        I s;
        memcpy(&s, p + 1, sizeof(s));
        return s;
    }
    Event &Next(I seq, const char *suffix) {
        if (!count) {
            entries.resize(100000 + strtoull(getenv("QZ_COUNT"), NULL, 10));
            path += suffix;
        }
        if (count >= entries.size() || seq != static_cast<I>(count + 1)) abort();
        entries[count].seq = seq;
        return entries[count++];
    }
    void Init(const void *v, size_t n) {
        if (!enabled || !pub) return;
        const I seq = Seq(v, n);
        if (seq) Next(seq, "app.bin").a = Now();
    }
    void Mark(int field) {
        if (!pub || !count) return;
        Event &e = entries[count-1];
        if (field == 1) e.b = Now();
        if (field == 2) e.c = Now();
        if (field == 3) e.d = Now();
        if (field == 4) e.e = Now();
    }
    void Frame(zmq::msg_t &m, bool sending) {
        if (!enabled || sending != pub) return;
        const I seq = Seq(m.data(), m.size());
        if (!seq) return;
        Event &e = Next(seq, sending ? "tx.bin" : "rx.bin");
        e.a = sending ? Now() : last_read;
        if (sending) {
            // 每帧两字节短头，按最后一个字节所在的成功 write 归组，涵盖部分写。
            available += m.size() + 2;
            e.b = available;
        } else e.b = Now();
    }
    void WriteBegin() { if (pub && count) begin = Now(); }
    void WriteEnd(int n) {
        if (!pub || !count || n <= 0) return;
        const I end = Now();
        written += n;
        if (written > available) abort();
        while (edge < count && entries[edge].b <= written) {
            entries[edge].c = begin;
            entries[edge++].d = end;
        }
    }
    void Read() { if (!pub) last_read = Now(); }
    void Flush() {
        if (!pub && count != edge) {
            entries[count-1].c = Now();
            edge = count;
        }
    }
    ~Trace() {
        if (!count) return;
        FILE *f = fopen(path.c_str(), "wb");
        if (!f || fwrite(entries.data(), sizeof(Event), count, f) != count || fclose(f)) abort();
    }
};
inline Trace &T() {
    static thread_local Trace trace;
    return trace;
}
}
