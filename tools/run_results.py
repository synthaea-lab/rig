"""What a scenario runner collects in a guest, and how the host reads it.

Both runners (runner/run-scenarios.sh on Linux, runner/run-scenarios.ps1 on Windows) write
one run file, `runs/<stamp>/run.json`, with the facts of the run and, per scenario, what
happened: the script's exit code, the alert snapshot, the sidecar it is judged against. They
collect and do not judge: tools/judge.py gives the verdicts and tools/report.py writes the
report, on the host (docs/scenario-runs.md, "Run file").
"""

from __future__ import annotations

import json
from dataclasses import dataclass

# The run file's format version. A runner and the judge that disagree on it fail loudly
# instead of judging a file one of them misreads.
RUN_FILE_FORMAT = 1

# What happened to a scenario, as a runner records it in `outcome`.
RAN = "ran"
SKIPPED = "skipped"
AGENT_DID_NOT_START = "agent-did-not-start"
OUTCOMES = (RAN, SKIPPED, AGENT_DID_NOT_START)


class RunFileError(ValueError):
    """The run file is not what a runner writes; the message names what is wrong."""


@dataclass(frozen=True)
class CollectedScenario:
    """One scenario as the runner saw it, before any verdict."""

    name: str
    outcome: str
    skip_reason: str
    agent_log: str
    script_exit: int
    seconds: int
    note: str
    # The sidecar's text as the guest had it; None for a Windows scenario without one.
    sidecar: str | None
    # The Windows catalog's `expect` cell, read when there is no sidecar ("" on Linux).
    catalog_expect: str
    # The alert snapshot, one NDJSON line per alert, as the agent wrote it.
    alerts: tuple[str, ...]
    # The first FAIL/ERROR lines of the script's own output.
    script_failures: tuple[str, ...]


@dataclass(frozen=True)
class CollectedRun:
    """A whole run: the facts the report's header shows, and every scenario in run order.
    The facts only one guest has are None on the other: `kernel`, `agent_status` and
    `agent_warnings` come from Linux guests, `os_build` from Windows ones."""

    report: str
    machine: str
    hostname: str
    os: str
    runtime_pinned_from: str
    kernel: dict[str, str] | None
    os_build: dict[str, str] | None
    build: dict[str, str]
    sources_at_run: str
    agent_status: tuple[str, ...] | None
    agent_warnings: tuple[str, ...] | None
    started: str
    seconds: int
    content: str
    run_dir: str
    scenarios: tuple[CollectedScenario, ...]


def parse_run(text: str) -> CollectedRun:
    """The run file `text` (UTF-8, with or without the BOM Windows PowerShell writes)."""
    try:
        fields = json.loads(text.removeprefix("﻿"))
    except json.JSONDecodeError as err:
        raise RunFileError(f"the run file is not JSON: {err}") from err
    if not isinstance(fields, dict):
        raise RunFileError("the run file is not a JSON object")
    if fields.get("format") != RUN_FILE_FORMAT:
        raise RunFileError(f"the run file has format {json.dumps(fields.get('format'))}, "
                           f"this judge reads format {RUN_FILE_FORMAT}")
    return CollectedRun(
        report=text_field(fields, "report"),
        machine=text_field(fields, "machine"),
        hostname=text_field(fields, "hostname"),
        os=text_field(fields, "os"),
        runtime_pinned_from=optional_text_field(fields, "runtime_pinned_from"),
        kernel=optional_texts_by_name(fields, "kernel"),
        os_build=optional_texts_by_name(fields, "os_build"),
        build=texts_by_name(fields, "build"),
        sources_at_run=text_field(fields, "sources_at_run"),
        agent_status=optional_lines_field(fields, "agent_status"),
        agent_warnings=optional_lines_field(fields, "agent_warnings"),
        started=text_field(fields, "started"),
        seconds=int_field(fields, "seconds"),
        content=text_field(fields, "content"),
        run_dir=text_field(fields, "run_dir"),
        scenarios=tuple(parse_scenario(entry) for entry in list_field(fields, "scenarios")),
    )


def parse_scenario(entry: object) -> CollectedScenario:
    if not isinstance(entry, dict):
        raise RunFileError("a scenario of the run file is not a JSON object")
    name = text_field(entry, "name")
    try:
        scenario = CollectedScenario(
            name=name,
            outcome=text_field(entry, "outcome"),
            skip_reason=optional_text_field(entry, "skip_reason"),
            agent_log=optional_text_field(entry, "agent_log"),
            script_exit=int_field(entry, "script_exit"),
            seconds=int_field(entry, "seconds"),
            note=optional_text_field(entry, "note"),
            sidecar=None if entry.get("sidecar") is None else text_field(entry, "sidecar"),
            catalog_expect=optional_text_field(entry, "catalog_expect"),
            alerts=lines_field(entry, "alerts"),
            script_failures=lines_field(entry, "script_failures"),
        )
    except RunFileError as err:
        raise RunFileError(f"scenario {name}: {err}") from err
    if scenario.outcome not in OUTCOMES:
        raise RunFileError(f"scenario {name}: outcome {json.dumps(scenario.outcome)} is not one of {', '.join(OUTCOMES)}")
    return scenario


def text_field(fields: dict, key: str) -> str:
    value = fields.get(key)
    if not isinstance(value, str):
        raise RunFileError(f"`{key}` is {json.dumps(value)}, not a string")
    return value


def optional_text_field(fields: dict, key: str) -> str:
    """A string a runner may leave out or set to null: "" then."""
    return "" if fields.get(key) is None else text_field(fields, key)


def int_field(fields: dict, key: str) -> int:
    value = fields.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise RunFileError(f"`{key}` is {json.dumps(value)}, not a whole number")
    return value


def list_field(fields: dict, key: str) -> list:
    value = fields.get(key)
    if not isinstance(value, list):
        raise RunFileError(f"`{key}` is {json.dumps(value)}, not a list")
    return value


def lines_field(fields: dict, key: str) -> tuple[str, ...]:
    lines = list_field(fields, key)
    if not all(isinstance(line, str) for line in lines):
        raise RunFileError(f"`{key}` holds something other than strings")
    return tuple(lines)


def optional_lines_field(fields: dict, key: str) -> tuple[str, ...] | None:
    return None if fields.get(key) is None else lines_field(fields, key)


def texts_by_name(fields: dict, key: str) -> dict[str, str]:
    value = fields.get(key)
    if not isinstance(value, dict) or not all(isinstance(text, str) for text in value.values()):
        raise RunFileError(f"`{key}` is not an object of strings")
    return dict(value)


def optional_texts_by_name(fields: dict, key: str) -> dict[str, str] | None:
    return None if fields.get(key) is None else texts_by_name(fields, key)
