#include "e2e/Trial.h"
#include <charconv>
#include <iostream>
using namespace qbook::e2e;
int main(int argc, char **argv) {
  try {
    if (argc == 2 && std::string(argv[1]) == "check") {
      CheckGenerator();
      return 0;
    }
    Require(argc == 7, "role rate warm seconds guard mode");
    auto number = [](std::string_view s) {
      Ns n{};
      auto [end, ec] = std::from_chars(s.begin(), s.end(), n);
      Require(ec == std::errc{} && end == s.end() && n >= 0 && n <= 2000000,
              "无效参数");
      return n;
    };
    Trial t{number(argv[2]), number(argv[3]), number(argv[4]), number(argv[5]),
            argv[6]};
    Require(t.rate > 0 && t.seconds > 0 && t.Count() <= 100000000 &&
                t.warm + t.seconds + t.guard <= 300,
            "事件规模超限");
    Require(t.mode == "A" || t.mode == "B" || t.mode == "C" || t.mode == "cal",
            "实验模式错误");
    const std::string role = argv[1];
    if (role == "publish")
      Publish(t);
    else if (role == "receive")
      Receive(t);
    else if (role == "service")
      Run(t);
    else if (role == "verify")
      Validate(t);
    else
      throw std::invalid_argument("未知实验角色");
    return 0;
  } catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
  }
}
