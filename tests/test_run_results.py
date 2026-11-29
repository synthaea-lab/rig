"""Unit tests of the run file: tools/run_results.py reads what both runners write
(python rig.py check runs them).

The bash runner builds its JSON with runner/lib/json.sh, the PowerShell runner with
ConvertTo-Json; each writer is run here on awkward input and read back by the host's reader.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.judge import ERROR, FAIL, judge_scenario  # noqa: E402
from tools.run_results import RUN_FILE_FORMAT, RunFileError, parse_run  # noqa: E402

RIG = Path(__file__).resolve().parent.parent

SCENARIO = {"name": "argv", "outcome": "ran", "skip_reason": "", "agent_log": "/r/argv/agent.log", "script_exit": 0,
            "seconds": 13, "note": "", "sidecar": "expected_detections:\n  - technique: T1059.004\n",
            "alerts": ['{"technique":"T1059.004","message":"m"}'], "script_failures": []}
RUN = {"format": RUN_FILE_FORMAT, "report": "2026-11-28-debian12", "machine": "debian12", "hostname": "synthaea-debian12",
       "os": "Debian GNU/Linux 12 (bookworm)", "runtime_pinned_from": "",
       "kernel": {"release": "6.1.0-17-amd64", "arch": "x86_64", "lsms": "apparmor", "libc": "glibc 2.36"},
       "build": {"agent_bin": "/a/agent", "build_seconds": "61"}, "sources_at_run": "agent 1a2b",
       "agent_status": ["[OK]   privileges: uid=0"], "agent_warnings": [], "started": "2026-11-28 22:37",
       "seconds": 264, "content": "rules/", "run_dir": "/r", "scenarios": [SCENARIO]}


def run_text(**changes: object) -> str:
    return json.dumps({**RUN, **changes})


class ReadsARunFile(unittest.TestCase):
    def test_reads_the_facts_and_the_scenarios(self) -> None:
        run = parse_run(run_text())
        self.assertEqual((run.report, run.seconds, run.os_build), (RUN["report"], 264, None))
        self.assertEqual(run.agent_status, ("[OK]   privileges: uid=0",))
        [scenario] = run.scenarios
        self.assertEqual((scenario.name, scenario.alerts, scenario.catalog_expect), ("argv", (SCENARIO["alerts"][0],), ""))

    def test_reads_the_byte_order_mark_windows_powershell_writes(self) -> None:
        self.assertEqual(parse_run("\ufeff" + run_text()).machine, "debian12")

    def test_facts_one_guest_lacks_may_be_left_out(self) -> None:
        fields = {key: value for key, value in RUN.items() if key not in ("kernel", "agent_status", "agent_warnings")}
        run = parse_run(json.dumps({**fields, "os_build": {"version": "10.0.26200", "arch": "AMD64"}}))
        self.assertEqual((run.kernel, run.agent_status, run.agent_warnings), (None, None, None))

    def test_another_format_is_refused(self) -> None:
        with self.assertRaisesRegex(RunFileError, "format 2, this judge reads format 1"):
            parse_run(run_text(format=2))

    def test_a_missing_field_is_named(self) -> None:
        with self.assertRaisesRegex(RunFileError, "`started` is null, not a string"):
            parse_run(run_text(started=None))

    def test_a_scenario_field_of_the_wrong_type_names_the_scenario(self) -> None:
        with self.assertRaisesRegex(RunFileError, "scenario argv: `script_exit` is \"0\", not a whole number"):
            parse_run(run_text(scenarios=[{**SCENARIO, "script_exit": "0"}]))

    def test_an_unknown_outcome_is_refused(self) -> None:
        with self.assertRaisesRegex(RunFileError, "outcome \"passed\" is not one of"):
            parse_run(run_text(scenarios=[{**SCENARIO, "outcome": "passed"}]))

    def test_text_that_is_not_json_is_refused(self) -> None:
        with self.assertRaisesRegex(RunFileError, "not JSON"):
            parse_run("REPORT: /r.md")


@unittest.skipUnless(shutil.which("bash"), "no bash")
class BashWriter(unittest.TestCase):
    """runner/lib/json.sh, as run-scenarios.sh calls it."""

    def bash(self, script: str, stdin: str = "") -> object:
        # Bytes, not text: on a Windows host Python would write every "\n" as "\r\n", which no
        # Linux guest, where the runner runs, ever hands it.
        done = subprocess.run([shutil.which("bash"), "-c", f". runner/lib/json.sh; {script}"], cwd=RIG, check=True,
                              input=stdin.encode("utf-8"), capture_output=True, env={"LC_ALL": "C.UTF-8"})
        return json.loads(done.stdout.decode("utf-8"))

    def test_a_string_keeps_quotes_backslashes_tabs_newlines_and_utf8(self) -> None:
        text = 'C:\\a "b"\t— c\nd'
        self.assertEqual(self.bash('json_string "$(cat)"', text), text)

    def test_a_string_drops_the_other_control_characters(self) -> None:
        self.assertEqual(self.bash('json_string "$(cat)"', "\x1b[31mred\x1b[0m\x7f"), "[31mred[0m")

    def test_lines_skip_the_empty_ones_and_keep_a_last_line_without_newline(self) -> None:
        self.assertEqual(self.bash("json_lines", '{"technique":"T1"}\n\nlast'), ['{"technique":"T1"}', "last"])
        self.assertEqual(self.bash("json_lines", ""), [])

    def test_a_missing_file_is_no_lines_and_no_text(self) -> None:
        self.assertEqual(self.bash("json_file_lines /nonexistent"), [])
        self.assertIsNone(self.bash("json_file_text /nonexistent"))

    def test_build_info_pairs_keep_an_equals_sign_in_the_value(self) -> None:
        self.assertEqual(self.bash("json_pairs", "agent_bin=/a b/agent\nrustc=rustc 1.99 (x=y)"),
                         {"agent_bin": "/a b/agent", "rustc": "rustc 1.99 (x=y)"})

    def test_an_object_of_encoded_values_reads_as_a_scenario(self) -> None:
        scenario = self.bash(
            'json_object name "$(json_string argv)" outcome "$(json_string ran)" skip_reason "$(json_string "")" '
            'script_exit 1 seconds 13 note "$(json_string "a | note")" agent_log "$(json_string /r/agent.log)" '
            'sidecar "$(json_string "$(printf "expected_detections:\\n  - technique: T1\\n")")" '
            'alerts "$(printf "%s\\n" "{\\"technique\\":\\"T1\\"}" | json_lines)" '
            'script_failures "$(printf "FAIL: no marker\\n" | json_lines)"')
        run = parse_run(json.dumps({**RUN, "scenarios": [scenario]}))
        self.assertEqual(judge_scenario(run.scenarios[0]).detail, "script exited 1\n\nScenario output:\n\n    FAIL: no marker")


@unittest.skipUnless(shutil.which("pwsh"), "no pwsh")
class PowerShellWriter(unittest.TestCase):
    """runner/run-scenarios.ps1's own functions, through tests/print-ps-run-file.ps1."""

    def test_the_run_file_it_writes_reads_back_whole(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rig-ps-run-") as scratch:
            out = Path(scratch) / "run.json"
            subprocess.run([shutil.which("pwsh"), "-NoProfile", "-NonInteractive", "-File",
                            str(RIG / "tests" / "print-ps-run-file.ps1"), "-Out", str(out)], cwd=RIG, check=True)
            run = parse_run(out.read_text(encoding="utf-8"))
        self.assertEqual((run.os_build, run.kernel, run.content), ({"version": "10.0.26200", "arch": "AMD64"}, None, "rules\\"))
        self.assertEqual(run.build, {"agent_bin": "C:\\a\\agent.exe", "source": "agent 1a2b", "rustc": "rustc 1.99.1 (x=y)"})
        ran, quiet = run.scenarios
        self.assertEqual(ran.alerts, ('{"technique":"T1059.001","message":"C:\\\\a \\"b\\" — <c>"}',))
        self.assertEqual((ran.script_failures, ran.note, ran.catalog_expect), (("FAIL: no marker", "ERROR x"), "a note", "-"))
        self.assertEqual(judge_scenario(ran).status, ERROR)
        self.assertEqual((quiet.sidecar, quiet.alerts, quiet.script_failures, quiet.note), (None, (), (), ""))
        verdict = judge_scenario(quiet)
        self.assertEqual((verdict.status, verdict.detail), (FAIL, "T1197 fired 0×, needs ≥1"))


if __name__ == "__main__":
    unittest.main()
