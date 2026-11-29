"""Golden tests of the report, tools/report.py (python rig.py check runs them).

The committed reports in reports/ were written by the runners when each still judged and
rendered on its own. Each test rebuilds, from what a report states, the run file a runner
would now write (header facts, each scenario's sidecar from its Expected column, its alerts
from its details block, `agent status` and the agents' warnings from their sections), judges
it, renders it, and compares:

- reports/2026-11-28-debian12.md byte for byte, except the title and the Run row, which
  changed after it was written (#51: the title is the report's name, the Run row gives the
  run's start date and time);
- reports/2026-11-29-win11.md line by line where the one renderer keeps the Windows report
  as it was (header rows, scenario order, verdicts, counts, alerts), and on the deliberate
  differences that one renderer brings (the Linux report's ×, — and column title, a
  duration as 1m59s, the follow-up line, alert lines clipped at 220 characters).

The verdicts are not copied from the reports: the judge gives them from the rebuilt inputs,
and the test fails when they differ from what the report says.
"""

from __future__ import annotations

import json
import re
import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.judge import judge_scenario  # noqa: E402
from tools.report import console_summary, render_report  # noqa: E402
from tools.run_results import RAN, SKIPPED, CollectedRun, CollectedScenario  # noqa: E402

REPORTS = Path(__file__).resolve().parent.parent / "reports"
LINUX_REPORT = REPORTS / "2026-11-28-debian12.md"
WINDOWS_REPORT = REPORTS / "2026-11-29-win11.md"


def sections(report: str) -> dict[str, list[str]]:
    """The report's lines by section: "" for the header and table, then each `## ` and `### `
    heading's lines (heading excluded)."""
    found: dict[str, list[str]] = {"": []}
    current = ""
    for line in report.splitlines():
        if line.startswith(("## ", "### ")):
            current = line
            found[current] = []
        else:
            found[current].append(line)
    return found


def table_rows(lines: list[str]) -> list[list[str]]:
    """The cells of each Markdown table row of `lines`, separator rows left out."""
    return [[cell.strip() for cell in re.split(r"(?<!\\)\|", line)[1:-1]]
            for line in lines if line.startswith("| ") and not line.startswith("| ---")]


def header_lines(report: str) -> list[str]:
    """The header table's lines: those before the bold tally line."""
    lines = sections(report)[""]
    return lines[:next(index for index, line in enumerate(lines) if line.startswith("**"))]


def summary_rows(report: str) -> list[list[str]]:
    """The summary table's rows, its column titles first."""
    lines = sections(report)[""]
    return table_rows(lines[len(header_lines(report)):])


def code_block(lines: list[str]) -> list[str]:
    if "```" not in lines:
        return []
    start = lines.index("```")
    return lines[start + 1:lines.index("```", start + 1)]


def paragraphs(lines: list[str]) -> list[str]:
    """The text lines of a details section outside its code block."""
    block = code_block(lines)
    return [line for line in lines if line and line != "```" and line not in block]


def sidecar_text(expected: str, times: str) -> str:
    """The sidecar a report's Expected cell (`T ×1(+2), U ×3`, or `no alert`) was read from."""
    body = ["name: rebuilt", "expected_detections:"]
    for item in [] if expected in ("no alert", "-", "—") else expected.split(", "):
        found = re.fullmatch(rf"(\S+) {times}(\d+)(?:\(\+(\d+)\))?", item)
        assert found, item
        technique, min_count, tolerance = found.groups()
        body += [f'  - technique: "{technique}"', f"    min_count: {min_count}", f"    tolerance: {tolerance or 0}"]
    return "\n".join(body) + "\n"


def alert_ndjson(line: str) -> str:
    """The alert a `technique  message` report line shows, as the agent writes it."""
    technique, message = line.split("  ", 1)
    return json.dumps({"ts_ns": 1, "technique": technique, "message": message}, ensure_ascii=False, separators=(",", ":"))


def rebuilt_scenarios(report: str, times: str) -> tuple[CollectedScenario, ...]:
    """Each scenario of the summary table, with its details section's alerts, note and reason."""
    by_section = sections(report)
    rebuilt = []
    for name, result, expected, _fired, _unexpected, seconds in summary_rows(report)[1:]:
        details = by_section[f"### {name}: {result}"]
        texts = paragraphs(details)
        note = next((text.removeprefix("Runner note: ") for text in texts if text.startswith("Runner note: ")), "")
        skip_reason = texts[0] if result == "SKIP" else ""
        rebuilt.append(CollectedScenario(
            name=name.strip("`"), outcome=SKIPPED if result == "SKIP" else RAN, skip_reason=skip_reason,
            agent_log="", script_exit=0, seconds=int(seconds.removesuffix("s")), note=note,
            sidecar=sidecar_text(expected, times), catalog_expect="",
            alerts=tuple(alert_ndjson(line) for line in code_block(details)), script_failures=()))
    return tuple(rebuilt)


def header_facts(report: str) -> dict[str, str]:
    return {name: text for name, text in table_rows(header_lines(report)) if name}


def raw_material_dir(report: str) -> str:
    found = re.search(r"Raw material \(.*\): `(.+)` in the guest\.", report)
    assert found
    return found.group(1)


def agent_status_lines(report: str) -> tuple[str, ...]:
    """The `agent status` lines the verifier section was made from: the lines it lists, and
    one acceptance line per accepted program."""
    block = code_block(sections(report)["## eBPF verifier (`agent status`)"])
    summary = next(line for line in block if line.startswith("... "))
    accepted = int(summary.split()[1])
    listed = block[:block.index(summary)]
    return (*listed, *(f"[OK]   program prog{index} accepted by the verifier" for index in range(accepted)))


def agent_warning_lines(report: str) -> tuple[str, ...]:
    """The WARN/ERROR lines the warnings section counted, each with a timestamp again."""
    lines = []
    for counted in code_block(sections(report)["## Agent warnings"]):
        count, line = counted.split(maxsplit=1)
        lines += [f"2026-11-28T22:37:00.123456Z  {line}"] * int(count)
    return tuple(lines)


def rebuilt_linux_run() -> CollectedRun:
    report = LINUX_REPORT.read_text(encoding="utf-8")
    facts = header_facts(report)
    machine = re.fullmatch(r"`(.+?)` \((.+?)\), (.+) \(C/C\+\+ runtime partially upgraded from (.+) by ort-compat; "
                           r"os-release follows base-files\)", facts["Machine"])
    kernel = re.fullmatch(r"`(.+)` \((.+)\), LSMs `(.+)`, (.+)", facts["Kernel"])
    build = re.fullmatch(r"`(.+)`, (.+), ONNX Runtime (.+), offline=(.+), built (.+) in (\d+)m(\d+)s with (.+)",
                         facts["Agent build"])
    run = re.fullmatch(r"(\d\d:\d\d) UTC, (\d+) scenarios in (\d+)m(\d+)s, .*", facts["Run"])
    assert machine and kernel and build and run
    agent_bin, profile, ort, offline, built_at, minutes, seconds, rustc = build.groups()
    return CollectedRun(
        report="2026-11-28-debian12", machine=machine[1], hostname=machine[2], os=machine[3],
        runtime_pinned_from=machine[4],
        kernel=dict(zip(("release", "arch", "lsms", "libc"), kernel.groups(), strict=True)), os_build=None,
        build={"agent_bin": agent_bin, "source": facts["Sources at build"], "built_at": built_at,
               "build_seconds": str(int(minutes) * 60 + int(seconds)), "profile": profile, "ort": ort,
               "offline": offline, "rustc": rustc},
        sources_at_run=facts["Sources at run"], agent_status=agent_status_lines(report),
        agent_warnings=agent_warning_lines(report), started=f"2026-11-28 {run[1]}",
        seconds=int(run[3]) * 60 + int(run[4]), content="rules/", run_dir=raw_material_dir(report),
        scenarios=rebuilt_scenarios(report, "×"))


def rebuilt_windows_run() -> CollectedRun:
    report = WINDOWS_REPORT.read_text(encoding="utf-8")
    facts = header_facts(report)
    machine = re.fullmatch(r"`(.+?)` \((.+?)\), (.+)", facts["Machine"])
    os_build = re.fullmatch(r"(.+) \((.+)\)", facts["OS build"])
    build = re.fullmatch(r"`(.+)`, (.+), ONNX Runtime (.+), built (.+) in (\d+)s with (.+)", facts["Agent build"])
    run = re.fullmatch(r"(\d+) scenarios in (\d+)s, .*content = `(.+)`", facts["Run"])
    stamp = re.search(r"(\d{4})(\d\d)(\d\d)T(\d\d)(\d\d)\d\dZ", raw_material_dir(report))
    assert machine and os_build and build and run and stamp
    agent_bin, profile, ort, built_at, build_seconds, rustc = build.groups()
    year, month, day, hour, minute = stamp.groups()
    return CollectedRun(
        report="2026-11-29-win11", machine=machine[1], hostname=machine[2], os=machine[3], runtime_pinned_from="",
        kernel=None, os_build={"version": os_build[1], "arch": os_build[2]},
        build={"agent_bin": agent_bin, "source": facts["Sources at build"], "built_at": built_at,
               "build_seconds": build_seconds, "profile": profile, "ort": ort, "rustc": rustc},
        sources_at_run=facts["Sources at run"], agent_status=None, agent_warnings=None,
        started=f"{year}-{month}-{day} {hour}:{minute}", seconds=int(run[2]), content=run[3],
        run_dir=raw_material_dir(report), scenarios=rebuilt_scenarios(report, "x"))


def rendered(run: CollectedRun) -> str:
    return render_report(run, [judge_scenario(scenario) for scenario in run.scenarios])


class LinuxReport(unittest.TestCase):
    def test_reproduces_the_debian12_report_but_for_its_title_and_run_row(self) -> None:
        golden = LINUX_REPORT.read_text(encoding="utf-8")
        golden = golden.replace("# Lab run: debian12, 2026-11-28\n", "# Lab run: 2026-11-28-debian12\n", 1)
        golden = golden.replace("| Run | 22:37 UTC, ", "| Run | started 2026-11-28 22:37 UTC, ", 1)
        self.assertEqual(rendered(rebuilt_linux_run()), golden)

    def test_a_judge_that_counted_otherwise_would_not_reproduce_it(self) -> None:
        run = rebuilt_linux_run()
        beacon = next(scenario for scenario in run.scenarios if scenario.name == "beacon")
        dropped = replace(beacon, alerts=beacon.alerts[1:])
        run = replace(run, scenarios=tuple(dropped if scenario is beacon else scenario for scenario in run.scenarios))
        self.assertIn("| `beacon` | FAIL |", rendered(run))

    def test_the_console_summary_names_what_did_not_pass(self) -> None:
        run = rebuilt_linux_run()
        verdicts = [judge_scenario(scenario) for scenario in run.scenarios]
        self.assertEqual(console_summary(run, verdicts),
                         ["   SKIP        timestomp-linux: kernel 6.1.0-17-amd64 < 6.3", "== PASS 21 · SKIP 1 in 4m24s"])


class WindowsReport(unittest.TestCase):
    def setUp(self) -> None:
        self.golden = WINDOWS_REPORT.read_text(encoding="utf-8")
        self.report = rendered(rebuilt_windows_run())

    def test_keeps_the_title_and_header_rows(self) -> None:
        self.assertEqual(self.report.splitlines()[0], "# Lab run: 2026-11-29-win11")
        golden, new = header_facts(self.golden), header_facts(self.report)
        self.assertEqual(list(new), list(golden))
        for row in ("Machine", "OS build", "Sources at build", "Sources at run"):
            self.assertEqual(new[row], golden[row])
        self.assertEqual(new["Agent build"], golden["Agent build"].replace(" in 3s ", " in 0m03s "))
        self.assertEqual(new["Run"], "started 2026-11-29 00:05 UTC, " + golden["Run"].replace(" in 119s,", " in 1m59s,"))

    def test_keeps_the_summary_rows_with_the_linux_glyphs_and_column_title(self) -> None:
        def as_linux(cell: str) -> str:
            return "—" if cell == "-" else re.sub(r" x(\d)", r" ×\1", cell)

        golden, new = summary_rows(self.golden), summary_rows(self.report)
        self.assertEqual(golden[0], ["Scenario", "Result", "Expected", "Fired", "Unexpected", "Time"])
        self.assertEqual(new[0], ["Scenario", "Result", "Expected (sidecar)", "Fired", "Unexpected", "Time"])
        self.assertEqual(new[1:], [[as_linux(cell) for cell in row] for row in golden[1:]])
        self.assertIn("\n**PASS 8**\n", self.report)

    def test_keeps_the_sections_and_their_alerts_and_adds_the_follow_ups(self) -> None:
        golden, new = sections(self.golden), sections(self.report)
        self.assertEqual([heading for heading in new if heading], [heading for heading in golden if heading])
        scenario_sections = {heading: lines for heading, lines in golden.items() if heading.startswith("### ")}
        self.assertEqual(len(scenario_sections), 8)
        for heading, lines in scenario_sections.items():
            with self.subTest(heading=heading):
                alerts = code_block(lines)
                self.assertEqual(code_block(new[heading]), [alert[:220] for alert in alerts])
                escalations = sum(alert.startswith("RESPONSE-ESCALATE  ") for alert in alerts)
                follow_up = f"Follow-up alerts (not judged): RESPONSE-ESCALATE ×{escalations}"
                self.assertEqual(paragraphs(new[heading]), [follow_up] if escalations else paragraphs(lines))

    def test_ends_with_the_run_directory(self) -> None:
        self.assertEqual(self.report.splitlines()[-1], self.golden.splitlines()[-1])


if __name__ == "__main__":
    unittest.main()
