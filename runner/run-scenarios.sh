#!/usr/bin/env bash
# The lab's scenario runner, run INSIDE a Linux lab guest after agent-build.sh.
#
#   bash /synthaea/rig/runner/run-scenarios.sh [options] [scenario ...]
#
# For each selected scenario: start the agent standalone on the rules checkout (plus any
# YARA file the scenario brings), wait until its sensor listens, run the scenario script,
# wait for the alerts to settle, snapshot them, stop the agent, and compare what fired with
# the scenario's `.yaml` sidecar. One agent per scenario, so no state or late alert leaks
# from one scenario into the next. Then write a Markdown report.
#
# Normally run by rig.py: `python rig.py run <machine> [scenario ...]`.
#
# Options:
#   (no names)        every `default` scenario of runner/scenarios.conf
#   <name> ...        just these (opt-in ones included)
#   --list            print the catalog with each scenario's expectations, run nothing
#   --check           validate the catalog against the scenarios directory, run nothing
#                     (works on any host with bash: `just test lab` runs it)
#   --expectations F  print `technique|min_count|tolerance` per expected detection of the
#                     sidecar F, run nothing (`python rig.py check` compares it with the
#                     PowerShell runner's parser)
#   --catalog-rows F  print each row of the runner catalog F as the runner reads it, one
#                     `name|set|root|needs|min_kernel|agent_flags|env|yara|settle|note`
#                     line, run nothing (`python rig.py check` runs it on tests/catalog/)
#   --judge SNAPSHOT SIDECAR RC
#                     print the verdict on an alerts snapshot against the sidecar, for a
#                     scenario script that exited RC, run nothing (`python rig.py check`
#                     runs it on the fixtures in tests/judge/ and on every sidecar)
#   --machine NAME    machine name for the report (default: the hostname)
#   --report NAME     the report's file name, without .md (rig.py names it: the host's
#                     local date, the machine, and -partial when scenarios were named);
#                     default <UTC stamp>-<machine>, unique per run, so a run by hand never
#                     replaces a report
#   --scenarios DIR   scenarios directory (default: $SYNTHAEA_ROOT/scenarios/scenarios)
#
# Results per scenario:
#   PASS        every expected technique fired within [min_count, min_count + tolerance],
#               nothing else fired
#   UNEXPECTED  expectations met, but other techniques fired too (listed)
#   FAIL        an expected technique fired too few or too many times
#   ERROR       the agent did not start, or the script exited non-zero
#   SKIP        a need is missing on this guest (command, LSM, kernel version)
# Follow-up alerts (FOLLOW_UPS below: the escalation record the agent adds on top of every
# detection) are listed but never judged, unless a sidecar expects them.
# Exit status (runner/lib/common.sh): 0 when nothing FAILed or ERRORed, 1 when something did
# (or --check found a problem), 2 on a usage error or when the guest is not ready to run
# (no build, no rules checkout, no passwordless sudo).
#
# Environment: SYNTHAEA_ROOT (default /synthaea), RIG_STATE (default ~/synthaea-rig: reads
# build-info from agent-build.sh, writes runs/ and reports/), SYNTHAEA_SOURCE (what the
# sources are, set by rig.py).
# No -e: a scenario's exit status is data the judge reads, not a reason to stop the run.
set -uo pipefail
# Character-aware ${var:0:n} for clip(): alert messages carry UTF-8 (arrows, dashes).
export LC_ALL=C.UTF-8

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=runner/lib/common.sh
. "$HERE/lib/common.sh"
ROOT=${SYNTHAEA_ROOT:-/synthaea}
STATE=${RIG_STATE:-$HOME/synthaea-rig}
CATALOG=$HERE/scenarios.conf
FOLLOW_UPS=" RESPONSE-ESCALATE "
SCEN_DIR=$ROOT/scenarios/scenarios
MACHINE=$(hostname | sed 's/^synthaea-//')
MODE=run
REPORT_NAME=""
NAMES=()

while [ $# -gt 0 ]; do
  case $1 in
    --list) MODE=list ;;
    --check) MODE=check ;;
    --expectations) need_values "$1" SIDECAR "${@:2:1}"; MODE=expectations; SIDECAR=$2; shift ;;
    --catalog-rows) need_values "$1" CATALOG "${@:2:1}"; MODE=catalog-rows; CATALOG=$2; shift ;;
    --judge) need_values "$1" "SNAPSHOT SIDECAR RC" "${@:2:3}"; MODE=judge; SNAPSHOT=$2; SIDECAR=$3; SCRIPT_RC=$4; shift 3 ;;
    --machine) need_values "$1" NAME "${@:2:1}"; MACHINE=$2; shift ;;
    --report) need_values "$1" NAME "${@:2:1}"; REPORT_NAME=$2; shift ;;
    --scenarios) need_values "$1" DIR "${@:2:1}"; SCEN_DIR=$2; shift ;;
    -h|--help) sed -n '2,/^set -uo/p' "$0" | sed 's/^# \{0,1\}//;/^set -uo/d'; exit 0 ;;
    -*) die_usage "unknown option $1 (see --help)" ;;
    *) NAMES+=("$1") ;;
  esac
  shift
done

clip() { local l; while IFS= read -r l; do printf '%s\n' "${l:0:$1}"; done; }   # cut -c splits UTF-8
trim() { local s=$1; s=${s#"${s%%[![:space:]]*}"}; s=${s%"${s##*[![:space:]]}"}; [ "$s" = - ] && s=""; printf '%s' "$s"; }

# --- catalog + sidecars ----------------------------------------------------------------
# The columns of a catalog row after the name, in file order (scenarios.conf documents
# them). This list is the only place that knows the order: everything else asks
# `catalog_get NAME COLUMN`.
CATALOG_COLUMNS=(set root needs min_kernel agent_flags env yara settle note)
declare -A CATALOG_CELLS   # "<name>|<column>" -> the trimmed cell, "" for `-`
ORDER=()
load_catalog() {   # $1 = a runner catalog: fills ORDER and CATALOG_CELLS
  local name col cell
  # One `cell_<column>` per column: `read` gives the last one (the note) the rest of the
  # row, `|` included.
  local "${CATALOG_COLUMNS[@]/#/cell_}"
  while IFS='|' read -r name "${CATALOG_COLUMNS[@]/#/cell_}"; do
    name=$(trim "$name")
    [ -z "$name" ] && continue
    case $name in \#*) continue ;; esac
    ORDER+=("$name")
    for col in "${CATALOG_COLUMNS[@]}"; do
      cell=cell_$col
      CATALOG_CELLS[$name|$col]=$(trim "${!cell}")
    done
  done < "$1"
}
catalog_get() {   # $1 = scenario, $2 = column: prints the cell ("" when empty or no such row)
  case " ${CATALOG_COLUMNS[*]} " in
    *" $2 "*) printf '%s' "${CATALOG_CELLS[$1|$2]:-}" ;;
    *) echo "$RIG_SCRIPT: catalog_get: no column '$2'" >&2; return 2 ;;
  esac
}
catalog_lists() { [ -n "$(catalog_get "$1" set)" ]; }   # a row with a set names the scenario
load_catalog "$CATALOG"

# Prints `technique|min_count|tolerance` per expected detection of a sidecar. The sidecars
# keep to the documented shape (synthaea-lab/scenarios README), which is all this reads.
expectations() {
  awk '
    /^expected_detections:/ { inb = 1; next }
    inb && /^[^ \t#-]/      { inb = 0 }
    inb {
      line = $0; sub(/#.*/, "", line)
      if (match(line, /technique:[ \t]*/)) {
        if (t != "") print t "|" m "|" o
        t = substr(line, RSTART + RLENGTH); gsub(/^["\047]|["\047]?[ \t]*$/, "", t); m = 1; o = 0
      } else if (match(line, /min_count:[ \t]*/)) { m = substr(line, RSTART + RLENGTH) + 0 }
      else if (match(line, /tolerance:[ \t]*/))   { o = substr(line, RSTART + RLENGTH) + 0 }
    }
    END { if (t != "") print t "|" m "|" o }' "$1"
}

expect_text() {   # one-line summary of a sidecar's expectations
  local out="" t m o
  while IFS='|' read -r t m o; do
    out+="${out:+, }$t ×$m"; [ "$o" -gt 0 ] && out+="(+$o)"
  done < <(expectations "$1")
  printf '%s' "${out:-no alert}"
}

# --- judging ---------------------------------------------------------------------------
count_alerts() {   # technique -> count, as `count technique` lines
  grep -o '"technique":"[^"]*"' "$1" 2>/dev/null | sed 's/^"technique":"//; s/"$//' | sort | uniq -c
}

# judge SNAPSHOT SIDECAR RC: the verdict on the alerts a scenario raised (SNAPSHOT, absent
# = none) against what its SIDECAR expects, for a script that exited RC. Reads only those
# two files and prints five `key=value` lines: status (PASS, UNEXPECTED, FAIL, ERROR),
# fired (count per expected technique), unexpected, follow_ups (FOLLOW_UPS not expected by
# the sidecar), detail (why it is not PASS).
judge() {
  local snapshot=$1 sidecar=$2 rc=$3
  local -A raised=() expected=()
  local count technique min_count tolerance
  local status fired="" unexpected="" follow_ups="" detail=""
  while read -r count technique; do [ -n "$technique" ] && raised[$technique]=$count; done < <(count_alerts "$snapshot")
  while IFS='|' read -r technique min_count tolerance; do
    expected[$technique]=1
    count=${raised[$technique]:-0}
    fired+="${fired:+, }$technique ×$count"
    if [ "$count" -lt "$min_count" ]; then detail+="${detail:+; }$technique fired $count×, needs ≥$min_count"
    elif [ "$count" -gt $((min_count + tolerance)) ]; then detail+="${detail:+; }$technique fired $count×, allows ≤$((min_count + tolerance))"
    fi
  done < <(expectations "$sidecar")
  for technique in $(printf '%s\n' "${!raised[@]}" | sort); do
    [ -n "${expected[$technique]:-}" ] && continue
    case $FOLLOW_UPS in
      *" $technique "*) follow_ups+="${follow_ups:+, }$technique ×${raised[$technique]}" ;;
      *) unexpected+="${unexpected:+, }$technique ×${raised[$technique]}" ;;
    esac
  done
  if [ -n "$detail" ]; then status=FAIL
  elif [ "$rc" -ne 0 ]; then status=ERROR; detail="script exited $rc"
  elif [ -n "$unexpected" ]; then status=UNEXPECTED
  else status=PASS
  fi
  [ "$status" = FAIL ] && [ "$rc" -ne 0 ] && detail+="; script exited $rc"
  printf 'status=%s\nfired=%s\nunexpected=%s\nfollow_ups=%s\ndetail=%s\n' \
    "$status" "$fired" "$unexpected" "$follow_ups" "$detail"
}

check() {
  local bad=0 n f
  [ -d "$SCEN_DIR" ] || die_env "no scenarios directory at $SCEN_DIR"
  for n in "${ORDER[@]}"; do
    [ -f "$SCEN_DIR/$n.sh" ] || { echo "catalog: $n has no $SCEN_DIR/$n.sh"; bad=1; }
    if [ -f "$SCEN_DIR/$n.yaml" ]; then
      expectations "$SCEN_DIR/$n.yaml" | grep -q . || { echo "sidecar: $n.yaml has no readable expected_detections"; bad=1; }
    else
      echo "catalog: $n has no $SCEN_DIR/$n.yaml"; bad=1
    fi
    case $(catalog_get "$n" set) in default|opt-in) ;; *) echo "catalog: $n: set must be default or opt-in"; bad=1 ;; esac
    for f in $(catalog_get "$n" yara); do [ -f "$SCEN_DIR/$f" ] || { echo "catalog: $n: no $SCEN_DIR/$f"; bad=1; }; done
  done
  for f in "$SCEN_DIR"/*.sh; do
    n=$(basename "$f" .sh)
    catalog_lists "$n" || { echo "catalog: $n.sh is not in runner/scenarios.conf (add a row, default or opt-in)"; bad=1; }
  done
  [ "$bad" = 0 ] && echo "run-scenarios: catalog OK (${#ORDER[@]} scenarios, $SCEN_DIR)"
  return "$bad"
}

if [ "$MODE" = catalog-rows ]; then
  for n in "${ORDER[@]}"; do
    row=$n
    for col in "${CATALOG_COLUMNS[@]}"; do row+="|$(catalog_get "$n" "$col")"; done
    printf '%s\n' "$row"
  done
  exit 0
fi
if [ "$MODE" = check ]; then check; exit; fi
if [ "$MODE" = expectations ]; then expectations "$SIDECAR"; exit; fi
if [ "$MODE" = judge ]; then judge "$SNAPSHOT" "$SIDECAR" "$SCRIPT_RC"; exit; fi
if [ "$MODE" = list ]; then
  printf '%-24s %-8s %s\n' SCENARIO SET EXPECTED
  for n in "${ORDER[@]}"; do
    printf '%-24s %-8s %s\n' "$n" "$(catalog_get "$n" set)" "$(expect_text "$SCEN_DIR/$n.yaml")"
  done
  exit 0
fi

# --- preflight -------------------------------------------------------------------------
check >/dev/null || { check; die "fix the catalog first"; }
[ -f "$STATE/build-info" ] || die_env "no $STATE/build-info: build first (python rig.py build <machine>)"
AGENT=$(sed -n 's/^agent_bin=//p' "$STATE/build-info")
[ -x "$AGENT" ] || die_env "agent binary $AGENT missing: build first (python rig.py build <machine>)"
[ -f /etc/synthaea/agent.toml ] || die_env "/etc/synthaea/agent.toml missing (agent-build.sh installs it)"
[ -d "$ROOT/rules/sigma" ] || die_env "$ROOT/rules missing: the run uses the rules checkout as content"
sudo -n true 2>/dev/null || die_env "needs passwordless sudo (the lab boxes have it)"
# The agent's local control socket lives here; without it every run logs an IPC warning.
sudo install -d -m 0755 /run/synthaea

if [ ${#NAMES[@]} -eq 0 ]; then
  for n in "${ORDER[@]}"; do [ "$(catalog_get "$n" set)" = default ] && NAMES+=("$n"); done
fi
for n in "${NAMES[@]}"; do catalog_lists "$n" || die_usage "unknown scenario '$n' (--list shows them)"; done

STAMP=$(date -u +%Y%m%dT%H%M%SZ)
STARTED=$(date -u '+%F %H:%M')
REPORT_NAME=${REPORT_NAME:-$STAMP-$MACHINE}
RUN=$STATE/runs/$STAMP
mkdir -p "$RUN" "$STATE/reports"
KERNEL=$(uname -r)
# Whoever runs this (a lab user over ssh) must not trip detections meant for attackers;
# the agent's own sockets and our sudo calls are part of the measured noise, reported as is.

kernel_ge() { [ "$(printf '%s\n%s\n' "$2" "${1%%-*}" | sort -V | head -n1)" = "$2" ]; }

missing_need() {   # prints the first unmet need of a scenario, if any
  local n=$1 need alt ok min_kernel
  for need in $(catalog_get "$n" needs); do
    case $need in
      lsm:*) grep -qw "${need#lsm:}" /sys/kernel/security/lsm 2>/dev/null || { echo "LSM ${need#lsm:} not active (lsm=$(cat /sys/kernel/security/lsm 2>/dev/null))"; return; } ;;
      *) ok=0; for alt in ${need//\// }; do command -v "$alt" >/dev/null 2>&1 && ok=1; done
         [ "$ok" = 1 ] || { echo "command ${need//\// or } not installed"; return; } ;;
    esac
  done
  min_kernel=$(catalog_get "$n" min_kernel)
  if [ -n "$min_kernel" ] && ! kernel_ge "$KERNEL" "$min_kernel"; then
    echo "kernel $KERNEL < $min_kernel"
  fi
}

# The agent runs as root under sudo: the guest user can neither `kill -0` it nor sudo, so
# liveness is read from /proc and every signal goes through sudo, with a bounded wait.
alive() { [ -d "/proc/$1" ]; }
stop_agent() {   # $1 = sudo's pid, $2 = the agent's pid
  sudo kill -INT "$2" 2>/dev/null
  for _ in $(seq 1 15); do alive "$1" || break; sleep 1; done
  alive "$1" && sudo kill -KILL "$2" "$1" 2>/dev/null
  wait "$1" 2>/dev/null
}

# --- eBPF verifier summary -------------------------------------------------------------
echo "== agent status"
sudo "$AGENT" status 2>&1 | sed 's/\x1b\[[0-9;]*m//g' > "$RUN/status.txt"
PROG_OK=$(grep -c 'accepted by the verifier' "$RUN/status.txt")
CHECK_BAD=$(grep -E '^\[[A-Z]+\]' "$RUN/status.txt" | grep -vc '^\[OK\]')
echo "   $PROG_OK programs accepted by the verifier, $CHECK_BAD check(s) not OK"

# --- one scenario ----------------------------------------------------------------------
declare -A R_STATUS R_FIRED R_UNEXP R_FOLLOW R_TIME R_DETAIL
# The running agent's two pids, set by start_agent: sudo's (the job to wait for) and the agent's
# (the process to signal, its child).
AGENT_SUDO_PID="" AGENT_PID=""

record_result() {   # $1 = scenario, then status, detail, seconds, fired, unexpected, follow-ups
  local n=$1
  R_STATUS[$n]=$2; R_DETAIL[$n]=$3; R_TIME[$n]=$4; R_FIRED[$n]=$5; R_UNEXP[$n]=$6; R_FOLLOW[$n]=$7
}

seconds_since() { echo $(( $(date +%s) - $1 )); }

# The content the agent loads: the rules checkout, plus the scenario's own YARA file(s).
stage_content() {   # $1 = scenario, $2 = its run directory
  local n=$1 W=$2 f
  cp -r "$ROOT/rules/sigma" "$ROOT/rules/yara" "$W/content/rules/" 2>/dev/null
  mkdir -p "$W/content/rules/yara"
  for f in $(catalog_get "$n" yara); do cp "$SCEN_DIR/$f" "$W/content/rules/yara/"; done
  chmod -R a+rX "$W"
}

# Starts the agent on the staged content and waits up to 90 s for its sensor to listen. Sets
# AGENT_SUDO_PID and AGENT_PID; when the sensor never listens, stops the agent and returns 1.
start_agent() {   # $1 = scenario, $2 = its run directory
  local n=$1 W=$2 flags
  flags=$(catalog_get "$n" agent_flags)
  # SC2086: the flags are word-split on purpose (the catalog's agent_flags column).
  # SC2024: the log is opened by the runner, not root, on purpose: it stays the user's file,
  # and $! must stay sudo's pid (a `| sudo tee` would make it tee's).
  # shellcheck disable=SC2086,SC2024
  sudo env RUST_LOG=info "$AGENT" run --standalone --content-dir "$W/content" \
    --alerts "$W/alerts.ndjson" --events "$W/events.jsonl" $flags > "$W/agent.log" 2>&1 &
  AGENT_SUDO_PID=$!
  for _ in $(seq 1 90); do
    grep -q 'sensor-linux: listening' "$W/agent.log" 2>/dev/null && break
    alive "$AGENT_SUDO_PID" || break
    sleep 1
  done
  AGENT_PID=$(pgrep -P "$AGENT_SUDO_PID" | head -n1)
  AGENT_PID=${AGENT_PID:-$AGENT_SUDO_PID}
  if ! grep -q 'sensor-linux: listening' "$W/agent.log"; then
    stop_agent "$AGENT_SUDO_PID" "$AGENT_PID"
    return 1
  fi
}

# Runs the scenario script, as root when the catalog says so, for at most 300 s. Its exit status
# is this function's: the judge reads it as data.
run_script() {   # $1 = scenario, $2 = its run directory
  local n=$1 W=$2 script_env
  local envs=(EVENTS="$W/events.jsonl" ALERTS="$W/alerts.ndjson" AGENT_PID="$AGENT_PID")
  script_env=$(catalog_get "$n" env)
  # shellcheck disable=SC2206
  envs+=($script_env)
  if [ "$(catalog_get "$n" root)" = yes ]; then
    (cd "$W" && timeout 300 sudo env "${envs[@]}" bash "$SCEN_DIR/$n.sh") > "$W/scenario.log" 2>&1
  else
    (cd "$W" && timeout 300 env "${envs[@]}" bash "$SCEN_DIR/$n.sh") > "$W/scenario.log" 2>&1
  fi
}

# The catalog's settle delay, then until the alert file has been quiet for 2 s (max 20 s).
wait_alerts_quiet() {   # $1 = scenario, $2 = the alert file
  local settle last=-1 quiet=0 size
  settle=$(catalog_get "$1" settle)
  sleep "${settle:-3}"
  for _ in $(seq 1 20); do
    size=$(stat -c %s "$2" 2>/dev/null || echo 0)
    if [ "$size" = "$last" ]; then quiet=$((quiet + 1)); [ "$quiet" -ge 2 ] && break; else quiet=0; fi
    last=$size; sleep 1
  done
}

# Judges the alert snapshot against the sidecar and records the verdict. The verdict stays in the
# run directory with the rest of the raw material.
record_verdict() {   # $1 = scenario, $2 = its run directory, $3 = the script's exit status, $4 = seconds
  local n=$1 W=$2 rc=$3 key value status="" fired="" unexp="" follow="" fail=""
  judge "$W/alerts.snapshot.ndjson" "$SCEN_DIR/$n.yaml" "$rc" > "$W/verdict"
  while IFS='=' read -r key value; do
    case $key in
      status) status=$value ;;
      fired) fired=$value ;;
      unexpected) unexp=$value ;;
      follow_ups) follow=$value ;;
      detail) fail=$value ;;
    esac
  done < "$W/verdict"
  [ "$rc" -ne 0 ] && fail+=$(scenario_failure_lines "$W/scenario.log")
  record_result "$n" "$status" "$fail" "$4" "$fired" "$unexp" "$follow"
  echo "   $status  fired: ${fired:-none}${unexp:+  | unexpected: $unexp}${fail:+  | ${fail%%$'\n'*}}"
}

# A scenario that checks its own side says why it failed: its first FAIL/ERROR lines, as an
# indented block to append to the detail (nothing when there are none).
scenario_failure_lines() {   # $1 = the scenario's log
  local why
  why=$(grep -iE '(^|[[:space:]])(FAIL|ERROR)' "$1" | head -n 5 | sed 's/^[[:space:]]*//')
  [ -n "$why" ] && printf '\n\nScenario output:\n\n%s' "$(printf '%s\n' "$why" | sed 's/^/    /')"
}

run_one() {
  local n=$1 W=$RUN/$1 reason start rc
  mkdir -p "$W/content/rules"
  reason=$(missing_need "$n")
  if [ -n "$reason" ]; then
    record_result "$n" SKIP "$reason" 0 "" "" ""
    echo "   SKIP: $reason"; return
  fi
  stage_content "$n" "$W"
  start=$(date +%s)
  if ! start_agent "$n" "$W"; then
    record_result "$n" ERROR "agent did not start (see $W/agent.log)" "$(seconds_since "$start")" "" "" ""
    echo "   ERROR: agent did not start"; return
  fi
  sleep 1
  run_script "$n" "$W"
  rc=$?
  wait_alerts_quiet "$n" "$W/alerts.ndjson"
  # Snapshot BEFORE stopping: the stop signal itself is a T1562.001 against the agent.
  cp "$W/alerts.ndjson" "$W/alerts.snapshot.ndjson" 2>/dev/null || : > "$W/alerts.snapshot.ndjson"
  stop_agent "$AGENT_SUDO_PID" "$AGENT_PID"
  record_verdict "$n" "$W" "$rc" "$(seconds_since "$start")"
}

T0=$(date +%s)
for n in "${NAMES[@]}"; do
  echo "== $n"
  run_one "$n"
done
TOTAL=$(( $(date +%s) - T0 ))

# --- report ----------------------------------------------------------------------------
# The guest's, not the host's: there is nothing for shellcheck to follow.
# shellcheck source=/dev/null
. /etc/os-release
REPORT=$STATE/reports/$REPORT_NAME.md
info() { sed -n "s/^$1=//p" "$STATE/build-info"; }
fmt_time() { printf '%dm%02ds' $(($1 / 60)) $(($1 % 60)); }
declare -A TALLY=()
for n in "${NAMES[@]}"; do TALLY[${R_STATUS[$n]}]=$(( ${TALLY[${R_STATUS[$n]}]:-0} + 1 )); done
summary=""
for s in PASS UNEXPECTED FAIL ERROR SKIP; do [ -n "${TALLY[$s]:-}" ] && summary+="${summary:+ · }$s ${TALLY[$s]}"; done
glibc=$(getconf GNU_LIBC_VERSION 2>/dev/null || echo "musl")
lsms=$(cat /sys/kernel/security/lsm 2>/dev/null || echo "?")
# ort-compat (or a hand-made equivalent) pins a next release for the C/C++ runtime and drags
# base-files along, so os-release then names the next release: say so, the kernel is the row.
compat=$(sed -n 's/^Pin: release n=//p' /etc/apt/preferences.d/* 2>/dev/null | sort -u | tr '\n' ' ')
distro="${PRETTY_NAME:-?}"
[ -n "$compat" ] && distro+=" (C/C++ runtime partially upgraded from ${compat% } by ort-compat; os-release follows base-files)"
cell() { local s=${1:-—}; s=${s//|/\\|}; printf '%s' "$s"; }

{
  echo "# Lab run: $REPORT_NAME"
  echo
  echo "| | |"
  echo "| --- | --- |"
  echo "| Machine | \`$MACHINE\` ($(hostname)), $distro |"
  echo "| Kernel | \`$KERNEL\` ($(uname -m)), LSMs \`$lsms\`, $glibc |"
  echo "| Agent build | \`$(info agent_bin)\`, $(info profile), ONNX Runtime $(info ort), offline=$(info offline), built $(info built_at) in $(fmt_time "$(info build_seconds)") with $(info rustc) |"
  echo "| Sources at build | $(cell "$(info source)") |"
  echo "| Sources at run | $(cell "${SYNTHAEA_SOURCE:-unknown}") |"
  echo "| eBPF verifier | $PROG_OK programs accepted; $CHECK_BAD status check(s) not OK |"
  echo "| Run | started $STARTED UTC, ${#NAMES[@]} scenarios in $(fmt_time "$TOTAL"), one standalone agent per scenario, content = \`rules/\` |"
  echo
  echo "**$summary**"
  echo
  echo "| Scenario | Result | Expected (sidecar) | Fired | Unexpected | Time |"
  echo "| --- | --- | --- | --- | --- | --- |"
  for n in "${NAMES[@]}"; do
    echo "| \`$n\` | ${R_STATUS[$n]} | $(cell "$(expect_text "$SCEN_DIR/$n.yaml")") | $(cell "${R_FIRED[$n]}") | $(cell "${R_UNEXP[$n]}") | ${R_TIME[$n]}s |"
  done
  echo
  echo "## Details"
  for n in "${NAMES[@]}"; do
    echo
    echo "### \`$n\`: ${R_STATUS[$n]}"
    [ -n "${R_DETAIL[$n]}" ] && echo && echo "${R_DETAIL[$n]}"
    [ -n "${R_FOLLOW[$n]}" ] && echo && echo "Follow-up alerts (not judged): ${R_FOLLOW[$n]}"
    note=$(catalog_get "$n" note)
    [ -n "$note" ] && echo && echo "Runner note: $note"
    if [ -s "$RUN/$n/alerts.snapshot.ndjson" ]; then
      echo
      echo '```'
      sed 's/.*"technique":"\([^"]*\)","message":"\(.*\)"}$/\1  \2/' "$RUN/$n/alerts.snapshot.ndjson" | clip 220
      echo '```'
    fi
  done
  echo
  echo "## eBPF verifier (\`agent status\`)"
  echo
  echo '```'
  grep -E '^\[' "$RUN/status.txt" | grep -v 'accepted by the verifier'
  echo "... $PROG_OK programs accepted by the verifier"
  grep -E '^\[' "$RUN/status.txt" | grep -v '^\[OK\]' || true
  echo '```'
  echo
  echo "## Agent warnings"
  echo
  echo "Distinct WARN/ERROR lines the agent logged across the run (timestamps stripped):"
  echo
  echo '```'
  cat "$RUN"/*/agent.log 2>/dev/null | sed 's/\x1b\[[0-9;]*m//g' | grep -E '^\S+Z +(WARN|ERROR)' \
    | sed -E 's/^\S+Z +//; s/pid=[0-9]+/pid=N/g' | clip 200 | sort | uniq -c | sort -rn | head -20
  echo '```'
  echo
  echo "Raw material (agent.log, scenario.log, alerts, events per scenario): \`$RUN\` in the guest."
} > "$REPORT"

echo
echo "== $summary in $(fmt_time "$TOTAL")"
echo "REPORT: $REPORT"
# The exit status: 1 when a scenario FAILed or ERRORed.
[ -z "${TALLY[FAIL]:-}" ] && [ -z "${TALLY[ERROR]:-}" ]
