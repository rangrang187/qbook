"""只转换 Writer 实验副本，按文件首条 Commit 的时间触发提前交批。"""

from parallel import _once


def header(src: str) -> str:
    return _once(
        src,
        "  bool StudyIdle();",
        """  bool StudyIdle();
  bool check_due_ = false;
  bool closing_ = false;
  void ConfigureTimeout();
  void CheckDue();""",
    )


def writer(src: str) -> str:
    # 无行情也必须检查时间。检查在出队前，避免把超时写入记成下一条的处理时间。
    src = _once(
        src,
        "  Open();\n  for (;;) {",
        """  Open();
  const bool check_due = writer_->check_due_;
  unsigned checks = 0;
  for (;;) {""",
    )
    return _once(
        src,
        "    const bool draining = stop.stop_requested();",
        """    if (check_due && (++checks & 15U) == 0) writer_->CheckDue();
    const bool draining = stop.stop_requested();""",
    )


def transform(src: str) -> str:
    src = "#include <charconv>\n" + src
    src = _once(
        src,
        "size_t drain_count;",
        """size_t drain_count;
struct Request {
  std::int64_t first, deadline;
  const char* reason;
};
Request requests[sizeof(drains) / sizeof(drains[0])];
size_t request_count;""",
    )
    src = _once(
        src,
        "void SaveWriteTimes() {",
        r"""void SaveWriteTimes() {
  auto requests_csv = e2e::Output("timeout.csv");
  requests_csv << "first,reason,deadline\n";
  for (size_t i=0; i<request_count; ++i) {
    const auto& r = requests[i];
    requests_csv << r.first << ',' << r.reason << ',' << r.deadline << '\n';
  }
  requests_csv.close();""",
    )
    src = _once(
        src,
        "struct ParquetWriter::Sink {",
        """struct ParquetWriter::Sink {
  // 只由前台 Writer 访问。所有组都记录首行，避免基线缺少相同的首行读钟开销。
  std::int64_t first = 0;
  std::int64_t timeout = 0;""",
    )
    src = _once(
        src,
        "  study_ = Study::Create();",
        "  ConfigureTimeout();\n  study_ = Study::Create();",
    )
    src = _once(
        src,
        "  if (++sink.rows == sink.batch_rows) Flush(sink);",
        """  if (++sink.rows == 1) sink.first = e2e::Now();
  if (sink.rows == sink.batch_rows) Flush(sink);""",
    )
    src = _once(
        src,
        "  if (sink.rows == 0) return;",
        """  if (sink.rows == 0) return;
  if (request_count >= sizeof(requests) / sizeof(requests[0]))
    throw std::runtime_error("交批触发记录已满");
  requests[request_count++] = {
    sink.first, sink.timeout ? sink.first + sink.timeout : 0,
    sink.rows == sink.batch_rows ? "full" : (closing_ ? "close" : "timeout")
  };""",
    )
    src = _once(
        src,
        "void ParquetWriter::Close() {",
        "void ParquetWriter::Close() {\n  closing_ = true;",
    )
    anchor = "void ParquetWriter::RequireOpen() const {"
    return _once(src, anchor, _DUE + anchor)


_DUE = r"""
void ParquetWriter::ConfigureTimeout() {
  const char* raw = std::getenv("QN_MS");
  if (!raw || !*raw) return;
  const auto* end = raw + std::char_traits<char>::length(raw);
  unsigned ms = 0;
  const auto parsed = std::from_chars(raw, end, ms);
  if (parsed.ec != std::errc{} || parsed.ptr != end || ms > 60000)
    throw std::invalid_argument("QN_MS 必须为 0 到 60000 的整数");
  if (!ms) return;
  const char* mask = std::getenv("QN_MASK");
  const std::string_view selected = mask ? mask : "";
  check_due_ = true;
  if (selected == "clock") return;
  if (selected != "T" && selected != "CT" && selected != "OCT")
    throw std::invalid_argument("QN_MASK 须为 T、CT、OCT 或 clock");
  const auto ns = ms * 1'000'000LL;
  trades_->timeout = ns;
  if (selected != "T") cancels_->timeout = ns;
  if (selected == "OCT") orders_->timeout = ns;
}

void ParquetWriter::CheckDue() {
  RequireOpen();
  try {
    for (;;) {
      const auto now = e2e::Now();
      Sink* due = nullptr;
      // 五文件共用交接机制。到期时只处理达到条件的非空批，先处理最早到期者。
      for (auto* sink : {orders_.get(), cancels_.get(), trades_.get()}) {
        if (!sink->rows || !sink->timeout || now - sink->first < sink->timeout) continue;
        if (!due || sink->first + sink->timeout < due->first + due->timeout) due = sink;
      }
      if (!due) break;
      // Flush 可能等后台腾位。返回后时间和先前不同，再检查其余文件。
      Flush(*due);
    }
  } catch (...) {
    state_ = State::Failed;
    throw;
  }
}

"""
