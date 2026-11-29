# Testing the rig

The rig tests an agent, but it is code too, and a wrong verdict is worse than no verdict: a
runner that misreads a sidecar turns a regression into a PASS. Everything that can be checked
without a VM is checked by one command, and the parts that need a VM are kept small and
idempotent so that a VM run is a confirmation rather than the only test.

## `rig.py check`

```bash
python3 rig.py check     # python rig.py check on Windows, or: just check
```

It needs bash (on Windows, Git for Windows' bash). The
[scenarios](https://github.com/synthaea-lab/scenarios) checkout in the root, `shellcheck`
and PowerShell 7 (`pwsh`) are optional: a check whose input or tool is missing prints
`skipped:` and the reason instead of failing, so read the output, not only the exit code. The checks run in
this order ([`run_checks`](../rig.py)), and the first failure stops the run with exit 1:

| Check | What it proves |
| --- | --- |
| Unit tests | `python -m unittest discover` over `tests/test_*.py` passes (below) |
| Python lint | With `ruff`, `rig.py`, `tools/` and `tests/` are clean under [`ruff.toml`](../ruff.toml), the rule set of the workspace's `scripts/` |
| PowerShell ASCII | Every `*.ps1` is ASCII: Windows PowerShell 5.1 reads a file without a BOM in the ANSI code page, so a typographic quote or dash changes what the script says |
| PowerShell syntax | With `pwsh`, every `*.ps1`, `tests/` included, parses ([`tests/powershell-scripts-parse.ps1`](../tests/powershell-scripts-parse.ps1)) |
| Shell syntax | `bash -n` on every `*.sh` at the top level, one directory down, and in `runner/lib/` |
| Catalog | `machines.json` is valid ([machines.md](machines.md#validation)) |
| shellcheck | Every one of those scripts is clean at shellcheck's default severity. An intended finding carries a `# shellcheck disable=...` with the reason |
| Runner catalog | `run-scenarios.sh --check` against the scenarios checkout: every scenario has a row and every row a script and a readable sidecar ([scenario-runs.md](scenario-runs.md#catalog-checks)) |
| Catalog parsing | `run-scenarios.sh --catalog-rows` reads [`tests/catalog/scenarios.conf`](../tests/catalog/scenarios.conf) as its `# reads:` lines state |
| Sidecar parsing | `run-scenarios.sh --expectations` reads each fixture in [`tests/sidecars/`](../tests/sidecars/) as stated, and every fixture and real sidecar exactly as the judge does (the runner's own reader serves `--list` and its catalog check) |
| Sidecar bounds | The judge PASSes every real sidecar with each expected technique at exactly `min_count` and at `min_count + tolerance`, and FAILs it at one more and at one fewer |
| Strict mode (`pwsh`) | Every PowerShell script outside `tests/` that runs as a file sets `Set-StrictMode -Version Latest` first; the dot-sourced ones ([`helpers.ps1`](../vagrant/hyperv/helpers.ps1), [`RigCommon.ps1`](../powershell/RigCommon.ps1), [`LabAgent.ps1`](../runner/LabAgent.ps1)) set neither strict mode nor `$ErrorActionPreference` in the session that loads them |
| Admin validation (`pwsh`) | [`validate-admin.ps1`](../runner/windows/validate-admin.ps1) finds the scenarios' `common.ps1`, reads alerts and events that leave fields out, and its phase functions record the stated results and calls against fakes of the ETW host and the agent, all under strict mode |
| Lab agent (`pwsh`) | [`LabAgent.ps1`](../runner/LabAgent.ps1) writes the configurations of [`tests/lab-agent/`](../tests/lab-agent/) byte for byte, and starts, waits for and stops a fake agent by PID |
| RigCommon (`pwsh`) | The scripts that dot-source [`RigCommon.ps1`](../powershell/RigCommon.ps1) parse and find it, keep no copy of their own, and no RigCommon name collides with the scenarios' `common.ps1` |
| Windows runner (`pwsh`) | `run-scenarios.ps1`'s functions read what a scenario left (UTF-8 alerts, a UTF-16 log, missing files), record it for the run file and run a scenario as stated, and scenario names bind to `-Names` only, never to `-Root` or `-State` by position |
| Windows scripts (`pwsh`) | Under strict mode, against faked programs: `agent-build.ps1` returns cargo's exit code with its output logged, `agent-install.ps1` goes on past a watchdog with no service, `capture-sysmon-etw.ps1` runs a tool and reads an event dump, and `observe-rdp.ps1` reads event fields an event may leave out |
| Hyper-V helpers (`pwsh`) | [`helpers.ps1`](../vagrant/hyperv/helpers.ps1) names its commands Verb-Noun, keeps each short name as an alias, and runs the stated `rig.py` or `vagrant` command line |

The verdicts are unit tests of the judge (below): the runners only collect, and one judge
on the host decides for both, so there is no second judge to hold to the first. The
sidecar-parsing check remains because the Linux runner still reads sidecars in the guest, for
`--list` and its catalog check, where Python is not guaranteed.

Run it locally before opening a pull request: it is the gate.
[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) defines the same command as a job on
Ubuntu and Windows, with the scenarios repository checked out beside the rig, so that where
GitHub Actions is enabled both runners' halves are checked where they really run.

## Unit tests

Standard-library `unittest`, no dependency. Each suite fakes what it drives instead of
needing it:

| Suite | Covers |
| --- | --- |
| [`test_rig.py`](../tests/test_rig.py) | The exact command lines `rig.py` sends to Linux and Windows guests, and the quoting of every kind of argument |
| [`test_vagrant.py`](../tests/test_vagrant.py) | How `rig.py` runs vagrant, against a fake `vagrant` first on `PATH` that logs each call's arguments, directory and provider and replays canned output and exit codes |
| [`test_catalog.py`](../tests/test_catalog.py) | Every catalog validation message, and that the real catalog loads |
| [`test_offline_bundle.py`](../tests/test_offline_bundle.py) | How the bundle is pushed (with the fake vagrant), and that its key matches the one `agent-build.sh` computes in bash |
| [`test_agent_build.py`](../tests/test_agent_build.py) | What `agent-build.sh` runs, refuses and records in `build-info`, against a fake guest (fake `cargo`, `rustup`, `rustc`, `bpf-linker` and `sudo`). Linux only |
| [`test_riglib.py`](../tests/test_riglib.py) | The shared exit-code wrapper |
| [`test_exit_codes.py`](../tests/test_exit_codes.py) | That `rig.py` and the bash scripts exit 0, 1 or 2 as the [convention](architecture.md#exit-codes) says |
| [`test_judge.py`](../tests/test_judge.py) | The judge: each case in [`tests/judge/`](../tests/judge/) gets its stated verdict, every verdict at its bounds (`min_count`, `min_count + tolerance`, one more, one fewer, an unexpected technique, follow-ups, a script error, a skip, an agent that did not start), and the sidecar fixtures read as stated |
| [`test_report.py`](../tests/test_report.py) | The renderer, against the committed reports: the inputs a report states (header facts, each scenario's expectations, alerts, note and skip reason, `agent status`, the warnings) are rebuilt into a run file and judged; the result must be [`reports/2026-11-28-debian12.md`](../reports/2026-11-28-debian12.md) byte for byte (title and Run row in their later form), and [`reports/2026-11-29-win11.md`](../reports/2026-11-29-win11.md) row for row and alert for alert, but for the differences [windows.md](windows.md#the-windows-runner) lists |
| [`test_run_results.py`](../tests/test_run_results.py) | The run file: what its reader accepts and refuses, and that what each runner writes reads back whole: `runner/lib/json.sh` on awkward text, and, with `pwsh`, a run file written by `run-scenarios.ps1`'s own functions ([`tests/print-ps-run-file.ps1`](../tests/print-ps-run-file.ps1)) |

Run one suite from the rig checkout:

```bash
python3 -B -m unittest tests.test_rig
python3 -B -m unittest discover -s tests -p test_catalog.py
```

`-B` keeps `__pycache__` out of the tree.

## Fixtures

Fixtures state their expected result inside themselves, in comment lines, so a fixture and
its expectation cannot drift apart.

**Sidecar fixtures** (`tests/sidecars/*.yaml`) are sidecars in the documented shape, each
exercising one parsing case (quoting styles, defaults, comments, a block that ends at the next
key, no block at all). Each `# reads: technique|min_count|tolerance` line is one expectation
the judge and the Linux runner's reader must both read, in order:

```yaml
# reads: T1059|2|1
# reads: T1071/T1041|1|0
expected_detections:
  - technique: "T1059"
    min_count: 2
    tolerance: 1
  - technique: 'T1071/T1041'
```

**Catalog fixture** (`tests/catalog/scenarios.conf`) has rows in the runner catalog's shape
(tabs, a `|` inside the note, a short row) and one `# reads:` line per row, as
`--catalog-rows` must print it.

**Verdict cases** (`tests/judge/<case>/`) each hold:

- `alerts.ndjson`: an alert snapshot in the agent's shape (only `technique` is read), or no
  file for "no alert at all";
- `verdict`: free comment lines describing the case, `# sidecar: <fixture in tests/sidecars>`,
  `# rc: <script exit code>`, then the verdict as five `key=value` lines, which the judge
  must give exactly ([`tests/test_judge.py`](../tests/test_judge.py)).

```text
# a count over min_count + tolerance fails
# sidecar: defaults-and-quotes.yaml
# rc: 0
status=FAIL
fired=T1059 ×4, T1071/T1041 ×1, T1486 ×3, RESPONSE-KILL ×1
unexpected=
follow_ups=
detail=T1059 fired 4×, allows ≤3
```

To add a verdict rule, add a case whose `verdict` states the new behaviour, see it fail, then
change [`tools/judge.py`](../tools/judge.py), the one judge of both guests' runs. The cases
were the bash runner's verdicts when it still judged, and the judge took them over unchanged.

## Testing a change

- **Host side** (`rig.py`, `riglib`, the catalog): unit tests, then `--dry-run` to see the
  exact command a step would send:

  ```bash
  python3 rig.py run debian12 beacon --dry-run
  ```

- **Judge and report**: unit tests, and `python3 rig.py judge <run.json>` on a run file
  from a guest's run directory.
- **Runner logic**: `--expectations` and `--catalog-rows` run on the host.
- **Guest scripts**: on at least one VM, `python3 rig.py build <machine>` and
  `python3 rig.py run <machine>`, and say in the pull request which machines you ran.
- **Line endings**: [`.gitattributes`](../.gitattributes) keeps shell scripts, catalogs, JSON
  and judge fixtures LF (they run in Linux guests, and the bash runner reads the sidecar
  fixtures on Windows too) and PowerShell scripts, the lab `agent.toml` template and its goldens CRLF. A
  stray `\r` in a shell script breaks every command in the guest; keep new files within those
  patterns.
