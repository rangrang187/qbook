"""为 latency 目标生成只含观测点的实验副本，未经匹配的源码版本一律拒绝。"""

from pathlib import Path
import argparse

ROOT = Path(__file__).resolve().parents[2]


def replace(src, needle, new):
    if src.count(needle) != 1:
        raise ValueError(f"请复核 latency 插桩位置 {needle!r}")
    return src.replace(needle, new)


def observe_push(src, queue, item, high, low, kind, pause):
    # 只保留成功尝试的两端。真正的发布时间处在区间内，消费方可能先于上界出队。
    original = f"if ({queue}.try_push(std::move({item}))) return true;"
    return replace(
        src,
        original + "\n    " + pause,
        f"""const auto probe_start = latency::Detail() ? latency::Now() : 0;
    if ({queue}.try_push(std::move({item}))) {{
      if (probe_start && probe_seq) {{
        const auto upper = latency::Now();
        latency::Mark(probe_seq, {low}, probe_start);
        latency::Mark(probe_seq, {high}, upper);
      }}
      return true;
    }}
    {pause}
    if (probe_start) latency::Waited(latency::{kind}, probe_start);""",
    )


def feed(src):
    src = '#ifdef QBOOK_TRANSPORT\n#include "transport/Variant.h"\n#endif\n' + src
    src = replace(
        src,
        "zmq::context_t context(1);",
        """zmq::context_t context(1);
#ifdef QBOOK_TRANSPORT
  // 与 Metrics 的同名 I/O 线程区分，便于从 /proc 按 TID 采样。
  context.set(zmq::ctxopt::thread_name_prefix, 7);
  const transport::ReceivePolicy policy(latency::trace_entry);
#endif""",
    )
    src = replace(
        src,
        "    if (!Receive(sub, message)) continue;\n    const auto recv_ns = ReceiveTime();",
        """#ifdef QBOOK_TRANSPORT
    if (!policy.Next(sub, message, latency::entry_ns)) {
      ++latency::pending_retries;
      continue;
    }
#else
    if (!Receive(sub, message)) continue;
#endif
    const auto recv_ns = ReceiveTime();""",
    )
    src = replace(
        src,
        "std::int64_t ReceiveTime() {",
        "thread_local std::uint64_t probe_recv;\nstd::int64_t ReceiveTime() {",
    )
    src = replace(
        src,
        "const auto recv_ns = ReceiveTime();",
        "probe_recv = latency::Now();\n    const auto recv_ns = ReceiveTime();",
    )
    src = replace(
        src,
        "auto decoded = DecodeFrame(bytes, recv_ns, mode_);",
        """const auto decode_start = latency::Detail() ? latency::Now() : 0;
  auto decoded = DecodeFrame(bytes, recv_ns, mode_);
  const auto decode_done = decode_start ? latency::Now() : 0;""",
    )
    src = replace(
        src,
        "std::visit(qlib::overloaded{",
        """const auto seq = latency::Seq(*decoded.event);
  latency::Mark(seq, 2, probe_recv);
#ifdef QBOOK_TRANSPORT
  if (latency::trace_entry) latency::Mark(seq, 1, latency::entry_ns);
#endif
  if (decode_start) {
    latency::Mark(seq, 3, decode_start);
    latency::Mark(seq, 4, decode_done);
  }
  std::visit(qlib::overloaded{""",
    )
    src = replace(
        src,
        "while (!control.Failed() && !stop.stop_requested()) {",
        """const auto probe_seq = latency::Detail() ? latency::Seq(event) : 0;
  while (!control.Failed() && !stop.stop_requested()) {""",
    )
    return observe_push(
        src,
        "feed_queue_",
        "event",
        5,
        15,
        "FeedFull",
        "std::this_thread::sleep_for(kQueueRetryPause);",
    )


def book(src):
    src = replace(
        src,
        "if (event) {",
        """if (event) {
      if (latency::Detail()) {
        const auto pop = latency::Now();
        latency::Mark(latency::Seq(*event), 6, pop);
      }""",
    )
    src = replace(
        src,
        "if (!Snapshot(metrics, control)) return;",
        """const auto snap = latency::Detail() ? latency::Now() : 0;
      if (!Snapshot(metrics, control)) return;
      if (snap) latency::Waited(latency::Snapshot, snap);""",
    )
    # 保留生产版本的 PAUSE。逐次记录空转会改变轮询成本并耗尽等待缓冲区。
    src = replace(
        src,
        "const auto result = Apply(event);",
        """const auto before = latency::Detail() ? latency::Now() : 0;
  const auto result = Apply(event);
  const auto after = latency::Now();""",
    )
    src = replace(
        src,
        "++events_;",
        """const auto seq = latency::Seq(event);
  latency::Mark(seq, 10, after);
  if (before) latency::Mark(seq, 7, before);
  ++events_;""",
    )
    src = replace(
        src,
        "using T = std::decay_t<decltype(value)>;",
        """const auto update = [&]() -> ApplyResult {
    using T = std::decay_t<decltype(value)>;""",
    )
    src = replace(
        src,
        "else return book.OnCancel(value);",
        """else return book.OnCancel(value);
    };
    if (!latency::Detail()) return update();
    const auto a = latency::Now();
    auto result = update();
    const auto b = latency::Now();
    latency::Mark(value.seq, 8, a);
    latency::Mark(value.seq, 9, b);
    return result;""",
    )
    src = replace(
        src,
        "if (record_queue_.try_push(std::move(record))) return true;",
        "if (record_queue_.try_push(std::move(record))) return true;",
    )
    sig = "bool BookThread::Forward(qlib::record&& record, const RunControl& control) {"
    src = replace(
        src,
        sig,
        sig
        + "\n  const auto probe_seq = latency::Detail() ? latency::Seq(record) : 0;",
    )
    return observe_push(
        src,
        "record_queue_",
        "record",
        11,
        16,
        "BookFull",
        "std::this_thread::sleep_for(std::chrono::microseconds(50));",
    )


def writer(src):
    src = replace(
        src,
        "if (record) {",
        """if (record) {
      if (latency::Detail()) {
        const auto pop = latency::Now();
        const auto seq = latency::Seq(*record);
        if (seq) latency::Mark(seq, 12, pop);
      }""",
    )
    return replace(
        src,
        "std::this_thread::sleep_for(kIdlePause);",
        """const auto idle = latency::Detail() ? latency::Now() : 0;
      std::this_thread::sleep_for(kIdlePause);
      if (idle) latency::Waited(latency::WriterIdle, idle);""",
    )


def publisher(src):
    src = '#ifdef QBOOK_TRANSPORT\n#include "transport/Variant.h"\n#endif\n' + src
    src = "#include <cstdlib>\n#include <charconv>\n" + src
    src = replace(
        src,
        "void Publish(const Trial &t) {",
        """void Publish(const Trial &t) {
#ifdef QBOOK_TRANSPORT
  transport::PublisherEndpoint endpoint;
#endif
  Ns burst = 0;
  if (const auto* env = std::getenv("QL_BURST")) {
    const auto last = env + std::char_traits<char>::length(env);
    auto [p, ec] = std::from_chars(env, last, burst);
    Require(!int(ec) && p == last && burst >= 0 && burst <= t.rate, "QL_BURST 超出范围");
  }""",
    )
    src = replace(
        src,
        '  socket.bind("tcp://127.0.0.1:*");',
        """#ifdef QBOOK_TRANSPORT
  endpoint.Bind(socket);
#else
  socket.bind("tcp://127.0.0.1:*");
#endif""",
    )
    return replace(
        src,
        "const Ns due = start + t.Due(sent);",
        """// 每秒分组，末组可短于 burst，保持绝对发送计划。
      const Ns first = burst ? sent - (sent % t.rate) % burst : sent;
      const Ns due = start + t.Due(first);""",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("outputdir", type=Path)
    out = parser.parse_args().outputdir.resolve()
    threads = ROOT / "src/Threads"
    files = {
        threads / "FeedThread.cpp": feed,
        threads / "BookThread.cpp": book,
        threads / "WriterThread.cpp": writer,
        ROOT / "benchmarks/e2e/Publisher.cpp": publisher,
    }
    outputs = {}
    for source, generate in files.items():
        target = out / source.name
        if target.resolve() in files or target.is_symlink():
            raise ValueError(f"不能覆盖源文件或符号链接 {target}")
        outputs[target] = '#include "Probe.h"\n' + generate(source.read_text())
    out.mkdir(parents=True, exist_ok=True)
    for path, text in outputs.items():
        path.write_text(text)


if __name__ == "__main__":
    main()
