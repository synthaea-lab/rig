#!/bin/sh
# Installs the tools some scenarios need that a stock box lacks, so they run instead of
# skipping on an unmet precondition. Runs as root after the toolchain (Vagrant provisioner
# `scenario-tools`), POSIX sh so it also runs on BusyBox (Alpine).
# Idempotent: re-run with `vagrant provision <machine> --provision-with scenario-tools`.
#
# - python3-venv on Debian and Ubuntu: their python3 has the venv module but not ensurepip,
#   so `python3 -m venv` cannot put pip in an environment and benign-pip-install skips. The
#   other families' python3 ships ensurepip.
set -eu

if python3 -c "import ensurepip" >/dev/null 2>&1; then
  echo "scenario-tools: python3 can bootstrap pip, nothing to install"
elif command -v apt-get >/dev/null 2>&1; then
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv >/dev/null
  echo "scenario-tools: installed python3-venv"
else
  echo "scenario-tools: python3 has no ensurepip and this is not a Debian-family guest; benign-pip-install will skip"
fi
