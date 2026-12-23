"""仅转换构建目录中的 ParquetWriter 副本。所有实验 TU 使用 header() 生成的头。"""

from pathlib import Path


def _once(src: str, old: str, new: str) -> str:
    if src.count(old) != 1:
        raise ValueError(f"ParquetWriter 源码锚点已变化 {old!r}")
    return src.replace(old, new, 1)


def header(src: str) -> str:
    for name in ("Commit", "Flush"):
        src = _once(src, f"static void {name}(Sink&);", f"void {name}(Sink&);")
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
    # 保留唯一的真实 WriteTable 调用和成功回调，供外层统一插入探针。
    first = src.index(
        '  Check(sink.writer->WriteTable(*table, rows), sink.file, "WriteTable");'
    )
    last = src.index("  sink.rows = 0;", first)
    write = src[first:last]
    if write.count("e2e::BatchWritten(sink.file, rows);") != 1:
        raise ValueError("批次成功回调已变化")
    src = _once(
        src,
        write + "  sink.rows = 0;\n  Reserve(sink);",
        """  if (!study_) {
    Study::Write(sink, table, rows);
    sink.rows = 0;
    Reserve(sink);
    return;
  }
  // 四种拆分模式都先准备好下一批的列缓冲，再交出已封好的表。
  batch.reset();
  sink.rows = 0;
  Reserve(sink);
  study_->Submit(sink, std::move(table), rows);""",
    )
    src = _once(
        src,
        "  const auto rows = sink.rows;",
        "  if (study_) study_->Drain();\n  const auto rows = sink.rows;",
    )
    impl = Path(__file__).with_name("parallel.inc").read_text(encoding="utf-8")
    impl = _once(impl, "/* WRITE_TABLE */", write.rstrip())
    ctor = "ParquetWriter::ParquetWriter(const std::filesystem::path& run_dir, std::int64_t batch_rows)\n"
    src = _once(src, ctor, impl + "\n" + ctor)
    opened = (
        '  books_ = OpenBooks(run_dir / "books.parquet", batch_rows, output_factory);'
    )
    src = _once(src, opened, opened + "\n  study_ = Study::Create();")
    src = _once(
        src,
        "try { append(*sink, value);",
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
        "  try {\n    for (auto* sink :",
        "  try {\n    if (study_) study_->Drain();\n    for (auto* sink :",
    )
    return _once(
        src,
        "    state_ = State::Closed;",
        """    study_.reset();
    state_ = State::Closed;""",
    )
