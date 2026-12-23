// 每个 Writer 实例只有一个交接位置。五种记录共用它，避免按文件放大在途容量。
struct ParquetWriter::Study {
  enum class Mode { Buffer, Handoff, Async, Defer };
  enum class State { Starting, Free, Posted, Failed, Stop };

  static std::unique_ptr<Study> Create() {
    const auto* env = std::getenv("QW_KIND");
    const std::string_view name = env ? env : "";
    if (name == "buffer") return std::make_unique<Study>(Mode::Buffer);
    if (name == "defer") return std::make_unique<Study>(Mode::Defer);
    if (name == "handoff") return std::make_unique<Study>(Mode::Handoff);
    if (name == "async" || name == "combo") return std::make_unique<Study>(Mode::Async);
    return {};
  }

  explicit Study(Mode mode) : mode_(mode) {
    if (mode != Mode::Handoff && mode != Mode::Async) return;
    worker_ = std::thread([this] { Run(); });
    state_.wait(State::Starting, std::memory_order_acquire);
    if (state_.load(std::memory_order_acquire) == State::Failed) {
      worker_.join();
      std::rethrow_exception(error_);
    }
  }

  ~Study() noexcept {
    if (!worker_.joinable()) return;
    // 失败清理也要等已提交的写操作离开 Sink，永不重试。
    state_.wait(State::Posted, std::memory_order_acquire);
    Publish(State::Stop);
    worker_.join();
  }

  static void Write(Sink& sink, const std::shared_ptr<arrow::Table>& table,
                    std::int64_t rows) {
/* WRITE_TABLE */
  }

  void Poll() const {
    if (state_.load(std::memory_order_acquire) == State::Failed)
      std::rethrow_exception(error_);
  }

  void Drain() {
    if (worker_.joinable()) {
      state_.wait(State::Posted, std::memory_order_acquire);
      Poll();
    } else if (table_) {
      Consume();
    }
  }

  bool Idle() {
    Poll();
    if (mode_ != Mode::Defer || !table_) return false;
    Consume();
    return true;
  }

  // 只有前台在 Drain 之后才能提交。Posted 至 Free 期间后台独占表和文件写接口，
  // 前台仍然独占 builders 和 sink.rows，可以继续追加下一批。
  void Submit(Sink& sink, std::shared_ptr<arrow::Table> table, std::int64_t rows) {
    sink_ = &sink;
    table_ = std::move(table);
    rows_ = rows;
    if (mode_ == Mode::Buffer) Consume();
    else if (mode_ != Mode::Defer) {
      Publish(State::Posted);
      if (mode_ == Mode::Handoff) Drain();
    }
  }

private:
  void Consume() {
    auto table = std::move(table_);
    Write(*sink_, table, rows_);
  }

  void Publish(State state) noexcept {
    state_.store(state, std::memory_order_release);
    state_.notify_one();
  }

  void Run() noexcept {
    try {
      std::ofstream tid;
      tid.exceptions(std::ios::badbit | std::ios::failbit);
      tid.open("bg-tid");
      tid << gettid();
      tid.close();
      Publish(State::Free);
      for (;;) {
        state_.wait(State::Free, std::memory_order_acquire);
        if (state_.load(std::memory_order_acquire) == State::Stop) return;
        Consume();
        Publish(State::Free);
      }
    } catch (...) {
      error_ = std::current_exception();
      Publish(State::Failed);
    }
  }

  const Mode mode_;
  Sink* sink_ = nullptr;
  std::shared_ptr<arrow::Table> table_;
  std::int64_t rows_ = 0;
  std::exception_ptr error_;
  std::atomic<State> state_{State::Starting};
  std::thread worker_;
};

bool ParquetWriter::StudyIdle() {
  try {
    return study_ && study_->Idle();
  } catch (...) {
    state_ = State::Failed;
    throw;
  }
}
