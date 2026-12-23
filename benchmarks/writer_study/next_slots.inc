  // 仅供 Writer 实验使用。K 包含已经被后台取走、尚未报告成功的那一批。
  struct Pending {
    Sink* sink;
    std::shared_ptr<arrow::Table> table;
    std::int64_t rows;
  };

  static size_t Capacity(Mode mode) {
    const char* env = std::getenv("QN_K");
    const std::string_view k = env ? env : "";
    if (k.empty() || k == "0") return 0;
    if (mode != Mode::Async) throw std::invalid_argument("QN_K requires combo/async");
    if (k == "1") return 1;
    if (k == "2") return 2;
    if (k == "4") return 4;
    if (k == "8") return 8;
    throw std::invalid_argument("QN_K must be 0, 1, 2, 4 or 8");
  }

  // 仅有一个前台生成者。等待额度后到 Submit 之间没有别的线程可以占用该位置。
  void AcquireSlot() {
    if (!capacity_) return Drain();
    WaitUntil(submitted_ < capacity_ ? 0 : submitted_ + 1 - capacity_);
  }

  void WaitUntil(size_t target) {
    for (;;) {
      const auto n = completed_.load(std::memory_order_acquire);
      if (n == terminal_) std::rethrow_exception(error_);
      if (n >= target) return;
      completed_.wait(n, std::memory_order_acquire);
    }
  }

  void RunSlots() {
    size_t n = 0;
    for (;;) {
      const auto end = published_.load(std::memory_order_acquire);
      if (end == terminal_) return;  // 仅排空后或出现错误后才会停止。
      if (end == n) {
        published_.wait(n, std::memory_order_acquire);
        continue;
      }
      {
        auto item = queue_.try_pop();
        if (!item) throw std::logic_error("后台未能取出已发布的表");
        Write(*item->sink, item->table, item->rows);
      }
      // try_pop 已经归还队列存储。只有 WriteTable 和回调完成，才归还交接额度。
      completed_.store(++n, std::memory_order_release);
      completed_.notify_one();
    }
  }

  static constexpr size_t terminal_ = std::numeric_limits<size_t>::max();
  const size_t capacity_;
  qlib::single_queue<Pending> queue_;
  alignas(QLIB_CACHE_LINE) std::atomic<size_t> published_{0};
  size_t submitted_ = 0;
  alignas(QLIB_CACHE_LINE) std::atomic<size_t> completed_{0};
