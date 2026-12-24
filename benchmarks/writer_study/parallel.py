"""仅转换构建目录中的 ParquetWriter 副本。所有实验 TU 使用 header() 生成的头。"""

from pathlib import Path


def _once(src: str, old: str, new: str) -> str:
    if src.count(old) != 1:
        raise ValueError(f"ParquetWriter 源码锚点已变化 {old!r}")
    return src.replace(old, new, 1)


def header(src: str) -> str:
    # 在 sinks 之后声明，异常展开时优先停止、回收工作线程。
    return _once(
        src,
        "  State state_ = State::Open;",
        """  struct Study;
  std::unique_ptr<Study> study_;
  bool StudyIdle();
  State state_ = State::Open;""",
    )


def transform(src: str) -> str:
    src = """#include <atomic>
#include <cstdlib>
#include <fstream>
#include <thread>
#include <unistd.h>
""" + src
    # 共用真实的 WriteBatch 和成功回调，只替换交接，避免启用两套后台。
    src = _once(
        src,
        "  if (options_.background) background_ = std::make_unique<Background>(options_.max_inflight_batches);",
        "  study_ = Study::Create();",
    )
    src = _once(
        src,
        """  if (!background_) WriteBatch(sink, table, rows);
  sink.rows = 0;
  Reserve(sink);
  if (background_) background_->Submit(sink, std::move(table));""",
        """  if (!study_) {
    Study::Write(sink, table, rows);
    sink.rows = 0;
    Reserve(sink);
    return;
  }
  batch.reset();
  sink.rows = 0;
  Reserve(sink);
  study_->Submit(sink, std::move(table), rows);""",
    )
    src = _once(
        src,
        "  if (background_) background_->WaitForSlot();\n  const auto rows = sink.rows;",
        "  if (study_) study_->Drain();\n  const auto rows = sink.rows;",
    )
    impl = Path(__file__).with_name("parallel.inc").read_text(encoding="utf-8")
    impl = _once(impl, "/* WRITE_TABLE */", "    ParquetWriter::WriteBatch(sink, table, rows);")
    ctor = "ParquetWriter::ParquetWriter(const std::filesystem::path& run_dir, std::int64_t batch_rows)\n"
    src = _once(src, ctor, impl + "\n" + ctor)
    src = _once(
        src,
        "try { if (background_) background_->CheckFailure(); append(*sink, value);",
        "try { if (study_) study_->Poll(); append(*sink, value);",
    )
    cleanup = "void ParquetWriter::Cleanup() noexcept {"
    src = _once(src, cleanup, cleanup + "\n  study_.reset();")
    src = _once(
        src,
        "      Flush(*sink);",
        """      Flush(*sink);
      if (study_) study_->Drain();""",
    )
    src = _once(
        src,
        "  try {\n    if (background_) background_->Wait();\n    for (auto* sink :",
        "  try {\n    if (study_) study_->Drain();\n    for (auto* sink :",
    )
    return _once(
        src,
        "    state_ = State::Closed;",
        """    study_.reset();
    state_ = State::Closed;""",
    )
