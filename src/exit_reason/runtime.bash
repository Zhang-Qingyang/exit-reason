# SDK shell boundary. Diagnostic failure never changes the requested status.
reason_emit() {
  printf 'NAV_EXIT {"schema_version":1,"code":"%s","status":"%s","component":"shell","pid":%d}\n' "$1" "$2" "$$" >&2
  python3 -m exit_reason emit --catalog "$EXIT_REASON_CATALOG" \
    --directory "${NAV_EXIT_DIR:-${EXIT_REASON_DIR}}" --component shell --code "$1" >/dev/null 2>&1 || :
}
reason_exit() {
  reason_emit "$1" "$2"
  exit "$2"
}
reason_status() {
  reason_emit "$1" "$2"
  printf '%s\n' "$2"
}
