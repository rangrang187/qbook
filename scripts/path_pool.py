"""只对仓库外已生成的 Publisher.cpp 启用 A/B/C 发送实验。"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

START = r"""template<char Mode>
void PublishMode(const Trial &t, transport::PathPool &pool, Ns &cpu) {"""

ENTRY = r"""
void Publish(const Trial &t) {
  const auto* option = std::getenv("QP_V10");
  const std::string_view mode = option ? option : "A";
  Require(mode == "A" || mode == "B" || mode == "C", "QP_V10 必须为 A/B/C");
  transport::PathPool pool(mode == "A" ? 0 : 65536);
  Ns cpu = 0;
  if (mode == "A") PublishMode<'A'>(t, pool, cpu);
  else if (mode == "B") PublishMode<'B'>(t, pool, cpu);
  else PublishMode<'C'>(t, pool, cpu);
  pool.Finish(mode.front(), kInitial + t.Count(), cpu);
}
"""

ENCODE = r"""        auto encoded = testing::EncodeFeedEvent(g.Next());
        Item frame;
        if constexpr (Mode == 'A') {
          frame = encoded;
        } else {
          if (!pool.Prepare(i, encoded, stop)) return;
          frame = static_cast<std::uint64_t>(i);
        }"""

SEND = r"""  auto send = [&](const Item &frame) {
    if constexpr (Mode != 'A') {
      pool.Send<Mode == 'C'>(socket, frame);
    } else {
      auto sent = socket.send(zmq::buffer(frame.storage.data(), frame.size),
                              zmq::send_flags::none);
      if (!sent || *sent != frame.size)
        throw std::runtime_error("XPUB send 超时或失败");
    }
  };"""


def patch(path: Path) -> None:
    path = Path(path)
    if (
        path.resolve().is_relative_to(ROOT)
        or path.is_symlink()
        or path.stat().st_nlink != 1
        or path.name != "Publisher.cpp"
    ):
        raise ValueError("只能补丁仓库外的临时 Publisher.cpp")
    src = path.read_text()
    if "transport::PublisherEndpoint endpoint;" not in src:
        raise ValueError("缺少 transport 入口")
    replacements = [
        ("void Publish(const Trial &t) {", START),
        (
            "qlib::single_queue<testing::EncodedFrame> frames(65536);",
            """using Item = std::conditional_t<Mode == 'A', testing::EncodedFrame, std::uint64_t>;
  qlib::single_queue<Item> frames(65536);""",
        ),
        (
            "      MarketGenerator g;",
            "      const auto start_cpu = transport::PathPool::CpuTime();\n      MarketGenerator g;",
        ),
        ("        auto frame = testing::EncodeFeedEvent(g.Next());", ENCODE),
        (
            "    } catch (...) {\n      failed = true;",
            """      cpu = transport::PathPool::CpuTime() - start_cpu;
    } catch (...) {
      failed = true;""",
        ),
        (
            "      ++empty;\n      std::this_thread::yield();",
            """      ++empty;
      // 订阅者退出时，XPUB 需要先处理管道终止命令才能释放在途消息。
      // 消费者在等生产者交票，生产者又可能正在等这批槽归还。
      if constexpr (Mode != 'A')
        (void)socket.get(zmq::sockopt::events);
      std::this_thread::yield();""",
        ),
        (
            """  auto send = [&](const testing::EncodedFrame &frame) {
    auto sent = socket.send(zmq::buffer(frame.storage.data(), frame.size),
                            zmq::send_flags::none);
    if (!sent || *sent != frame.size)
      throw std::runtime_error("XPUB send 超时或失败");
  };""",
            SEND,
        ),
        (
            "  report();\n}",
            '  report();\n  producer.join();\n  Require(!failed, "生成器异常");\n}' + ENTRY,
        ),
    ]
    for before, after in replacements:
        if src.count(before) != 1:
            raise ValueError(f"Publisher.cpp 锚点失配 {before}")
        src = src.replace(before, after)
    path.write_text('#include "transport/PathPool.h"\n' + src)


if __name__ == "__main__":
    import sys

    patch(Path(sys.argv[1]))
