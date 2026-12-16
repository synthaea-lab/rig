"""Unit tests of the judge, tools/judge.py (python rig.py check runs them).

The verdict cases in tests/judge/ are the golden ones: each was the bash runner's verdict
when it still judged, and is now the judge's. The other tests take every verdict to its
bounds on a sidecar of their own.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.judge import (  # noqa: E402
    ERROR,
    FAIL,
    PASS,
    SKIP,
    UNEXPECTED,
    Expectation,
    Verdict,
    catalog_expectations,
    counts_text,
    judge_alerts,
    judge_scenario,
    run_failed,
    sidecar_expectations,
)
from tools.run_results import AGENT_DID_NOT_START, RAN, SKIPPED, CollectedScenario, RunFileError  # noqa: E402

TESTS = Path(__file__).resolve().parent
SIDECAR_FIXTURES = TESTS / "sidecars"
VERDICT_CASES = TESTS / "judge"

# T1059 must fire 2 or 3 times, T1486 exactly once.
SIDECAR = """name: bounds
expected_detections:
  - technique: "T1059"
    min_count: 2
    tolerance: 1
  - technique: T1486
"""


def alerts(*techniques: str) -> list[str]:
    """One alert line per technique given, in the agent's NDJSON shape."""
    return [json.dumps({"ts": "2026-11-28T22:37:00Z", "technique": technique, "message": f"alert {index}"})
            for index, technique in enumerate(techniques)]


def scenario(outcome: str = RAN, script_exit: int = 0, raised: tuple[str, ...] = (), **fields: object) -> CollectedScenario:
    collected = {"name": "bounds", "outcome": outcome, "skip_reason": "", "agent_log": "/r/bounds/agent.log",
                 "script_exit": script_exit, "seconds": 7, "note": "", "sidecar": SIDECAR, "catalog_expect": "",
                 "alerts": tuple(alerts(*raised)), "script_failures": ()}
    return CollectedScenario(**{**collected, **fields})


def verdict_lines(verdict: Verdict) -> list[str]:
    """A verdict in the five `key=value` lines of a tests/judge `verdict` file."""
    return [f"status={verdict.status}", f"fired={counts_text(verdict.fired)}",
            f"unexpected={counts_text(verdict.unexpected)}", f"follow_ups={counts_text(verdict.follow_ups)}",
            f"detail={verdict.detail}"]


def stated(lines: list[str], key: str) -> str:
    prefix = f"# {key}: "
    return next(line[len(prefix):].strip() for line in lines if line.startswith(prefix))


class VerdictCases(unittest.TestCase):
    def test_each_case_gets_its_stated_verdict(self) -> None:
        cases = sorted(case for case in VERDICT_CASES.iterdir() if case.is_dir())
        self.assertGreater(len(cases), 10)
        for case in cases:
            with self.subTest(case=case.name):
                lines = (case / "verdict").read_text(encoding="utf-8").splitlines()
                sidecar = (SIDECAR_FIXTURES / stated(lines, "sidecar")).read_text(encoding="utf-8")
                snapshot = case / "alerts.ndjson"
                raised = snapshot.read_text(encoding="utf-8").splitlines() if snapshot.exists() else []
                verdict = judge_alerts(raised, sidecar_expectations(sidecar), int(stated(lines, "rc")))
                self.assertEqual(verdict_lines(verdict), [line for line in lines if not line.startswith("#")])


class Bounds(unittest.TestCase):
    def judge(self, *raised: str, script_exit: int = 0) -> Verdict:
        return judge_scenario(scenario(script_exit=script_exit, raised=raised))

    def test_every_technique_at_min_count_passes(self) -> None:
        verdict = self.judge("T1059", "T1059", "T1486")
        self.assertEqual((verdict.status, verdict.detail), (PASS, ""))
        self.assertEqual(verdict.fired, (("T1059", 2), ("T1486", 1)))

    def test_min_count_plus_tolerance_passes(self) -> None:
        self.assertEqual(self.judge("T1059", "T1059", "T1059", "T1486").status, PASS)

    def test_one_over_min_count_plus_tolerance_fails(self) -> None:
        verdict = self.judge("T1059", "T1059", "T1059", "T1059", "T1486")
        self.assertEqual((verdict.status, verdict.detail), (FAIL, "T1059 fired 4×, allows ≤3"))

    def test_one_under_min_count_fails(self) -> None:
        verdict = self.judge("T1059", "T1486")
        self.assertEqual((verdict.status, verdict.detail), (FAIL, "T1059 fired 1×, needs ≥2"))

    def test_a_technique_not_expected_is_unexpected(self) -> None:
        verdict = self.judge("T1059", "T1059", "T1486", "T9999", "BAYES")
        self.assertEqual(verdict.status, UNEXPECTED)
        self.assertEqual(verdict.unexpected, (("BAYES", 1), ("T9999", 1)))

    def test_follow_ups_are_listed_apart_and_never_judged(self) -> None:
        verdict = self.judge("T1059", "T1059", "T1486", "RESPONSE-ESCALATE", "RESPONSE-ESCALATE")
        self.assertEqual((verdict.status, verdict.unexpected), (PASS, ()))
        self.assertEqual(verdict.follow_ups, (("RESPONSE-ESCALATE", 2),))

    def test_the_response_posture_recorded_at_start_is_a_follow_up(self) -> None:
        verdict = self.judge("T1059", "T1059", "T1486", "RESPONSE-POLICY")
        self.assertEqual((verdict.status, verdict.unexpected), (PASS, ()))
        self.assertEqual(verdict.follow_ups, (("RESPONSE-POLICY", 1),))

    def test_ml_behavior_on_a_scenario_that_expects_detections_is_listed_apart(self) -> None:
        verdict = self.judge("T1059", "T1059", "T1486", "ML_BEHAVIOR", "ML_BEHAVIOR")
        self.assertEqual((verdict.status, verdict.unexpected), (PASS, ()))
        self.assertEqual(verdict.follow_ups, (("ML_BEHAVIOR", 2),))

    def test_ml_behavior_on_a_benign_scenario_is_unexpected(self) -> None:
        verdict = judge_alerts(alerts("ML_BEHAVIOR", "RESPONSE-POLICY"), (), 0)
        self.assertEqual(verdict.status, UNEXPECTED)
        self.assertEqual((verdict.unexpected, verdict.follow_ups), ((("ML_BEHAVIOR", 1),), (("RESPONSE-POLICY", 1),)))

    def test_ml_behavior_the_sidecar_expects_is_judged(self) -> None:
        expected = sidecar_expectations("expected_detections:\n  - technique: ML_BEHAVIOR\n    min_count: 2\n")
        verdict = judge_alerts(alerts("ML_BEHAVIOR"), expected, 0)
        self.assertEqual((verdict.status, verdict.follow_ups), (FAIL, ()))

    def test_a_follow_up_the_sidecar_expects_is_judged(self) -> None:
        expected = sidecar_expectations("expected_detections:\n  - technique: RESPONSE-ESCALATE\n")
        verdict = judge_alerts(alerts("RESPONSE-ESCALATE", "RESPONSE-ESCALATE"), expected, 0)
        self.assertEqual((verdict.status, verdict.follow_ups), (FAIL, ()))

    def test_a_script_that_exits_non_zero_with_the_counts_met_is_an_error(self) -> None:
        verdict = self.judge("T1059", "T1059", "T1486", "T9999", script_exit=3)
        self.assertEqual((verdict.status, verdict.detail), (ERROR, "script exited 3"))

    def test_a_fail_wins_over_the_script_exit_which_the_detail_adds(self) -> None:
        verdict = self.judge("T1486", script_exit=137)
        self.assertEqual((verdict.status, verdict.detail), (FAIL, "T1059 fired 0×, needs ≥2; script exited 137"))

    def test_the_scripts_own_failure_lines_follow_a_non_zero_exit(self) -> None:
        failed = scenario(script_exit=1, raised=("T1059", "T1059", "T1486"), script_failures=("FAIL: no marker", "ERROR x"))
        self.assertEqual(judge_scenario(failed).detail,
                         "script exited 1\n\nScenario output:\n\n    FAIL: no marker\n    ERROR x")

    def test_the_scripts_failure_lines_are_not_shown_after_a_zero_exit(self) -> None:
        passed = scenario(raised=("T1059", "T1059", "T1486"), script_failures=("ERROR: a line it printed",))
        self.assertEqual(judge_scenario(passed).detail, "")

    def test_a_skipped_scenario_is_a_skip_with_its_reason(self) -> None:
        verdict = judge_scenario(scenario(outcome=SKIPPED, skip_reason="kernel 6.1.0 < 6.3", raised=("T9999",)))
        self.assertEqual((verdict.status, verdict.detail, verdict.fired, verdict.unexpected),
                         (SKIP, "kernel 6.1.0 < 6.3", (), ()))
        self.assertEqual(len(verdict.expectations), 2)

    def test_an_agent_that_did_not_start_is_an_error(self) -> None:
        verdict = judge_scenario(scenario(outcome=AGENT_DID_NOT_START))
        self.assertEqual((verdict.status, verdict.detail), (ERROR, "agent did not start (see /r/bounds/agent.log)"))

    def test_every_technique_field_of_a_line_counts(self) -> None:
        line = '{"technique":"T1059","related":{"technique":"T1059"}}'
        self.assertEqual(judge_alerts([line, *alerts("T1486")], sidecar_expectations(SIDECAR), 0).status, PASS)

    def test_only_fail_and_error_fail_a_run(self) -> None:
        for statuses, failed in (((PASS, UNEXPECTED, SKIP), False), ((PASS, FAIL), True), ((ERROR,), True)):
            with self.subTest(statuses=statuses):
                self.assertEqual(run_failed(Verdict(status, ()) for status in statuses), failed)


class Expectations(unittest.TestCase):
    def test_each_sidecar_fixture_reads_as_stated(self) -> None:
        for fixture in sorted(SIDECAR_FIXTURES.glob("*.yaml")):
            with self.subTest(fixture=fixture.name):
                text = fixture.read_text(encoding="utf-8")
                reads = [line.removeprefix("# reads: ") for line in text.splitlines() if line.startswith("# reads: ")]
                self.assertEqual([f"{e.technique}|{e.min_count}|{e.tolerance}" for e in sidecar_expectations(text)], reads)

    def test_a_windows_scenario_without_a_sidecar_reads_its_catalog_cell(self) -> None:
        self.assertEqual(judge_scenario(scenario(sidecar=None, catalog_expect="T1197:1:0, T1053:2:1")).expectations,
                         (Expectation("T1197", 1, 0), Expectation("T1053", 2, 1)))

    def test_a_catalog_dash_expects_no_alert(self) -> None:
        self.assertEqual(catalog_expectations("-"), ())
        self.assertEqual(judge_scenario(scenario(sidecar=None, catalog_expect="-")).status, PASS)

    def test_a_catalog_count_left_out_takes_the_sidecar_default(self) -> None:
        self.assertEqual(catalog_expectations("T1197"), (Expectation("T1197", 1, 0),))

    def test_a_catalog_count_that_is_not_a_number_is_an_error(self) -> None:
        with self.assertRaisesRegex(RunFileError, "T1197:one"):
            catalog_expectations("T1197:one:0")


if __name__ == "__main__":
    unittest.main()
