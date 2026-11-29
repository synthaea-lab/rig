# Reports

Each run gets one Markdown report, written on the host: the runner in the guest leaves a
[run file](scenario-runs.md#run-file), and `rig.py run` reads it back, judges it
([`tools/judge.py`](../tools/judge.py)) and renders it ([`tools/report.py`](../tools/report.py))
into [`reports/`](../reports/). The same renderer writes the Linux and the Windows reports.
`python3 rig.py report [machine]` prints the newest, full or partial;
`python3 rig.py judge <run.json>` prints the report of a run file, such as one a runner left
when run by hand. [`reports/2026-11-28-debian12.md`](../reports/2026-11-28-debian12.md) is a
complete example.

## Names

`rig.py run` names the report, the same way for both runners, and passes the name to the
runner (`--report` to `run-scenarios.sh`, `-Report` to `run-scenarios.ps1`), which records it
in the run file:

| Run | Report |
| --- | --- |
| `rig.py run <machine>` (the default set) | `<date>-<machine>.md` |
| `rig.py run <machine> <scenario> ...` (named scenarios) | `<date>-<machine>-partial.md` |

`<date>` is the **host's local date** when `rig.py run` starts. A later run of the same kind,
machine and day replaces its report: a full run the day's full report, a partial run the
day's partial one. A partial run never replaces a full one. The report's title is its name,
and its Run row gives the run's start in UTC, which is also the run directory's stamp.

A runner started by hand, without a name, records `<UTC stamp>-<machine>`, unique per run;
`rig.py judge` gives its report that title.

### Why it is built this way

- **A partial run gets its own name.** Rerunning one scenario to check a fix is routine; when
  it shared the full run's name, it replaced the day's full-set report, which is the one cited
  as evidence. Any named scenario makes a run partial, even one naming the whole default set,
  so the rule is a fact of the command line, not a comparison with the catalog.
- **The host's local date, not the guest's UTC date.** The operator works in one evening and
  expects its runs under one date. On the evening of 2026-11-28, a Windows run started at
  19:xx EST, after midnight UTC, landed in `2026-11-29-win11.md` while the same evening's Linux runs were
  `2026-11-28-debian12.md`. UTC everywhere would keep that split for every operator west or
  east of Greenwich; the host's local date is what the operator calls "today". The exact time
  stays in the report, in UTC, so nothing is lost.
- **`rig.py` computes the name once.** Both runners take it as a parameter instead of each
  re-implementing the date and partial rules in bash and PowerShell, so the two cannot drift
  apart and `tests/test_rig.py` pins the rule in one place. The verdicts and the report
  followed for the same reason ([scenario-runs.md](scenario-runs.md#why-it-is-built-this-way)).

## Layout

[`render_report`](../tools/report.py) writes it in this order, for both guests. A row or
section whose facts only one guest collects appears in that guest's reports: Kernel, eBPF
verifier and agent warnings on Linux, OS build on Windows.

### Header table

| Row | Content | Source |
| --- | --- | --- |
| Machine | The machine name, the guest's hostname, `PRETTY_NAME` from `/etc/os-release` (Windows: the OS caption) | The guest |
| Kernel (Linux) | `uname -r` and `uname -m`, the active LSMs from `/sys/kernel/security/lsm`, the glibc version (or `musl`) | The guest |
| OS build (Windows) | The OS version and architecture | The guest |
| Agent build | The binary, profile, ONNX Runtime mode, `offline=`, build time and duration, `rustc` version | `build-info` |
| Sources at build | The commit of each checkout when the agent was built | `build-info` |
| Sources at run | The commit of each checkout when the scenarios ran | `SYNTHAEA_SOURCE` (Windows: `-Source`) |
| eBPF verifier (Linux) | How many programs `agent status` accepted, how many status checks were not OK | `runs/<stamp>/status.txt` |
| Run | Start date and time (UTC), scenario count and duration | The runner |

Read the two Sources rows together: when they differ, the scenarios or rules changed after
the agent was built, which is fine for content changes but means the binary may not match the
current agent code. A `+dirty` mark means uncommitted changes were synced.

When `ort-compat` pinned a newer release for the C and C++ runtime, the Machine row says so:
`/etc/os-release` then names the newer release while the kernel is still the matrix row's
([provisioning.md](provisioning.md#onnx-runtime)).

### Summary and table

A bold tally line (`PASS 7 · UNEXPECTED 5 · FAIL 2 · SKIP 1`), then one row per scenario:

| Column | Content |
| --- | --- |
| Scenario | The name |
| Result | PASS, UNEXPECTED, FAIL, ERROR or SKIP |
| Expected (sidecar) | Each expectation as `technique ×min_count`, with `(+tolerance)` when non-zero |
| Fired | How many times each expected technique fired |
| Unexpected | Every other technique that fired, with its count (follow-ups excluded) |
| Time | Seconds from agent start to agent stop |

### Details

Per scenario: why it is not PASS, the follow-up alerts (not judged), the catalog note, and
the alert snapshot as `technique  message` lines, each clipped to 220 characters.

### eBPF verifier and agent warnings (Linux)

The `agent status` lines that are not program acceptances, the number of accepted programs,
and the checks that were not OK. Then the distinct `WARN` and `ERROR` lines the agents logged
across the run, with timestamps stripped and PIDs replaced by `N`, counted and sorted, top 20.
A warning that appears in every scenario (a hook the kernel cannot attach, a model file
missing) explains a SKIP or a gap without opening the guest.

The last line names the run directory in the guest, where the raw material stays.

## Results

| Result | Meaning | Exit code |
| --- | --- | --- |
| PASS | Every expected technique fired between `min_count` and `min_count + tolerance` times, and nothing else fired | 0 |
| UNEXPECTED | The expectations are met, but other techniques fired too: a false positive, or an expectation to update | 0 |
| FAIL | An expected technique fired too few or too many times | 1 |
| ERROR | The agent did not start, or the scenario script exited non-zero with the expectations met | 1 |
| SKIP | The guest lacks something the scenario needs (a command, an LSM, a kernel version); the reason is shown | 0 |

The rules behind each result, and their order, are in [scenario-runs.md](scenario-runs.md#judging);
[`tools/judge.py`](../tools/judge.py) is the one place that applies them.

UNEXPECTED does not fail the run, on purpose: correlated detections legitimately add alerts
on top of a scenario's expected ones (a beacon also opens a listener on a new port), and the
operator's own session is visible to the agent. It is the result to review: either the agent
has a false positive to fix, or the sidecar should expect the extra technique.

## Recording a result

Reports are ignored by git (`/reports/*` in [`.gitignore`](../.gitignore), except the
directory's README). When a run is evidence, such as a target validated or a regression
shown:

1. Review the report. It contains what the guest saw: hostname, paths, process IDs, user
   names in alert messages, commits.
2. Commit it with `git add -f reports/<file>`.
3. Cite it from [machine-matrix.md](machine-matrix.md#validation-status).
