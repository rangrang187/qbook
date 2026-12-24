"""替换实验副本的批次交接，保留原槽对照和写入成功回调。"""

from pathlib import Path

from parallel import _once


def transform(src):
    # 与 drain、write 同步编号，无需在热路径做文件 I/O。
    src = "#include <qlib/single_queue.h>\n" + src
    src = _once(
        src,
        "size_t drain_count;",
        """size_t drain_count;
long long posted[sizeof(drains)/sizeof(drains[0])];
size_t posted_count;""",
    )
    src = _once(
        src,
        "  drain.close();",
        r"""  drain.close();
  auto pub = e2e::Output("posted.csv");
  pub << "time\n";
  for (size_t i=0; i<posted_count; ++i) pub << posted[i] << '\n';
  pub.close();""",
    )
    src = _once(
        src,
        "  explicit Study(Mode mode) : mode_(mode) {",
        Path(__file__).with_suffix(".inc").read_text()
        + "  explicit Study(Mode mode) : capacity_(Capacity(mode)), queue_(capacity_), mode_(mode) {",
    )
    src = _once(
        src,
        "    if (!worker_.joinable()) return;",
        """    if (!worker_.joinable()) return;
    if (capacity_) {
      // 先终止所有已发布任务的访问，再由前台清理文件和构建器。
      // 失败时后台已记录异常并退出。析构不得抛异常。
      try { WaitUntil(submitted_); } catch (...) {}
      published_.store(terminal_, std::memory_order_release);
      published_.notify_one();
      worker_.join();
      return;
    }""",
    )
    src = _once(
        src,
        "  void Drain() {",
        """  void Drain() {
    if (capacity_) return WaitUntil(submitted_);""",
    )
    src = _once(
        src,
        "    sink_ = &sink;",
        """    if (posted_count == sizeof(posted)/sizeof(posted[0]))
      throw std::runtime_error("批次发布记录已满");
    posted[posted_count++] = e2e::Now();
    if (capacity_) {
      Poll();
      if (!queue_.try_push(Pending{&sink, std::move(table), rows}))
        throw std::logic_error("交接额度与队列容量不一致");
      published_.store(++submitted_, std::memory_order_release);
      published_.notify_one();
      return;
    }
    sink_ = &sink;""",
    )
    src = _once(
        src,
        "      Publish(State::Free);\n      for (;;) {",
        """      Publish(State::Free);
      if (capacity_) return RunSlots();
      for (;;) {""",
    )
    src = _once(
        src,
        "      Publish(State::Failed);",
        """      Publish(State::Failed);
      if (capacity_) {
        completed_.store(terminal_, std::memory_order_release);
        completed_.notify_one();
      }""",
    )
    return _once(src, "    study_->Drain();\n    drains[", "    study_->AcquireSlot();\n    drains[")
