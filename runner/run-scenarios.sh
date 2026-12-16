#!/usr/bin/env bash
# The lab's scenario runner, run INSIDE a Linux lab guest after agent-build.sh.
#
#   bash /synthaea/rig/runner/run-scenarios.sh [options] [scenario ...]
#
# For each selected scenario: start the agent on the rules checkout (plus any
# YARA file the scenario brings), wait until its sensor listens, run the scenario script,
# wait for the alerts to settle, snapshot them, and stop the agent. One agent per scenario,
# so no state or late alert leaks from one scenario into the next. The runner collects and
# does not judge: it writes what it saw to the run file runs/<stamp>/run.json and prints
# `RESULTS: <path>`; the judge on the host (tools/judge.py) gives the verdicts and writes the
# report (docs/scenario-runs.md, "Run file").
#
# Normally run by rig.py: `python rig.py run <machine> [scenario ...]`. Run by hand, render
# the run file with `python3 rig.py judge <run.json>` (in the guest, or on the host after
# copying the file).
#
# Options:
#   (no names)        every `default` scenario of runner/scenarios.conf (not `opt-in`/`gap`/`benign`)
#   <name> ...        just these (opt-in, gap and benign ones included)
#   --list            print the catalog with each scenario's expectations, run nothing
#   --check           validate the catalog against the scenarios directory, run nothing
#                     (works on any host with bash: `just test lab` runs it)
#   --expectations F  print `technique|min_count|tolerance` per expected detection of the
#                     sidecar F, run nothing (`python rig.py check` compares it with the
#                     judge's parser)
#   --catalog-rows F  print each row of the runner catalog F as the runner reads it, one
#                     `name|set|root|needs|min_kernel|agent_flags|env|yara|settle|note`
#                     line, run nothing (`python rig.py check` runs it on tests/catalog/)
#   --machine NAME    machine name for the report (default: the hostname)
#   --report NAME     the report's name, recorded in the run file (rig.py names it: the
#                     host's local date, the machine, and -partial when scenarios were
#                     named); default <UTC stamp>-<machine>, unique per run
#   --scenarios DIR   scenarios directory (default: $SYNTHAEA_ROOT/scenarios/scenarios); the
#                     Linux scenarios are read from its `linux/` platform subfolder
#   --console URL DIR connect each scenario's agent to the lab console at URL, with the CA,
#                     client certificate and key in DIR (ca.crt, client.crt, client.key):
#                     its detections reach the console as they fire (rig.py run --console,
#                     docs/lab-console.md). Without it the agent runs standalone.
#
# Per scenario the run file records the outcome (ran, skipped with the unmet need, or the
# agent did not start), the script's exit status, the alert snapshot, the sidecar, the
# catalog note and the script's own FAIL/ERROR lines; per run, the guest's facts, the
# build-info, `agent status` and the agents' WARN/ERROR lines.
# Exit status (runner/lib/common.sh): 0 when every selected scenario was collected (whatever
# its verdict will be), 1 when the catalog check found a problem, 2 on a usage error or when the guest
# is not ready to run (no build, no rules checkout, no passwordless sudo).
#
# Environment: SYNTHAEA_ROOT (default /synthaea), RIG_STATE (default ~/synthaea-rig: reads
# build-info from agent-build.sh, writes runs/), SYNTHAEA_SOURCE (what the sources are, set
# by rig.py).
# No -e: a scenario's exit status is data the judge reads, not a reason to stop the run.
set -uo pipefail
# The UTF-8 in alert messages and logs (arrows, dashes) passes through as characters.
export LC_ALL=C.UTF-8

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=runner/lib/common.sh
. "$HERE/lib/common.sh"
# shellcheck source=runner/lib/json.sh
. "$HERE/lib/json.sh"
ROOT=${SYNTHAEA_ROOT:-/synthaea}
STATE=${RIG_STATE:-$HOME/synthaea-rig}
CATALOG=$HERE/scenarios.conf
SCEN_DIR=$ROOT/scenarios/scenarios
# This runner handles Linux scenarios; they live in the scenarios directory's `linux/` platform
# subfolder (the Windows runner reads `windows/`). PLATFORM_DIR, set once SCEN_DIR is final, is
# where every scenario script, sidecar and YARA file is looked up.
PLATFORM=linux
MACHINE=$(hostname | sed 's/^synthaea-//')
MODE=run
REPORT_NAME=""
CONSOLE_URL=""
CONSOLE_CERTS=""
NAMES=()

while [ $# -gt 0 ]; do
  case $1 in
    --list) MODE=list ;;
    --check) MODE=check ;;
    --expectations) need_values "$1" SIDECAR "${@:2:1}"; MODE=expectations; SIDECAR=$2; shift ;;
    --catalog-rows) need_values "$1" CATALOG "${@:2:1}"; MODE=catalog-rows; CATALOG=$2; shift ;;
    --machine) need_values "$1" NAME "${@:2:1}"; MACHINE=$2; shift ;;
    --report) need_values "$1" NAME "${@:2:1}"; REPORT_NAME=$2; shift ;;
    --scenarios) need_values "$1" DIR "${@:2:1}"; SCEN_DIR=$2; shift ;;
    --console) need_values "$1" "URL DIR" "${@:2:2}"; CONSOLE_URL=$2; CONSOLE_CERTS=$3; shift 2 ;;
    -h|--help) sed -n '2,/^set -uo/p' "$0" | sed 's/^# \{0,1\}//;/^set -uo/d'; exit 0 ;;
    -*) die_usage "unknown option $1 (see --help)" ;;
    *) NAMES+=("$1") ;;
  esac
  shift
done
# SCEN_DIR is final now (--scenarios may have changed it): the Linux scenarios are under its
# `linux/` subfolder.
PLATFORM_DIR=$SCEN_DIR/$PLATFORM

strip_colors() { sed 's/\x1b\[[0-9;]*m//g'; }   # the agent colors its log and status lines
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
# This must read a sidecar as the host judge does (tools/judge.py sidecar_expectations),
# which `python rig.py check` holds it to; tests/sidecars/ pins the shapes they agree on.
expectations() {
  awk '
    { sub(/\r$/, "") }   # a CRLF sidecar: a trailing CR is a line ending, not data (as the judge drops it)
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

check() {
  local bad=0 n f scenario_set
  [ -d "$PLATFORM_DIR" ] || die_env "no scenarios directory at $PLATFORM_DIR"
  for n in "${ORDER[@]}"; do
    scenario_set=$(catalog_get "$n" set)
    [ -f "$PLATFORM_DIR/$n.sh" ] || { echo "catalog: $n has no $PLATFORM_DIR/$n.sh"; bad=1; }
    if [ ! -f "$PLATFORM_DIR/$n.yaml" ]; then
      echo "catalog: $n has no $PLATFORM_DIR/$n.yaml"; bad=1
    elif [ "$scenario_set" = benign ]; then
      # A benign scenario exercises ordinary activity and must raise nothing, so its sidecar
      # names no detection: any alert then shows up as `unexpected`, a false-positive finding.
      expectations "$PLATFORM_DIR/$n.yaml" | grep -q . && { echo "sidecar: $n.yaml is benign and must name no detection (expected_detections must be empty)"; bad=1; }
    else
      expectations "$PLATFORM_DIR/$n.yaml" | grep -q . || { echo "sidecar: $n.yaml has no readable expected_detections"; bad=1; }
    fi
    case $scenario_set in default|opt-in|gap|benign) ;; *) echo "catalog: $n: set must be default, opt-in, gap or benign"; bad=1 ;; esac
    for f in $(catalog_get "$n" yara); do [ -f "$PLATFORM_DIR/$f" ] || { echo "catalog: $n: no $PLATFORM_DIR/$f"; bad=1; }; done
  done
  for f in "$PLATFORM_DIR"/*.sh; do
    n=$(basename "$f" .sh)
    catalog_lists "$n" || { echo "catalog: $n.sh is not in runner/scenarios.conf (add a row, default, opt-in, gap or benign)"; bad=1; }
  done
  [ "$bad" = 0 ] && echo "run-scenarios: catalog OK (${#ORDER[@]} scenarios, $PLATFORM_DIR)"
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
if [ "$MODE" = list ]; then
  printf '%-24s %-8s %s\n' SCENARIO SET EXPECTED
  for n in "${ORDER[@]}"; do
    printf '%-24s %-8s %s\n' "$n" "$(catalog_get "$n" set)" "$(expect_text "$PLATFORM_DIR/$n.yaml")"
  done
  exit 0
fi

# --- ML models -------------------------------------------------------------------------
# Copies each model family of the ml checkout into the agent's model root, ml/registry under
# the state directory of its config, replacing what an earlier run or a hand copy left there.
# Without the checkout nothing is touched and the agent reports the scorer unavailable.
stage_models() {
  local src=$ROOT/ml/registry state dest family
  if [ ! -d "$src" ]; then echo "== no $src: no ML models staged"; return; fi
  state=$(sed -n 's/^state_dir[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' /etc/synthaea/agent.toml)
  dest=${state:-/var/lib/synthaea}/ml/registry
  sudo install -d -m 0755 "$dest" || die_env "cannot create $dest"
  for family in "$src"/*/; do
    family=${family%/}
    sudo rm -rf "${dest:?}/${family##*/}"
    sudo cp -r "$family" "$dest/" || die_env "cannot copy $family to $dest"
  done
  sudo chmod -R a+rX "$dest"
  echo "== ML models staged in $dest"
}

# --- preflight -------------------------------------------------------------------------
check >/dev/null || { check; die "fix the catalog first"; }
[ -f "$STATE/build-info" ] || die_env "no $STATE/build-info: build first (python rig.py build <machine>)"
AGENT=$(sed -n 's/^agent_bin=//p' "$STATE/build-info")
[ -x "$AGENT" ] || die_env "agent binary $AGENT missing: build first (python rig.py build <machine>)"
CLI=$(sed -n 's/^cli_bin=//p' "$STATE/build-info")
[ -f /etc/synthaea/agent.toml ] || die_env "/etc/synthaea/agent.toml missing (agent-build.sh installs it)"
[ -d "$ROOT/rules/sigma" ] || die_env "$ROOT/rules missing: the run uses the rules checkout as content"
sudo -n true 2>/dev/null || die_env "needs passwordless sudo (the lab boxes have it)"
# The agent's local control socket lives here; without it every run logs an IPC warning.
sudo install -d -m 0755 /run/synthaea
stage_models

if [ ${#NAMES[@]} -eq 0 ]; then
  for n in "${ORDER[@]}"; do [ "$(catalog_get "$n" set)" = default ] && NAMES+=("$n"); done
fi
for n in "${NAMES[@]}"; do catalog_lists "$n" || die_usage "unknown scenario '$n' (--list shows them)"; done

STAMP=$(date -u +%Y%m%dT%H%M%SZ)
STARTED=$(date -u '+%F %H:%M')
REPORT_NAME=${REPORT_NAME:-$STAMP-$MACHINE}
RUN=$STATE/runs/$STAMP
mkdir -p "$RUN"
KERNEL=$(uname -r)
# Whoever runs this (a lab user over ssh) must not trip detections meant for attackers;
# the agent's own sockets and our sudo calls are part of the measured noise, reported as is.

kernel_ge() { [ "$(printf '%s\n%s\n' "$2" "${1%%-*}" | sort -V | head -n1)" = "$2" ]; }

missing_need() {   # prints the first unmet need of a scenario, if any
  local n=$1 need alt ok min_kernel
  for need in $(catalog_get "$n" needs); do
    case $need in
      lsm:*) grep -qw "${need#lsm:}" /sys/kernel/security/lsm 2>/dev/null || { echo "LSM ${need#lsm:} not active (lsm=$(cat /sys/kernel/security/lsm 2>/dev/null))"; return; } ;;
      unit:*) systemctl is-active --quiet "${need#unit:}" 2>/dev/null || { echo "systemd unit ${need#unit:} not active"; return; } ;;
      *) ok=0; for alt in ${need//\// }; do
           # sbin is not on every guest user's PATH (Debian under vagrant): capsh, setcap and
           # the firewall tools live there.
           if { command -v "$alt" >/dev/null 2>&1 || [ -x "/usr/sbin/$alt" ] || [ -x "/sbin/$alt" ]; }; then ok=1; fi
         done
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

# --- agent status (the report's eBPF verifier summary) ----------------------------------
echo "== agent status"
sudo "$AGENT" status 2>&1 | strip_colors > "$RUN/status.txt"
echo "   saved to $RUN/status.txt"

# --- one scenario ----------------------------------------------------------------------
# The running agent's two pids, set by start_agent: sudo's (the job to wait for) and the agent's
# (the process to signal, its child or grandchild).
AGENT_SUDO_PID="" AGENT_PID=""

seconds_since() { echo $(( $(date +%s) - $1 )); }

# The content the agent loads: the rules checkout, plus the scenario's own YARA file(s). The IOC
# feeds sit at content/ioc, a sibling of content/rules, because the intel engine reads them there.
stage_content() {   # $1 = scenario, $2 = its run directory
  local n=$1 W=$2 f
  cp -r "$ROOT/rules/sigma" "$ROOT/rules/yara" "$W/content/rules/" 2>/dev/null
  mkdir -p "$W/content/rules/yara"
  for f in $(catalog_get "$n" yara); do cp "$PLATFORM_DIR/$f" "$W/content/rules/yara/"; done
  [ -d "$ROOT/rules/ioc" ] && cp -r "$ROOT/rules/ioc" "$W/content/ioc"
  chmod -R a+rX "$W"
}

# Self-enrol against the lab console: generate this host's keypair, send a CSR with the one-time
# token, and write the issued certificate to $CONSOLE_CERTS/client.{crt,key} — the production
# bootstrap path (`cli enroll`), proven end to end, instead of a certificate pre-placed on the host.
# A no-op when there is no console; runs once (skipped when the certificate already exists).
enroll_agent() {
  [ -z "$CONSOLE_URL" ] && return
  [ -f "$CONSOLE_CERTS/client.crt" ] && return
  [ -x "$CLI" ] || die_env "cli binary $CLI missing: rebuild (python rig.py build $MACHINE)"
  [ -f "$CONSOLE_CERTS/token" ] || die_env "no enrolment token at $CONSOLE_CERTS/token (rig.py uploads it)"
  local toml=$CONSOLE_CERTS/enroll-agent.toml
  # cli enroll reads control_plane_url, ca_cert and the certificate/key output paths from a config.
  # Every path is absolute (config::load requires it); the log/state/ipc paths are unused by enroll
  # but must parse, so they point inside the certs directory.
  cat > "$toml" <<TOML
schema_version = 1
[server]
control_plane_url = "$CONSOLE_URL"
mtls_cert = "$CONSOLE_CERTS/client.crt"
mtls_key = "$CONSOLE_CERTS/client.key"
ca_cert = "$CONSOLE_CERTS/ca.crt"
mtls_passphrase = "envvar:SYNTHAEA_MTLS_PASSPHRASE"
[log]
dir = "$CONSOLE_CERTS/log"
level = "info"
max_mb = 64
[storage]
state_dir = "$CONSOLE_CERTS/state"
spool_max_mb = 64
[ipc]
endpoint = "$CONSOLE_CERTS/agent.sock"
[resources]
worker_threads = 0
max_reconnect_backoff_ms = 60000
TOML
  echo "== enrolling against the lab console ($CONSOLE_URL)"
  "$CLI" --config "$toml" enroll --token "$(cat "$CONSOLE_CERTS/token")" --hostname "$MACHINE" \
    > "$RUN/enroll.log" 2>&1 || { strip_colors < "$RUN/enroll.log"; die "cli enroll failed (see $RUN/enroll.log)"; }
  strip_colors < "$RUN/enroll.log"
}

# How the agent reaches a control plane: standalone (none), or the lab console with this
# machine's client certificate, so its detections upload as they fire. Sets CONTROL_PLANE.
control_plane_flags() {
  CONTROL_PLANE=(--standalone)
  [ -z "$CONSOLE_URL" ] && return
  CONTROL_PLANE=(--server "$CONSOLE_URL" --ca-cert "$CONSOLE_CERTS/ca.crt"
    --cert "$CONSOLE_CERTS/client.crt" --key "$CONSOLE_CERTS/client.key")
}

# Starts the agent on the staged content and waits up to 90 s for its sensor to listen. Sets
# AGENT_SUDO_PID and AGENT_PID; when the sensor never listens, stops the agent and returns 1.
start_agent() {   # $1 = scenario, $2 = its run directory
  local n=$1 W=$2 flags
  flags=$(catalog_get "$n" agent_flags)
  control_plane_flags
  # SC2086: the flags are word-split on purpose (the catalog's agent_flags column).
  # SC2024: the log is opened by the runner, not root, on purpose: it stays the user's file,
  # and $! must stay sudo's pid (a `| sudo tee` would make it tee's).
  # shellcheck disable=SC2086,SC2024
  sudo env RUST_LOG=info "$AGENT" run "${CONTROL_PLANE[@]}" --content-dir "$W/content" \
    --alerts "$W/alerts.ndjson" --events "$W/events.jsonl" $flags > "$W/agent.log" 2>&1 &
  AGENT_SUDO_PID=$!
  for _ in $(seq 1 90); do
    grep -q 'sensor-linux: listening' "$W/agent.log" 2>/dev/null && break
    alive "$AGENT_SUDO_PID" || break
    sleep 1
  done
  AGENT_PID=$(pgrep -P "$AGENT_SUDO_PID" | head -n1)
  # From a terminal, sudo's `use_pty` puts a second sudo (its monitor) between the two:
  # go down to the agent, or a scenario would signal sudo instead.
  while [ -n "$AGENT_PID" ] && [ "$(cat "/proc/$AGENT_PID/comm" 2>/dev/null)" = sudo ]; do
    AGENT_PID=$(pgrep -P "$AGENT_PID" | head -n1)
  done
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
    (cd "$W" && timeout 300 sudo env "${envs[@]}" bash "$PLATFORM_DIR/$n.sh") > "$W/scenario.log" 2>&1
  else
    (cd "$W" && timeout 300 env "${envs[@]}" bash "$PLATFORM_DIR/$n.sh") > "$W/scenario.log" 2>&1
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

# Records what the runner saw of one scenario in its result.json, which the run file gathers.
# The judge on the host reads it with the sidecar and the alerts it carries.
record_result() {   # $1 = scenario, $2 = outcome, $3 = skip reason, $4 = script exit status, $5 = seconds
  local n=$1 W=$RUN/$1
  json_object \
    name "$(json_string "$n")" \
    outcome "$(json_string "$2")" \
    skip_reason "$(json_string "$3")" \
    script_exit "$4" \
    seconds "$5" \
    note "$(json_string "$(catalog_get "$n" note)")" \
    agent_log "$(json_string "$W/agent.log")" \
    sidecar "$(json_file_text "$PLATFORM_DIR/$n.yaml")" \
    alerts "$(json_file_lines "$W/alerts.snapshot.ndjson")" \
    script_failures "$(scenario_failure_lines "$W/scenario.log" | json_lines)" > "$W/result.json"
}

# A scenario that checks its own side says why it failed: its first FAIL/ERROR lines, which
# the judge shows when the script exited non-zero.
scenario_failure_lines() {   # $1 = the scenario's log (absent for a scenario that did not run)
  grep -iE '(^|[[:space:]])(FAIL|ERROR)' "$1" 2>/dev/null | head -n 5 | sed 's/^[[:space:]]*//'
}

run_one() {
  local n=$1 W=$RUN/$1 reason start rc
  mkdir -p "$W/content/rules"
  reason=$(missing_need "$n")
  if [ -n "$reason" ]; then
    record_result "$n" skipped "$reason" 0 0
    echo "   skipped: $reason"; return
  fi
  stage_content "$n" "$W"
  start=$(date +%s)
  if ! start_agent "$n" "$W"; then
    record_result "$n" agent-did-not-start "" 0 "$(seconds_since "$start")"
    echo "   agent did not start (see $W/agent.log)"; return
  fi
  sleep 1
  run_script "$n" "$W"
  rc=$?
  wait_alerts_quiet "$n" "$W/alerts.ndjson"
  # Snapshot BEFORE stopping: the stop signal itself is a T1562.001 against the agent.
  cp "$W/alerts.ndjson" "$W/alerts.snapshot.ndjson" 2>/dev/null || : > "$W/alerts.snapshot.ndjson"
  # Connected, one more upload tick (5 s) before the stop, so the console has the detections
  # while they are fresh; the agent also drains its queue on the way out.
  [ -n "$CONSOLE_URL" ] && sleep 6
  stop_agent "$AGENT_SUDO_PID" "$AGENT_PID"
  record_result "$n" ran "" "$rc" "$(seconds_since "$start")"
  echo "   script exited $rc, $(grep -c . "$W/alerts.snapshot.ndjson") alert line(s) collected"
}

# --- run file --------------------------------------------------------------------------
# The guest's facts for the report's header, then every scenario's result.json in run order.

# The release ort-compat (or a hand-made equivalent) pinned for the C/C++ runtime, if any.
runtime_pinned_from() {
  local releases
  releases=$(sed -n 's/^Pin: release n=//p' /etc/apt/preferences.d/* 2>/dev/null | sort -u | tr '\n' ' ')
  printf '%s' "${releases% }"
}

kernel_facts() {
  json_object \
    release "$(json_string "$KERNEL")" \
    arch "$(json_string "$(uname -m)")" \
    lsms "$(json_string "$(cat /sys/kernel/security/lsm 2>/dev/null || echo "?")")" \
    libc "$(json_string "$(getconf GNU_LIBC_VERSION 2>/dev/null || echo "musl")")"
}

# The WARN/ERROR lines every scenario's agent logged, colors stripped.
agent_warnings() {
  cat "$RUN"/*/agent.log 2>/dev/null | strip_colors | grep -E '^\S+Z +(WARN|ERROR)' | json_lines
}

scenario_results() {   # every selected scenario's result.json, as one JSON array in run order
  local n out="[" sep=""
  for n in "${NAMES[@]}"; do out+="$sep$(cat "$RUN/$n/result.json")"; sep=","; done
  printf '%s]' "$out"
}

write_run_file() {   # $1 = the run file, $2 = the run's seconds
  # The guest's, not the host's: there is nothing for shellcheck to follow.
  # shellcheck source=/dev/null
  . /etc/os-release
  json_object \
    format 1 \
    report "$(json_string "$REPORT_NAME")" \
    machine "$(json_string "$MACHINE")" \
    hostname "$(json_string "$(hostname)")" \
    os "$(json_string "${PRETTY_NAME:-?}")" \
    runtime_pinned_from "$(json_string "$(runtime_pinned_from)")" \
    kernel "$(kernel_facts)" \
    build "$(json_pairs < "$STATE/build-info")" \
    sources_at_run "$(json_string "${SYNTHAEA_SOURCE:-unknown}")" \
    agent_status "$(json_file_lines "$RUN/status.txt")" \
    agent_warnings "$(agent_warnings)" \
    started "$(json_string "$STARTED")" \
    seconds "$2" \
    content "$(json_string "rules/")" \
    run_dir "$(json_string "$RUN")" \
    scenarios "$(scenario_results)" > "$1"
}

# Self-enrol once (no-op without a console), so every scenario's agent presents an issued
# certificate: the production bootstrap path, before the first scenario runs.
enroll_agent

T0=$(date +%s)
for n in "${NAMES[@]}"; do
  echo "== $n"
  run_one "$n"
done
TOTAL=$(( $(date +%s) - T0 ))
write_run_file "$RUN/run.json" "$TOTAL"

echo
echo "== ${#NAMES[@]} scenario(s) collected in ${TOTAL}s"
echo "RESULTS: $RUN/run.json"
