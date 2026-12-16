"""The one judge of a scenario run: what each scenario expects, and its verdict.

The verdicts are README.md's results table, applied in this order (docs/scenario-runs.md,
"Judging"):

    SKIP        the runner skipped the scenario: the guest lacks something it needs
    ERROR       the agent did not start
    FAIL        an expected technique fired fewer than min_count or more than
                min_count + tolerance times
    ERROR       otherwise, the scenario script exited non-zero
    UNEXPECTED  otherwise, a technique fired that the scenario does not expect
    PASS        otherwise

Follow-ups (FOLLOW_UPS: the escalation record the agent adds on top of detections, and the
response posture it records at start) are listed apart and never judged, unless the scenario
expects them. The ML signals (ML_SIGNALS: the agent's non-blocking `ML_BEHAVIOR` score) are
listed with them on a scenario that expects detections, and judged like any technique on one
that expects none: a benign scenario must raise nothing, the model included. Both runners'
results go through this module, on the host, so a Linux and a Windows verdict cannot mean
different things.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace

from tools.run_results import AGENT_DID_NOT_START, SKIPPED, CollectedScenario, RunFileError

PASS = "PASS"
UNEXPECTED = "UNEXPECTED"
FAIL = "FAIL"
ERROR = "ERROR"
SKIP = "SKIP"
# The order of the report's tally line.
VERDICTS = (PASS, UNEXPECTED, FAIL, ERROR, SKIP)
# The verdicts that make a run fail. UNEXPECTED does not, on purpose (docs/reports.md).
FAILING = frozenset({FAIL, ERROR})
# RESPONSE-ESCALATE: the escalation record the agent adds on top of detections.
# RESPONSE-POLICY: the response posture the Linux agent records once at every start (agent#460).
FOLLOW_UPS = frozenset({"RESPONSE-ESCALATE", "RESPONSE-POLICY"})
# ML_BEHAVIOR: the T2 model's non-blocking anomaly score on a process (agent#554, on by default on
# Linux). On an attack scenario it fires on the attack's own processes, or on a helper of the
# script, and no sidecar can state how many: listed apart there. On a benign scenario it is a
# false positive like any other alert.
ML_SIGNALS = frozenset({"ML_BEHAVIOR"})

# Every `"technique":"..."` in an alert line counts, as the runners always counted them.
TECHNIQUE_FIELD = re.compile(r'"technique"\s*:\s*"([^"]*)"')


@dataclass(frozen=True)
class Expectation:
    """One expected detection: `technique` must fire min_count to min_count + tolerance times."""

    technique: str
    min_count: int = 1
    tolerance: int = 0

    @property
    def max_count(self) -> int:
        return self.min_count + self.tolerance


# A technique and how many times it fired.
TechniqueCount = tuple[str, int]


@dataclass(frozen=True)
class Verdict:
    """A scenario's verdict, with what it rests on."""

    status: str
    expectations: tuple[Expectation, ...]
    # Each expected technique with its count, in expectation order.
    fired: tuple[TechniqueCount, ...] = ()
    # Every other technique that fired, follow-ups apart, sorted by technique.
    unexpected: tuple[TechniqueCount, ...] = ()
    follow_ups: tuple[TechniqueCount, ...] = ()
    # Why it is not PASS.
    reasons: tuple[str, ...] = ()
    # The script's own FAIL/ERROR lines, kept when it exited non-zero.
    script_output: tuple[str, ...] = ()

    @property
    def detail(self) -> str:
        """Why it is not PASS, then the script's own words, as the report shows them."""
        detail = "; ".join(self.reasons)
        if self.script_output:
            detail += "\n\nScenario output:\n\n" + "\n".join(f"    {line}" for line in self.script_output)
        return detail


def judge_scenario(scenario: CollectedScenario) -> Verdict:
    """The verdict on what the runner collected for `scenario`."""
    expectations = expectations_of(scenario)
    if scenario.outcome == SKIPPED:
        return Verdict(SKIP, expectations, reasons=(scenario.skip_reason,))
    if scenario.outcome == AGENT_DID_NOT_START:
        return Verdict(ERROR, expectations, reasons=(f"agent did not start (see {scenario.agent_log})",))
    verdict = judge_alerts(scenario.alerts, expectations, scenario.script_exit)
    return verdict if scenario.script_exit == 0 else replace(verdict, script_output=scenario.script_failures)


def judge_alerts(alerts: Iterable[str], expectations: Sequence[Expectation], script_exit: int) -> Verdict:
    """The verdict on the alert lines a scenario raised, for a script that exited `script_exit`."""
    raised = count_techniques(alerts)
    fired = tuple((expected.technique, raised[expected.technique]) for expected in expectations)
    count_problems = [problem for expected in expectations
                      if (problem := count_problem(expected, raised[expected.technique])) is not None]
    expected_techniques = {expected.technique for expected in expectations}
    others = sorted((technique, count) for technique, count in raised.items() if technique not in expected_techniques)
    listed_apart = FOLLOW_UPS | ML_SIGNALS if expectations else FOLLOW_UPS
    follow_ups = tuple(other for other in others if other[0] in listed_apart)
    unexpected = tuple(other for other in others if other[0] not in listed_apart)
    exit_reason = [f"script exited {script_exit}"] if script_exit != 0 else []
    return Verdict(verdict_status(bool(count_problems), script_exit, bool(unexpected)), tuple(expectations),
                   fired, unexpected, follow_ups, (*count_problems, *exit_reason))


def verdict_status(counts_out_of_bounds: bool, script_exit: int, others_fired: bool) -> str:
    """The verdict on a scenario that ran, in the order the module docstring states."""
    if counts_out_of_bounds:
        return FAIL
    if script_exit != 0:
        return ERROR
    return UNEXPECTED if others_fired else PASS


def count_techniques(alerts: Iterable[str]) -> Counter[str]:
    """How many times each technique fired in the alert lines."""
    return Counter(technique for alert in alerts for technique in TECHNIQUE_FIELD.findall(alert) if technique)


def count_problem(expected: Expectation, count: int) -> str | None:
    """Why `count` alerts of the expected technique are out of bounds, if they are."""
    if count < expected.min_count:
        return f"{expected.technique} fired {count}×, needs ≥{expected.min_count}"
    if count > expected.max_count:
        return f"{expected.technique} fired {count}×, allows ≤{expected.max_count}"
    return None


def run_failed(verdicts: Iterable[Verdict]) -> bool:
    """Whether a scenario FAILed or ERRORed, which makes `rig.py run` exit 1."""
    return any(verdict.status in FAILING for verdict in verdicts)


def counts_text(counts: Iterable[TechniqueCount]) -> str:
    """`T1059 ×2, T1071 ×1`, as the report and the console show counts."""
    return ", ".join(f"{technique} ×{count}" for technique, count in counts)


# --- expectations -----------------------------------------------------------------------


def expectations_of(scenario: CollectedScenario) -> tuple[Expectation, ...]:
    """What `scenario` must raise: its sidecar's expected_detections, or, for a Windows
    scenario without a sidecar, its catalog's `expect` cell."""
    if scenario.sidecar is not None:
        return sidecar_expectations(scenario.sidecar)
    return catalog_expectations(scenario.catalog_expect)


EXPECTATIONS_BLOCK = re.compile(r"^expected_detections:")
TOP_LEVEL_KEY = re.compile(r"^[^ \t#-]")
# In the order a line is tried: a line naming two keys is read as the first.
SIDECAR_FIELDS = tuple((key, re.compile(key + r":[ \t]*(.*)")) for key in ("technique", "min_count", "tolerance"))
LEADING_NUMBER = re.compile(r"[+-]?\d+")


def sidecar_expectations(text: str) -> tuple[Expectation, ...]:
    """The expected_detections of a sidecar in the documented shape (synthaea-lab/scenarios
    README): the block starts at `expected_detections:` and ends at the next top-level key,
    `#` starts a comment, each `technique:` starts an expectation, and `min_count` and
    `tolerance` default to 1 and 0. It reads what runner/run-scenarios.sh's `expectations`
    reads, which `rig.py check` holds it to; a YAML library would be a dependency."""
    found: list[Expectation] = []
    in_block = False
    for line in text.splitlines():
        if EXPECTATIONS_BLOCK.match(line):
            in_block = True
            continue
        in_block = in_block and not TOP_LEVEL_KEY.match(line)
        field = sidecar_field(line.split("#", 1)[0]) if in_block else None
        if field:
            found = with_sidecar_field(found, *field)
    return tuple(expectation for expectation in found if expectation.technique)


def sidecar_field(line: str) -> tuple[str, str] | None:
    """The key and value a sidecar line sets, if it sets one."""
    for key, pattern in SIDECAR_FIELDS:
        if found := pattern.search(line):
            return key, found.group(1)
    return None


def with_sidecar_field(found: list[Expectation], key: str, value: str) -> list[Expectation]:
    """`found` once the sidecar line `key: value` is read into it."""
    if key == "technique":
        return [*found, Expectation(unquoted(value))]
    if not found:
        return found
    last = found[-1]
    if key == "min_count":
        return [*found[:-1], Expectation(last.technique, leading_number(value), last.tolerance)]
    return [*found[:-1], Expectation(last.technique, last.min_count, leading_number(value))]


def unquoted(value: str) -> str:
    """A sidecar value without its quotes and trailing blanks."""
    value = value.rstrip(" \t")
    value = value[1:] if value[:1] in ("'", '"') else value
    return value[:-1] if value[-1:] in ("'", '"') else value


def leading_number(value: str) -> int:
    """The whole number `value` starts with, 0 when it starts with none (as awk reads it)."""
    number = LEADING_NUMBER.match(value.strip(" \t"))
    return int(number.group()) if number else 0


def catalog_expectations(cell: str) -> tuple[Expectation, ...]:
    """The Windows catalog's `expect` cell: comma-separated technique:min_count:tolerance, or
    `-` for none; a left-out count takes the sidecar default."""
    if cell.strip() in ("", "-"):
        return ()
    return tuple(catalog_expectation(item) for item in cell.split(",") if item.strip())


def catalog_expectation(item: str) -> Expectation:
    technique, *counts = (part.strip() for part in item.split(":"))
    try:
        numbers = [int(count) for count in counts]
    except ValueError as err:
        raise RunFileError(f"the catalog expectation {item.strip()!r} is not technique:min_count:tolerance") from err
    return Expectation(technique, *numbers[:2])
