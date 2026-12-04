#!/bin/sh
# Installs the tools some scenarios need that a stock box lacks, so they run instead of
# skipping on an unmet precondition. Runs as root after the toolchain (Vagrant provisioner
# `scenario-tools`), POSIX sh so it also runs on BusyBox (Alpine).
# Idempotent: re-run with `vagrant provision <machine> --provision-with scenario-tools`.
#
# Debian and Ubuntu only: the other families either ship these or the scenario does not apply.
# - python3-venv: Debian's python3 has the venv module but not ensurepip, so `python3 -m venv`
#   cannot put pip in an environment and benign-pip-install skips.
# - at: at-job queues a job in Debian's at spool, and the stock box has no at.
set -eu

if ! command -v apt-get >/dev/null 2>&1; then
  echo "scenario-tools: not a Debian-family guest, nothing to install"
  exit 0
fi

missing=""
python3 -c "import ensurepip" >/dev/null 2>&1 || missing="$missing python3-venv"
command -v at >/dev/null 2>&1 || missing="$missing at"

if [ -z "$missing" ]; then
  echo "scenario-tools: nothing to install"
  exit 0
fi
# $missing is a space-separated list of package names, split on purpose.
# shellcheck disable=SC2086
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq $missing >/dev/null
echo "scenario-tools: installed$missing"
