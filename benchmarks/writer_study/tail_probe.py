"""仅处理 next_build 生成的副本。QN_TAIL=1 交接和批 CPU，2 加分项墙钟，3 加分项 CPU。"""

import sys
from pathlib import Path

from parallel import _once


def transform(src):
    def edit(a, b):
        nonlocal src
        src = _once(src, a, b)

    edit('#include "next_probe.h"', '#include "next_probe.h"\n#include "tail_probe.inc"')
    edit('void SaveWriteTimes() {', 'void SaveWriteTimes() {\n  qtail::Save(span_count);')
    edit('    const auto begin = e2e::Now();\n    study_->AcquireSlot();',
         '''    if (qtail::level) {
      qtail::f = &qtail::front[drain_count];
      qtail::f->cpu = qtail::Cpu();
    }
    const auto begin = e2e::Now();
    study_->AcquireSlot();''')
    line = '    drains[drain_count++] = {begin, e2e::Now()};'
    edit(line, line+'\n    if (qtail::f) qtail::f->cpu = qtail::Cpu() - qtail::f->cpu;')
    for wait in ['completed_.wait(n, std::memory_order_acquire);',
                 'state_.wait(State::Posted, std::memory_order_acquire);\n      Poll();']:
        edit('      '+wait,'      qtail::WaitBegin();\n      '+wait+'\n      qtail::WaitEnd();')
    def signal(store, notify, name, pad):
        ptr = 'qtail::f' if name == 'pub' else 'qtail::b'
        def mark(attr):
            return f'if ({ptr}) {ptr}->{name}.{attr} = qtail::Now();'
        edit(store+'\n'+pad+notify, ('\n'+pad).join([
            mark('begin'),store,mark('store'),notify,mark('notify'),ptr+' = nullptr;']))
    signal('published_.store(++submitted_, std::memory_order_release);',
           'published_.notify_one();','pub','      ')
    signal('completed_.store(++n, std::memory_order_release);',
           'completed_.notify_one();','done','      ')
    # 原单批模式用同一个 Publish。启动、关闭以及异常时线程本地指针均为空。
    edit('    state_.store(state, std::memory_order_release);\n    state_.notify_one();',
         '''    auto* marker = qtail::f ? &qtail::f->pub : (qtail::b ? &qtail::b->done : nullptr);
    if (marker) marker->begin = qtail::Now();
    state_.store(state, std::memory_order_release);
    if (marker) marker->store = qtail::Now();
    state_.notify_one();
    if (marker) marker->notify = qtail::Now();
    qtail::f = nullptr;
    qtail::b = nullptr;''')
    edit('    ParquetWriter::WriteBatch(sink, table, rows);',
         '''    if (qtail::level && span_count < 200000) {
      qtail::b = &qtail::back[span_count];
      qtail::b->pick = qtail::Now();
    }
    ParquetWriter::WriteBatch(sink, table, rows);
    if (qtail::b) qtail::b->callback = qtail::Now();''')
    line = '  const auto start = e2e::Now();'
    edit(line, '''  if (qtail::b) {
    qtail::active = qtail::level >= 2;
    qtail::b->cpu = qtail::Cpu();
  }
''' + line)
    line = '  spans[span_count++] = {start, e2e::Now()};'
    edit(line, line+'''
  if (qtail::b) {
    qtail::b->cpu = qtail::Cpu() - qtail::b->cpu;
    qtail::active = false;
  }''')
    return src


if __name__ == "__main__":
    path = Path(sys.argv[1]).resolve()
    if path.parts[-3:] != ("next", "study", "ParquetWriter.cpp"):
        raise ValueError("仅限 next/study/ParquetWriter.cpp 临时副本")
    path.write_text(transform(path.read_text()))
