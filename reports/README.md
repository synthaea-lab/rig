# reports

Scenario run reports, `<date>-<machine>.md` for a run of the default set and `<date>-<machine>-partial.md` for a run of named scenarios (the host's local date; see [docs/reports.md](../docs/reports.md)). The runner (`../runner/run-scenarios.sh`, or
`run-scenarios.ps1` on Windows guests) collects a run in the guest, `python3 rig.py run
<machine>` judges it and writes its report here, and `python3 rig.py report [machine]` prints the newest.

Reports are ignored by git. What a report contains and what each result means is described
in [`../README.md`](../README.md#reports); how to commit one as evidence is in
[`../CONTRIBUTING.md`](../CONTRIBUTING.md#recording-a-result).
