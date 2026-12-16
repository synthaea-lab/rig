# Scenario runs

`python3 rig.py run <machine> [scenario ...]` runs scenarios from the
[scenarios](https://github.com/synthaea-lab/scenarios) checkout against a fresh agent, judges
the alerts against each scenario's expectations, and writes a report. The work is split in
two. In the guest, a runner collects: [`runner/run-scenarios.sh`](../runner/run-scenarios.sh)
on Linux, [`runner/run-scenarios.ps1`](../runner/run-scenarios.ps1) on Windows, each writes
what it saw to one [run file](#run-file). On the host, one judge reads that file:
[`tools/judge.py`](../tools/judge.py) gives each scenario its verdict and
[`tools/report.py`](../tools/report.py) writes the report ([reports.md](reports.md)). This
page describes the Linux runner, which is the reference;
[windows.md](windows.md#the-windows-runner) lists where the Windows one differs.

## Two sources of truth

What a scenario must trigger and how to run it on a lab VM are kept apart on purpose:

- **The sidecar** (`<name>.yaml` in the scenarios repository) says what must fire:
  its `expected_detections`. The rig reads sidecars as they are and never edits them. They
  are shared with other consumers, and the scenarios repository pins their bytes with a
  checksum file, so a lab-specific tweak would break more than the lab.
- **The runner catalog** ([`runner/scenarios.conf`](../runner/scenarios.conf)) says how to
  run each scenario here: as root or not, what it needs, which agent flags, how long to let
  alerts settle.

## The runner catalog

One row per scenario, `|`-separated, `-` for an empty cell. The header of
[`scenarios.conf`](../runner/scenarios.conf) documents the columns; this is the same
information with the rules the runner applies.

| Column | Values | Effect |
| --- | --- | --- |
| `name` | scenario stem | The runner runs `<scenarios>/scenarios/linux/<name>.sh` (Windows: `windows\<name>.ps1`); the judge reads `<name>.yaml` |
| `set` | `default`, `opt-in`, `gap` or `benign` | `default`: safe and self-contained, part of a plain `rig.py run`. `opt-in`: needs setup the runner does not do (the note says what); runs only when named. `gap`: a sensor/rule gap the agent does not detect yet — its sidecar names the technique that should fire and its note the tracking issue — so it is a finding, not a pass or a fail, kept out of the gated default set and run only when named until the gap is closed. `benign`: ordinary, harmless activity that must raise nothing — its sidecar has an empty `expected_detections`, so any alert is reported as `unexpected`, a false-positive finding — kept out of the gated default set and run only when named (the no-false-kills corpus) |
| `root` | `yes` or `no` | `yes` runs the script under `sudo` |
| `needs` | space-separated | Each word is a command that must exist, `a/b` for "a or b", `lsm:<name>` for an LSM that must be active in `/sys/kernel/security/lsm`, or `unit:<name>` for a systemd unit that must be active (`systemctl is-active`). A missing need makes the scenario SKIP with the reason |
| `min_kernel` | version | The oldest kernel the detection can work on; an older one makes it SKIP |
| `agent_flags` | words | Extra `agent run` flags, word-split (for example `--enable-dns-capture`) |
| `env` | `KEY=VALUE ...` | Extra environment for the script |
| `yara` | file names | YARA files from the scenarios directory, added to this run's content |
| `settle` | seconds | Wait after the script before reading alerts; default 3 |
| `note` | text | Why a scenario is opt-in or a gap (with its tracking issue), or what to know. It may contain `\|`; it is shown in the report |

A row such as:

```text
dns-exfil                | default | no   | python3        | -          | --enable-dns-capture | -              | -                  | 3      | glibc only (getaddrinfo uprobe)
```

runs `dns-exfil.sh` as the `vagrant` user, skips it where `python3` is missing, starts the
agent with `--enable-dns-capture`, and waits at least 3 s before taking the alert snapshot.

Cells are trimmed of spaces and tabs; blank lines and lines starting with `#` (after leading
whitespace) are skipped; a short row leaves the missing cells empty.
[`load_catalog`](../runner/run-scenarios.sh) reads the file once into an associative array and
`catalog_get NAME COLUMN` is the only accessor, so the column order is written in one place
(`CATALOG_COLUMNS`). `--catalog-rows FILE` prints each row as the runner read it, which is how
[`tests/catalog/scenarios.conf`](../tests/catalog/scenarios.conf) pins the parsing
([testing.md](testing.md)).

### Catalog checks

Before any run, and with `--check`, [`check`](../runner/run-scenarios.sh) requires that:

- every row has a `.sh` script and a `.yaml` sidecar with at least one readable
  expectation — except a `benign` row, whose sidecar must instead name no detection (an
  empty `expected_detections`), since it is expected to raise nothing;
- every `set` is `default`, `opt-in`, `gap` or `benign`;
- every `yara` file exists in the scenarios directory;
- every `.sh` script in the scenarios directory has a row, so a new scenario cannot be
  forgotten silently.

## Expectations

The sidecar format is defined in the
[scenarios catalog](https://github.com/synthaea-lab/scenarios/blob/main/scenarios/README.md#sidecar-format).
The runner reads only `expected_detections`:

```yaml
expected_detections:
  - technique: "T1071/T1041"
    min_count: 1
    tolerance: 0
```

| Key | Default | Meaning |
| --- | --- | --- |
| `technique` | | The alert's `technique` field to count. Quoted with `"` or `'`, or bare |
| `min_count` | 1 | Fewest alerts of that technique that must fire |
| `tolerance` | 0 | How many more than `min_count` may fire |

The judge's [`sidecar_expectations`](../tools/judge.py) reads them: a small line reader
rather than a YAML library, so the host needs nothing beyond the Python standard library. It
handles exactly the documented shape: the block starts at `expected_detections:`, ends at the
next top-level key, ignores `#` comments, and starts a new expectation at each `technique:`.

The Linux runner keeps its own reader, the awk [`expectations`](../runner/run-scenarios.sh),
because it runs in the guest, where Python is not guaranteed: `--list` shows each
scenario's expectations with it, and the catalog check refuses a sidecar it cannot read. It
judges nothing. `--expectations FILE` prints one `technique|min_count|tolerance` line per
expectation:

```console
$ bash runner/run-scenarios.sh --expectations tests/sidecars/defaults-and-quotes.yaml
T1059|2|1
T1071/T1041|1|0
T1486|3|0
RESPONSE-KILL|1|20
```

`rig.py check` holds the awk reader to the judge's reading of every fixture and every real
sidecar ([testing.md](testing.md#rigpy-check)). The Windows runner does not read sidecars: it
copies each one into the run file as text.

## One scenario

The runner starts one agent per scenario, so no state, belief score or late alert leaks from
one scenario into the next. [`run_one`](../runner/run-scenarios.sh):

1. **Skip check.** The first unmet `needs` entry, or a kernel older than `min_kernel`,
   records SKIP with the reason and moves on.
2. **Content** (`stage_content`). Copies `rules/sigma` and `rules/yara` from the rules checkout into
   `runs/<stamp>/<name>/content/rules/`, plus the row's `yara` files, so a scenario's
   private YARA rule never reaches another scenario's agent.
3. **Agent** (`start_agent`). Starts, under `sudo` with `RUST_LOG=info`:

   ```bash
   agent run --standalone --content-dir <run>/<name>/content \
     --alerts <run>/<name>/alerts.ndjson --events <run>/<name>/events.jsonl [agent_flags]
   ```

   `--standalone` keeps the agent off any control plane; with `--console` (`rig.py run
   --console`) the agent connects to the lab console instead ([lab-console.md](lab-console.md)).
   The agent creates the alert and event files itself: a root process cannot open a file
   another user pre-created in a sticky directory under `fs.protected_regular`.
4. **Readiness** (`start_agent`). Waits up to 90 s for `sensor-linux: listening` in `agent.log`. If the agent
   exits or the line never comes, the scenario is an ERROR ("agent did not start"). Then waits
   one more second.
5. **Script** (`run_script`). Runs `bash <name>.sh` in the scenario's run directory, under `sudo` when `root`
   is `yes`, with a 300 s timeout, and with `EVENTS`, `ALERTS` and `AGENT_PID` set (plus the
   row's `env`), so a self-checking scenario can read the agent's files or signal it. Output
   goes to `scenario.log`.
6. **Settle** (`wait_alerts_quiet`). Sleeps the row's `settle` seconds, then polls the alert file once a second
   until its size has not changed for 2 s, for at most 20 s. Correlated detections (beaconing,
   respawn, Bayesian belief) arrive after the activity that caused them.
7. **Snapshot**, before stopping the agent: stopping it sends a signal to a security
   process, which is itself a detection (`T1562.001`) and would pollute every scenario.
8. **Stop.** `SIGINT` through `sudo`, up to 15 s to exit, then `SIGKILL`. The agent runs as
   root under `sudo`, so the runner reads liveness from `/proc/<pid>` and signals through
   `sudo`.
9. **Record** (`record_result`) what was seen in `<run>/<name>/result.json`: the outcome,
   the script's exit status, the time, the catalog note, the sidecar's text, the snapshot's
   alert lines, and the first five lines of `scenario.log` that contain `FAIL` or `ERROR`,
   since a self-checking scenario says there why it failed. A skipped scenario and one whose
   agent did not start are recorded the same way, with their outcome.

Before the first scenario the runner also checks the guest (a `build-info`, an executable
agent, `/etc/synthaea/agent.toml`, the rules checkout, passwordless `sudo`; each missing one
exits 2), creates `/run/synthaea` for the agent's local control socket, and saves
`agent status` to `runs/<stamp>/status.txt` for the report's verifier summary.

It also stages the ML models once, when the `ml` checkout is synced (`stage_models`): each
family of `ml/registry` replaces its copy in the agent's model root, `ml/registry` under the
`state_dir` of `/etc/synthaea/agent.toml`, so every scenario's agent loads the models of that
checkout. Without the checkout nothing is copied or removed. A machine that was already up
when `ml/registry` appeared needs `vagrant reload` once
([machines.md](machines.md#synced-folders)). Linux guests only. After the
last one it writes the run file and prints `RESULTS: <path>`.

## Run file

Both runners write one `runs/<stamp>/run.json` per run, and nothing else for the host: no
verdict, no report. [`tools/run_results.py`](../tools/run_results.py) reads it, refusing a
file whose `format` it does not know or whose fields are missing or mistyped.

```json
{
  "format": 1,
  "report": "2026-11-28-debian12",
  "machine": "debian12", "hostname": "synthaea-debian12",
  "os": "Debian GNU/Linux 13 (trixie)", "runtime_pinned_from": "trixie",
  "kernel": {"release": "6.1.0-17-amd64", "arch": "x86_64", "lsms": "lockdown,...", "libc": "glibc 2.41"},
  "build": {"agent_bin": "/synthaea/agent/target/release/agent", "source": "agent 679b7234, ...", "...": "..."},
  "sources_at_run": "agent 679b7234, ...",
  "agent_status": ["[OK]   privileges: uid=0", "..."],
  "agent_warnings": ["2026-11-28T22:37:01.123Z  WARN sensor_linux::ebpf: ...", "..."],
  "started": "2026-11-28 22:37", "seconds": 264, "content": "rules/",
  "run_dir": "/home/vagrant/synthaea-rig/runs/20261128T223705Z",
  "scenarios": [
    {
      "name": "beacon", "outcome": "ran", "skip_reason": "", "script_exit": 0, "seconds": 21,
      "note": "", "agent_log": "/home/vagrant/synthaea-rig/runs/20261128T223705Z/beacon/agent.log",
      "sidecar": "name: beacon\nexpected_detections:\n  ...",
      "alerts": ["{\"ts_ns\":...,\"technique\":\"T1571\",\"message\":\"...\"}", "..."],
      "script_failures": []
    }
  ]
}
```

| Field | Content |
| --- | --- |
| `report` | The report's name: `--report`/`-Report`, which `rig.py` gives ([reports.md](reports.md#names)), or `<UTC stamp>-<machine>` |
| `kernel`, `agent_status`, `agent_warnings` | Linux only: `uname`, the LSMs and C library; every `agent status` line; every WARN/ERROR line the agents logged, colors stripped |
| `os_build` | Windows only: the OS version and architecture |
| `build` | Every `key=value` of `build-info` |
| `outcome` | `ran`, `skipped` (with `skip_reason`, the unmet need) or `agent-did-not-start` |
| `sidecar` | The sidecar's text as the guest had it; `null` for a Windows scenario without one, which then has `catalog_expect`, the catalog's `expect` cell |
| `alerts` | The snapshot's lines, as the agent wrote them |
| `script_failures` | The script's own first five FAIL/ERROR lines |

Run by hand in a guest, a runner leaves the run file and prints its path. `python3 rig.py
judge <run.json>` prints the report it would give and exits 1 when a scenario FAILed or
ERRORed; it needs only Python, so it works in the guest from `/synthaea/rig`, or on the host
after copying the file out.

### Why it is built this way

- **One judge.** Each runner used to judge and render on its own, in bash and in PowerShell
  5.1. The two were held together by tests of their sidecar parsing only, and drifted anyway
  where nothing tested them: the Windows report wrote `x` for `×`, listed no follow-ups and
  no catalog notes, and phrased a failure as `fired 2 times, needs >= 3`. Now there is one
  definition of each verdict, the README's results table as [`judge.py`](../tools/judge.py)
  applies it, and one renderer, for both guests.
- **On the host, in Python.** The judge is tested by plain unit tests on any host
  ([testing.md](testing.md#unit-tests)), golden reports included, instead of through a
  test mode of a guest script. A guest needs no Python for it.
- **The run file carries its sidecars.** The verdict depends on the run file alone, never on
  the host's checkout at judging time, so a run judged again later, or on another host,
  gets the same verdict.

## Judging

[`judge_scenario`](../tools/judge.py) reads what the runner recorded and nothing else. It
counts alerts per `technique` value in the snapshot (every `"technique":"..."` of a line,
as the runners always counted), then:

1. A skipped scenario is **SKIP**, with its reason; one whose agent did not start is
   **ERROR** ("agent did not start", with the log's path).
2. For each expectation, the count must be between `min_count` and `min_count + tolerance`.
   Any miss makes the result **FAIL**, with the reason (`T1059.004 fired 6×, allows ≤3`).
3. Otherwise, a non-zero script exit makes it **ERROR** (`script exited 1`).
4. Otherwise, any technique that fired and is not expected makes it **UNEXPECTED**.
5. Otherwise **PASS**.

A FAIL with a non-zero script exit also notes the exit code, and after a non-zero exit the
script's own FAIL/ERROR lines follow the reason. `fired` lists the expected techniques in
sidecar order, with a count of 0 for one that never fired; `unexpected` and `follow_ups` are
sorted by technique.

**Follow-ups.** The agent adds a `RESPONSE-ESCALATE` record on top of detections when it
escalates a process, and the Linux agent records its response posture as one
`RESPONSE-POLICY` line at every start (agent#460), so that line is in every Linux scenario's
alerts. Neither is a detection in its own right, so they are listed apart as a follow-up and never judged, unless a sidecar expects it, in which
case it is counted like any other technique. The follow-up list is `FOLLOW_UPS` in the
judge.

**ML signals.** The Linux agent scores each process with its T2 model and raises a non-blocking
`ML_BEHAVIOR` alert on a high score (agent#554, on by default once `ml/registry` is staged). On a
scenario that expects detections it is listed with the follow-ups and not judged: it fires on the
attack's processes, and sometimes on a helper of the script (`sleep`, `cat`), so no sidecar can
state its count. On a scenario that expects nothing (the `benign` set) it is judged like any
other alert, so a model false positive makes it UNEXPECTED. A sidecar that names `ML_BEHAVIOR`
gets it counted. The list is `ML_SIGNALS` in the judge. The model's precision on attack
scenarios is measured in the ml repository, not here.

[`tests/judge/`](../tests/judge/) states the verdict of each case as five `key=value` lines
([testing.md](testing.md#fixtures)):

```text
status=UNEXPECTED
fired=T1059 ×2, T1071/T1041 ×1, T1486 ×3, RESPONSE-KILL ×1
unexpected=BAYES ×1, T9999 ×2
follow_ups=RESPONSE-ESCALATE ×4
detail=
```

`rig.py run` exits 1 when a scenario FAILed or ERRORed, 0 otherwise, and with the runner's
own code when the runner failed.

**Gap scenarios.** A `gap`-set scenario names, in its sidecar, the technique that *should*
fire for the evasion it exercises, and in its note the issue tracking the sensor or rule gap.
The judge is not told which scenarios are gaps — it has one table for all — so a gap run by
name reads as a **FAIL** (`T1003.008 fired 0×, needs ≥1`), which is exactly the evidence that
the gap is still open, and flips to PASS the day the agent closes it. What keeps a gap from
reddening the gated lab is not a special verdict but the catalog: `gap` is left out of the
default set, so a plain `rig.py run` never runs it. The deliberate choice here is to keep the
judge's verdict table small rather than add a non-failing "known-gap" verdict; if gaps should
instead appear in the default report as a distinct, non-failing status, that is a judge and
report change (a `GAP` verdict threaded from the catalog `set`), not a catalog one.

**Benign scenarios.** A `benign`-set scenario is the inverse of an attack scenario: it
exercises ordinary, harmless activity (a package update, a build, an installed service start)
and must raise **nothing**. Its sidecar carries an empty `expected_detections`, so the judge
has no expectation to meet and any technique that fires lands in `unexpected` — the verdict
is then **UNEXPECTED**, which the judge already treats as a false positive and which does not
fail the run (see the results table and [reports.md](reports.md)). A clean benign workload is
a **PASS** (nothing fired). This reuses the existing empty-expectation judging, so no new
verdict was needed; like `gap`, `benign` is kept out of the default set in the catalog, so a
plain `rig.py run` never runs it and the gated lab is unaffected. The set is run by name or as
a batch — `rig.py run <machine> benign-apt-update benign-apt-install …` — to build and refresh
the false-positive corpus the no-kill calibration needs (roadmap §2). Because each
`UNEXPECTED` is a finding to triage (fix the rule, or calibrate the weight) rather than a
build break, a benign batch is read from its report, not from the run's exit code.

## Runner options

```text
bash /synthaea/rig/runner/run-scenarios.sh [options] [scenario ...]
```

| Option | Effect |
| --- | --- |
| (no names) | Every `default` scenario of the catalog |
| `<name> ...` | Just these, opt-in, gap and benign ones included; an unknown name exits 2 |
| `--list` | Print each scenario with its set and expectations, run nothing |
| `--check` | Validate the catalog against the scenarios directory, run nothing |
| `--expectations FILE` | Print the expectations of a sidecar, run nothing |
| `--catalog-rows FILE` | Print each row of a runner catalog as read, run nothing |
| `--machine NAME` | The machine name in the run file (default: the hostname without `synthaea-`) |
| `--report NAME` | The report's name, recorded in the run file, which `rig.py` gives ([reports.md](reports.md#names)); default `<UTC stamp>-<machine>`, unique per run |
| `--scenarios DIR` | The scenarios directory (default: `$SYNTHAEA_ROOT/scenarios/scenarios`) |

The read-only modes work on any host with bash, which is how `rig.py check` uses them. The
environment is that of the build script: `SYNTHAEA_ROOT`, `RIG_STATE`, `SYNTHAEA_SOURCE`.

## Run directory

Everything a run produced stays in the guest under `~/synthaea-rig/runs/<UTC stamp>/`:

```text
runs/20261108T183855Z/
├── run.json                    the run file: what the host judges
├── status.txt                  agent status at the start of the run
└── <scenario>/
    ├── content/rules/          the Sigma and YARA content this agent loaded
    ├── agent.log               the agent's output
    ├── alerts.ndjson           alerts, as the agent wrote them (including after the stop)
    ├── alerts.snapshot.ndjson  alerts at the snapshot, what is judged
    ├── events.jsonl            every normalized event
    ├── scenario.log            the script's output
    └── result.json             this scenario's record in the run file
```

The runner prints the run file's path as `RESULTS: <path>`; `rig.py` reads the file back,
judges it and writes `reports/<name>.md` on the host ([reports.md](reports.md)).

## Adding a scenario

1. Add the script and its sidecar to the scenarios repository
   ([its contributing guide](https://github.com/synthaea-lab/scenarios/blob/main/CONTRIBUTING.md)).
2. Add a row to `runner/scenarios.conf` (Windows: `runner/scenarios-windows.conf`). Choose
   `default` only if the scenario is safe on a disposable VM and needs nothing the runner
   does not set up.
3. Run `python3 rig.py check`. If the sidecar uses a shape the readers must learn, add a
   fixture to `tests/sidecars/`; if it needs a new verdict rule, add a case to `tests/judge/`
   ([testing.md](testing.md#fixtures)).
4. Run it on a VM: `python3 rig.py run <machine> <name>`. The report says PASS, or why not.
