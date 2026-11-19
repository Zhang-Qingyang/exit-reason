# SDK shell boundary. Diagnostic failure never changes the requested status.
reason_emit() {
  local file="${BASH_SOURCE[2]:-${BASH_SOURCE[1]}}" function="${FUNCNAME[2]:-main}"
  local line="${BASH_LINENO[1]:-${BASH_LINENO[0]}}" escaped
  escaped="${file//\\/\\\\}"
  escaped="${escaped//\"/\\\"}"
  escaped="${escaped//$'\n'/\\n}"
  escaped="${escaped//$'\r'/\\r}"
  escaped="${escaped//$'\t'/\\t}"
  printf 'NAV_EXIT {"schema_version":1,"code":"%s","status":"%s","component":"shell","pid":%d,"source":{"file":"%s","line":%d,"function":"%s"}}\n' "$1" "$2" "$$" "$escaped" "$line" "$function" >&2
  python3 -m exit_reason emit --catalog "$EXIT_REASON_CATALOG" \
    --directory "${NAV_EXIT_DIR:-${EXIT_REASON_DIR}}" --component shell --code "$1" \
    --source-file "$file" --source-line "$line" --source-function "$function" >/dev/null 2>&1 || :
}
reason_exit() {
  reason_emit "$1" "$2"
  exit "$2"
}
reason_status() {
  reason_emit "$1" "$2"
  printf '%s\n' "$2"
}
