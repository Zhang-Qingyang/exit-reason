#pragma once
#include <cstdio>
#include <cstdlib>
#include <string>
#include <utility>
#include <type_traits>
#include <exception>
#include <functional>
#include <cstring>

#ifndef EXIT_REASON_REVISION
#define EXIT_REASON_REVISION "unknown"
#endif
#ifndef EXIT_REASON_SOURCE_ROOT
#define EXIT_REASON_SOURCE_ROOT ""
#endif
#ifndef EXIT_REASON_DIRTY
#define EXIT_REASON_DIRTY "unknown"
#endif

namespace exit_reason {
struct location {
  const char* file;
  int line;
  const char* function;
  static constexpr location current(const char* file = __builtin_FILE(), int line = __builtin_LINE(),
                                    const char* function = __builtin_FUNCTION()) noexcept {
    return {file, line, function};
  }
};

// Implicit construction captures the SDK caller without changing existing call syntax.
struct reason {
  const char* code;
  location source;
  reason(const char* code, const char* file = __builtin_FILE(), int line = __builtin_LINE(),
         const char* function = __builtin_FUNCTION()) noexcept : code(code), source{file, line, function} {}
};

inline const char* relative_file(const char* file) noexcept {
  constexpr auto root = EXIT_REASON_SOURCE_ROOT;
  const auto length = std::strlen(root);
  return length && std::strncmp(file, root, length) == 0 && file[length] == '/' ? file + length + 1 : file;
}

struct context;
inline thread_local const context* active_context = nullptr;
struct context {
  location source;
  const context* parent;
  explicit context(location source = location::current()) noexcept : source(source), parent(active_context) { active_context = this; }
  ~context() { active_context = parent; }
  context(const context&) = delete;
  context& operator=(const context&) = delete;
};

inline void record(reason value, const char* exception = nullptr, const char* status = nullptr) {
  ::flockfile(stderr);
  std::fprintf(stderr, "NAV_EXIT code=%s", value.code);
  if (status) std::fprintf(stderr, " status=%s", status);
  if (exception) std::fprintf(stderr, " exception=%s", exception);
  std::fprintf(stderr, " source=%s:%d function=%s revision=%s dirty=%s root=%s",
               relative_file(value.source.file), value.source.line, value.source.function,
               EXIT_REASON_REVISION, EXIT_REASON_DIRTY, EXIT_REASON_SOURCE_ROOT);
  unsigned count = 0;
  for (auto scope = active_context; scope && count++ < 8; scope = scope->parent) {
    std::fprintf(stderr, " caller=%s:%d caller_function=%s", relative_file(scope->source.file), scope->source.line, scope->source.function);
  }
  std::fputc('\n', stderr);
  ::funlockfile(stderr);
}

struct located_error {
  location source;
  explicit located_error(location source) noexcept : source(source) {}
  virtual ~located_error() = default;
};

template<class... Args, class Action, class Failure>
auto guard(reason value, Action action, Failure failure, location registration = location::current()) {
  using Result = std::invoke_result_t<Action&, Args...>;
  static_assert(std::is_nothrow_invocable_r_v<Result, Failure&, const char*>,
                "Callback failure handler must be noexcept and return the callback result type");
  return std::function<Result(Args...)>([value, registration, action = std::move(action), failure = std::move(failure)](Args... args) mutable -> Result {
    context registered(registration);
    try {
      return std::invoke(action, std::forward<Args>(args)...);
    } catch (const std::exception& error) {
      const auto* original = dynamic_cast<const located_error*>(&error);
      context origin(original ? original->source : value.source);
      record(value, error.what());
      return failure(error.what());
    } catch (...) {
      record(value, "unknown");
      return failure("unknown exception");
    }
  });
}

template<class Base>
class error : public Base, public located_error {
public:
  template<class... Args>
  error(reason value, Args&&... args)
  : Base(std::forward<Args>(args)...), located_error(value.source), code_(value.code),
    message_(std::string("[") + value.code + "] " + Base::what()) {}
  const char* what() const noexcept override { return message_.c_str(); }
  const std::string& reason() const noexcept { return code_; }
private:
  std::string code_, message_;
};

template<class Base, class... Args>
[[noreturn]] inline void fail(reason value, Args&&... args) {
  record(value);
  if constexpr (std::is_final_v<Base>) {
    throw Base(std::forward<Args>(args)...);
  } else {
    throw error<Base>(value, std::forward<Args>(args)...);
  }
}

template<class Action>
decltype(auto) run(reason value, Action&& action) {
  record(value);
  context scope(value.source);
  return std::forward<Action>(action)();
}

template<class Value>
Value result(reason value, Value result) {
  if constexpr (std::is_integral_v<Value>) {
    char status[32];
    std::snprintf(status, sizeof(status), "%lld", static_cast<long long>(result));
    record(value, nullptr, status);
  } else {
    record(value);
  }
  return result;
}

[[noreturn]] inline void exit_process(reason value, int status) {
  char text[32];
  std::snprintf(text, sizeof(text), "%d", status);
  record(value, nullptr, text);
  std::exit(status);
}
}  // namespace exit_reason
