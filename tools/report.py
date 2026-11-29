"""The Markdown report of a scenario run, written on the host from the run file and the
verdicts (docs/reports.md, "Layout"). One renderer for both guests: a fact only one guest
collects (the kernel, the eBPF verifier, the agent's warnings; the Windows build) gives its
row or section where it was collected, and every other line reads the same."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Sequence

from tools.judge import PASS, VERDICTS, Expectation, Verdict, counts_text
from tools.run_results import CollectedRun, CollectedScenario

EMPTY_CELL = "—"
ALERT_LINE_LIMIT = 220
WARNING_LINE_LIMIT = 200
WARNINGS_SHOWN = 20
SUMMARY_COLUMNS = ("Scenario", "Result", "Expected (sidecar)", "Fired", "Unexpected", "Time")
VERIFIER_ACCEPTED = "accepted by the verifier"
STATUS_CHECK = re.compile(r"^\[[A-Z]+\]")
WARNING_TIMESTAMP = re.compile(r"^\S+Z +")
PROCESS_ID = re.compile(r"pid=[0-9]+")


def render_report(run: CollectedRun, verdicts: Sequence[Verdict]) -> str:
    """The report of `run`, whose scenarios got `verdicts` (in the same order)."""
    lines = [f"# Lab run: {run.report}", "", *header_table(run), "", f"**{tally(verdicts)}**", "",
             *summary_table(run.scenarios, verdicts), "", "## Details"]
    for scenario, verdict in zip(run.scenarios, verdicts, strict=True):
        lines += scenario_details(scenario, verdict)
    if run.agent_status is not None:
        lines += ["", *verifier_section(run.agent_status)]
    if run.agent_warnings is not None:
        lines += ["", *warnings_section(run.agent_warnings)]
    lines += ["", f"Raw material (agent.log, scenario.log, alerts, events per scenario): `{run.run_dir}` in the guest."]
    return "\n".join(lines) + "\n"


def console_summary(run: CollectedRun, verdicts: Sequence[Verdict]) -> list[str]:
    """What `rig.py run` prints once the run is judged: each scenario that did not PASS, with
    the first line of why, then the tally."""
    lines = [f"   {verdict.status:<10}  {scenario.name}" + (f": {verdict.detail.splitlines()[0]}" if verdict.detail else "")
             for scenario, verdict in zip(run.scenarios, verdicts, strict=True) if verdict.status != PASS]
    return [*lines, f"== {tally(verdicts)} in {duration(run.seconds)}"]


def tally(verdicts: Iterable[Verdict]) -> str:
    """`PASS 7 · UNEXPECTED 5 · FAIL 2 · SKIP 1`, in the order of VERDICTS."""
    counts = Counter(verdict.status for verdict in verdicts)
    return " · ".join(f"{status} {counts[status]}" for status in VERDICTS if counts[status])


# --- header ----------------------------------------------------------------------------


def header_table(run: CollectedRun) -> list[str]:
    rows = [("Machine", f"`{run.machine}` ({run.hostname}), {distribution(run)}")]
    if run.kernel is not None:
        rows.append(("Kernel", kernel_text(run.kernel)))
    if run.os_build is not None:
        rows.append(("OS build", f"{run.os_build.get('version', '')} ({run.os_build.get('arch', '')})"))
    rows += [("Agent build", agent_build_text(run.build)),
             ("Sources at build", cell(run.build.get("source", ""))),
             ("Sources at run", cell(run.sources_at_run))]
    if run.agent_status is not None:
        rows.append(("eBPF verifier", f"{accepted_programs(run.agent_status)} programs accepted; "
                                      f"{len(failed_status_checks(run.agent_status))} status check(s) not OK"))
    rows.append(("Run", f"started {run.started} UTC, {len(run.scenarios)} scenarios in {duration(run.seconds)}, "
                        f"one standalone agent per scenario, content = `{run.content}`"))
    return ["| | |", "| --- | --- |", *(f"| {name} | {text} |" for name, text in rows)]


def distribution(run: CollectedRun) -> str:
    """The guest's OS name. ort-compat pins a next release for the C/C++ runtime and drags
    base-files along, so os-release then names the next release: say so, the kernel is the row."""
    if not run.runtime_pinned_from:
        return run.os
    return (f"{run.os} (C/C++ runtime partially upgraded from {run.runtime_pinned_from} by ort-compat; "
            "os-release follows base-files)")


def kernel_text(kernel: dict[str, str]) -> str:
    return (f"`{kernel.get('release', '')}` ({kernel.get('arch', '')}), LSMs `{kernel.get('lsms', '')}`, "
            f"{kernel.get('libc', '')}")


def agent_build_text(build: dict[str, str]) -> str:
    offline = f", offline={build['offline']}" if "offline" in build else ""
    built_in = build.get("build_seconds", "")
    return (f"`{build.get('agent_bin', '')}`, {build.get('profile', '')}, ONNX Runtime {build.get('ort', '')}{offline}, "
            f"built {build.get('built_at', '')} in {duration(int(built_in)) if built_in.isdigit() else built_in} "
            f"with {build.get('rustc', '')}")


def duration(seconds: int) -> str:
    """`4m24s`."""
    return f"{seconds // 60}m{seconds % 60:02d}s"


def cell(text: str) -> str:
    """`text` as one Markdown table cell: pipes escaped, EMPTY_CELL when empty."""
    return text.replace("|", "\\|") if text else EMPTY_CELL


# --- summary and details ---------------------------------------------------------------


def summary_table(scenarios: Sequence[CollectedScenario], verdicts: Sequence[Verdict]) -> list[str]:
    rows = [f"| `{scenario.name}` | {verdict.status} | {cell(expectations_text(verdict.expectations))} | "
            f"{cell(counts_text(verdict.fired))} | {cell(counts_text(verdict.unexpected))} | {scenario.seconds}s |"
            for scenario, verdict in zip(scenarios, verdicts, strict=True)]
    return [table_row(SUMMARY_COLUMNS), table_row(("---",) * len(SUMMARY_COLUMNS)), *rows]


def table_row(cells: Sequence[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def expectations_text(expectations: Sequence[Expectation]) -> str:
    """`T1059 ×2(+1), T1071 ×1`, or `no alert`."""
    texts = [f"{expected.technique} ×{expected.min_count}" + (f"(+{expected.tolerance})" if expected.tolerance > 0 else "")
             for expected in expectations]
    return ", ".join(texts) or "no alert"


def scenario_details(scenario: CollectedScenario, verdict: Verdict) -> list[str]:
    lines = ["", f"### `{scenario.name}`: {verdict.status}"]
    if verdict.detail:
        lines += ["", verdict.detail]
    if verdict.follow_ups:
        lines += ["", f"Follow-up alerts (not judged): {counts_text(verdict.follow_ups)}"]
    if scenario.note:
        lines += ["", f"Runner note: {scenario.note}"]
    if scenario.alerts:
        lines += ["", "```", *(clipped(alert_line(alert), ALERT_LINE_LIMIT) for alert in scenario.alerts), "```"]
    return lines


def alert_line(alert: str) -> str:
    """An alert as `technique  message`; the line itself when it is not an alert object."""
    try:
        fields = json.loads(alert)
    except json.JSONDecodeError:
        return alert
    if not isinstance(fields, dict) or "technique" not in fields or "message" not in fields:
        return alert
    return f"{fields['technique']}  {fields['message']}"


def clipped(line: str, limit: int) -> str:
    return line[:limit]


# --- eBPF verifier and agent warnings --------------------------------------------------


def verifier_section(status: Sequence[str]) -> list[str]:
    """The `agent status` lines that are not program acceptances, the accepted count, and the
    status checks that were not OK."""
    checks = [line for line in status if line.startswith("[")]
    return ["## eBPF verifier (`agent status`)", "", "```",
            *(line for line in checks if VERIFIER_ACCEPTED not in line),
            f"... {accepted_programs(status)} programs {VERIFIER_ACCEPTED}",
            *(line for line in checks if not line.startswith("[OK]")),
            "```"]


def accepted_programs(status: Sequence[str]) -> int:
    return sum(VERIFIER_ACCEPTED in line for line in status)


def failed_status_checks(status: Sequence[str]) -> list[str]:
    return [line for line in status if STATUS_CHECK.match(line) and not line.startswith("[OK]")]


def warnings_section(warnings: Sequence[str]) -> list[str]:
    return ["## Agent warnings", "",
            "Distinct WARN/ERROR lines the agent logged across the run (timestamps stripped):", "",
            "```", *distinct_warnings(warnings), "```"]


def distinct_warnings(warnings: Sequence[str]) -> list[str]:
    """The agents' WARN/ERROR lines without timestamps, PIDs as `pid=N`, clipped, counted,
    most frequent first (ties in reverse line order), at most WARNINGS_SHOWN."""
    counts = Counter(clipped(PROCESS_ID.sub("pid=N", WARNING_TIMESTAMP.sub("", line, count=1)), WARNING_LINE_LIMIT)
                     for line in warnings)
    ranked = sorted(counts.items(), key=lambda item: (item[1], item[0]), reverse=True)
    return [f"{count:7d} {line}" for line, count in ranked[:WARNINGS_SHOWN]]
