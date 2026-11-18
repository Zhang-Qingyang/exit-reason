#pragma once
#include <cstdio>
#include <cstdlib>
#include <string>
#include <utility>

namespace exit_reason {
inline void record(const char* code) {
  std::fprintf(stderr, "NAV_EXIT code=%s\n", code);
}

template<class Base>
class error : public Base {
public:
  error(const char* code, const std::string& message)
  : Base(std::string("[") + code + "] " + message), code_(code) {}
  const std::string& reason() const noexcept { return code_; }
private:
  std::string code_;
};

template<class Base>
[[noreturn]] inline void fail(const char* code, const std::string& message) {
  throw error<Base>(code, message);
}

[[noreturn]] inline void exit_process(const char* code, int status) {
  std::fprintf(stderr, "NAV_EXIT code=%s status=%d\n", code, status);
  std::exit(status);
}
}  // namespace exit_reason
