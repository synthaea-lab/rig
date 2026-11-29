# JSON writers for the bash runner's run file (tools/run_results.py reads it on the host).
# Source it, do not run it. Linux guests have no JSON tool guaranteed (no jq, no python3 on
# a minimal box), so these build JSON text in bash; tests/test_runner_json.py holds them to
# what Python's json module reads back.
# shellcheck shell=bash

# json_string TEXT: TEXT as a JSON string. Control characters other than tab, CR and LF are
# dropped: an agent log line can carry a stray escape byte, which JSON does not allow raw.
json_string() {
  local s=$1
  s=${s//\\/\\\\}
  s=${s//\"/\\\"}
  s=${s//$'\t'/\\t}
  s=${s//$'\r'/\\r}
  s=${s//$'\n'/\\n}
  s=${s//[$'\x01'-$'\x08'$'\x0b'$'\x0c'$'\x0e'-$'\x1f'$'\x7f']/}
  printf '"%s"' "$s"
}

# json_lines: the non-empty lines of stdin as a JSON array of strings.
json_lines() {
  local line out="[" sep=""
  while IFS= read -r line || [ -n "$line" ]; do
    [ -n "$line" ] || continue
    out+="$sep$(json_string "$line")"
    sep=","
  done
  printf '%s]' "$out"
}

# json_file_lines FILE: the non-empty lines of FILE as a JSON array, [] when FILE is missing.
json_file_lines() {
  if [ -f "$1" ]; then json_lines < "$1"; else printf '[]'; fi
}

# json_file_text FILE: the whole of FILE as a JSON string, null when FILE is missing.
json_file_text() {
  if [ -f "$1" ]; then json_string "$(cat "$1")"; else printf 'null'; fi
}

# json_pairs: stdin's KEY=VALUE lines (build-info) as a JSON object of strings.
json_pairs() {
  local key value out="{" sep=""
  while IFS='=' read -r key value || [ -n "$key" ]; do
    [ -n "$key" ] || continue
    out+="$sep$(json_string "$key"):$(json_string "$value")"
    sep=","
  done
  printf '%s}' "$out"
}

# json_object KEY JSON [KEY JSON ...]: {"KEY":JSON,...}; each JSON is already encoded (a
# json_string, a number, an array, null).
json_object() {
  local out="{" sep=""
  while [ $# -ge 2 ]; do
    out+="$sep$(json_string "$1"):$2"
    sep=","
    shift 2
  done
  printf '%s}' "$out"
}
