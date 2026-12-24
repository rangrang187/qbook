// 事后重建模拟器的事件类型序列，不在服务计时进程内执行。
// 只按顺序输出每条行情属于哪个文件，不推算任何实际接收时间。
#include "MarketGenerator.h"
#include <cstdint>
#include <iostream>
#include <stdexcept>
#include <string>
#include <variant>

int main(int argc, char** argv) try {
  if (argc!=2) throw std::invalid_argument("需要完整行情数");
  const auto n = std::stoll(argv[1]);
  qbook::e2e::MarketGenerator generator;
  std::ios::sync_with_stdio(false);
  std::cout.exceptions(std::ios::failbit|std::ios::badbit);
  for (std::int64_t i=0; i<n; ++i) {
    auto e = generator.Next();
    if (std::holds_alternative<qlib::order>(e))
      std::cout.put('O');
    else if (std::holds_alternative<qlib::cancel>(e))
      std::cout.put('C');
    else if (std::holds_alternative<qlib::trade>(e))
      std::cout.put('T');
    else throw std::runtime_error("遇到非 MBO 事件");
  }
  std::cout.flush();
} catch (const std::exception& e) {
  std::cerr << e.what() << '\n';
  return 1;
}
