#pragma once
#include <cstdio>
#include <cstdlib>
#include <string>
#include <utility>
#include <type_traits>

namespace exit_reason {
inline void record(const char* code) {
  std::fprintf(stderr, "NAV_EXIT code=%s\n", code);
}

template<class Base>
class error : public Base {
public:
  template<class... Args>
  error(const char* code, Args&&... args)
  : Base(std::forward<Args>(args)...), code_(code), message_(std::string("[") + code + "] " + Base::what()) {}
  const char* what() const noexcept override { return message_.c_str(); }
  const std::string& reason() const noexcept { return code_; }
private:
  std::string code_, message_;
};

template<class Base, class... Args>
[[noreturn]] inline void fail(const char* code, Args&&... args) {
  record(code);
  if constexpr (std::is_final_v<Base>) {
    throw Base(std::forward<Args>(args)...);
  } else {
    throw error<Base>(code, std::forward<Args>(args)...);
  }
}

template<class Action>
decltype(auto) run(const char* code, Action&& action) {
  record(code);
  return std::forward<Action>(action)();
}

template<class Value>
Value result(const char* code, Value value) {
  if constexpr (std::is_integral_v<Value>) {
    std::fprintf(stderr, "NAV_EXIT code=%s status=%lld\n", code, static_cast<long long>(value));
  } else {
    record(code);
  }
  return value;
}

[[noreturn]] inline void exit_process(const char* code, int status) {
  std::fprintf(stderr, "NAV_EXIT code=%s status=%d\n", code, status);
  std::exit(status);
}
}  // namespace exit_reason
