# Capture the source checkout once at configuration time, including source archives.
execute_process(COMMAND "${Python3_EXECUTABLE}" -c
  "import json,sys; from exit_reason.source import project_info; print(json.dumps(project_info(sys.argv[1])))"
  "${CMAKE_CURRENT_SOURCE_DIR}"
  OUTPUT_VARIABLE _exit_reason_build OUTPUT_STRIP_TRAILING_WHITESPACE
  COMMAND_ERROR_IS_FATAL ANY)
string(JSON _exit_reason_revision GET "${_exit_reason_build}" revision)
string(JSON _exit_reason_root GET "${_exit_reason_build}" root)
string(JSON _exit_reason_dirty GET "${_exit_reason_build}" dirty)
add_compile_definitions(EXIT_REASON_REVISION="${_exit_reason_revision}"
  EXIT_REASON_SOURCE_ROOT="${_exit_reason_root}" EXIT_REASON_DIRTY="${_exit_reason_dirty}")
