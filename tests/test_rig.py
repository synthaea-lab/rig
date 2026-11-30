"""Unit tests of rig.py's guest command lines (python rig.py check runs them).

The expected strings for ordinary names are the bytes rig.py sent before Guest existed:
quoting must not change what an ordinary build or run sends to a VM.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import rig  # noqa: E402
from rig import Flag, Guest, LinuxBuildOptions  # noqa: E402

REPORT = "2026-11-28-debian12"
SOURCE = "agent 1a2b3c4, rules 5d6e7f8+dirty, scenarios 9a0b1c2, rig 3d4e5f6"
LINUX = Guest("linux")
WINDOWS = Guest("windows")


class OrdinaryCommandsAreUnchanged(unittest.TestCase):
    def test_linux_build(self) -> None:
        self.assertEqual(
            rig.build_command("debian12", LINUX, SOURCE, LinuxBuildOptions(offline=True, ort="static", ort_compat=True)),
            ["ssh", "debian12", "--command",
             f"SYNTHAEA_SOURCE='{SOURCE}' bash /synthaea/rig/provisioning/agent-build.sh "
             "--ort static --offline --ort-compat"])

    def test_linux_build_defaults(self) -> None:
        self.assertEqual(
            rig.build_command("ubuntu2404", LINUX, SOURCE, LinuxBuildOptions(offline=False, ort="auto", ort_compat=False))[-1],
            f"SYNTHAEA_SOURCE='{SOURCE}' bash /synthaea/rig/provisioning/agent-build.sh --ort auto")

    def test_windows_build(self) -> None:
        self.assertEqual(
            rig.build_command("win11", WINDOWS, SOURCE, LinuxBuildOptions(offline=True, ort="static", ort_compat=True)),
            ["winrm", "win11", "--shell", "powershell", "--command",
             f"try {{ & C:\\synthaea\\rig\\provisioning\\agent-build.ps1 -Source '{SOURCE}' }}"
             " catch { $_ | Out-String | Write-Output; exit 1 }"])

    def test_linux_run(self) -> None:
        self.assertEqual(
            rig.run_command("debian12", LINUX, rig.RunPlan(SOURCE, REPORT + "-partial", ["beacon", "lineage"])),
            ["ssh", "debian12", "--command",
             f"SYNTHAEA_SOURCE='{SOURCE}' bash /synthaea/rig/runner/run-scenarios.sh "
             f"--machine debian12 --report {REPORT}-partial beacon lineage"])

    def test_linux_run_default_scenarios(self) -> None:
        self.assertEqual(
            rig.run_command("debian12", LINUX, rig.RunPlan(SOURCE, REPORT, []))[-1],
            f"SYNTHAEA_SOURCE='{SOURCE}' bash /synthaea/rig/runner/run-scenarios.sh --machine debian12 --report {REPORT}")

    def test_windows_run(self) -> None:
        self.assertEqual(
            rig.run_command("win11", WINDOWS, rig.RunPlan(SOURCE, "2026-11-28-win11-partial", ["bits-job", "windows-container"])),
            ["winrm", "win11", "--shell", "powershell", "--command",
             f"try {{ & C:\\synthaea\\rig\\runner\\run-scenarios.ps1 -Machine win11 -Source '{SOURCE}' "
             "-Report 2026-11-28-win11-partial bits-job windows-container }"
             " catch { $_ | Out-String | Write-Output; exit 1 }"])

    def test_linux_run_on_the_console(self) -> None:
        link = rig.ConsoleLink("https://192.168.121.1:8443", "/tmp/synthaea-console-certs")
        self.assertEqual(
            rig.run_command("debian12", LINUX, rig.RunPlan(SOURCE, REPORT, ["beacon"], link))[-1],
            f"SYNTHAEA_SOURCE='{SOURCE}' bash /synthaea/rig/runner/run-scenarios.sh --machine debian12 --report {REPORT} "
            "--console https://192.168.121.1:8443 /tmp/synthaea-console-certs beacon")

    def test_windows_run_on_the_console(self) -> None:
        link = rig.ConsoleLink("https://192.168.121.1:8443", "C:\\synthaea-rig\\console-certs")
        command = rig.run_command("win11", WINDOWS, rig.RunPlan(SOURCE, "r", [], link))[-1]
        self.assertIn("-Console https://192.168.121.1:8443 -ConsoleCerts C:\\synthaea-rig\\console-certs", command)

    def test_windows_unpack(self) -> None:
        self.assertEqual(
            WINDOWS.command("Expand-Archive", Flag("-Force"), "C:\\synthaea-src.zip", rig.WIN_SRC),
            "Expand-Archive -Force C:\\synthaea-src.zip C:\\synthaea")

    def test_report_fetch(self) -> None:
        self.assertEqual(LINUX.read_file("/home/vagrant/synthaea-rig/reports/20261108-debian12.md"),
                         "cat /home/vagrant/synthaea-rig/reports/20261108-debian12.md")
        self.assertEqual(WINDOWS.read_file("C:\\synthaea-rig\\reports\\20261108-win11.md"),
                         "Get-Content -Raw -Encoding UTF8 C:\\synthaea-rig\\reports\\20261108-win11.md")


class CraftedArgumentsStayOneWord(unittest.TestCase):
    def test_linux_quotes_shell_syntax(self) -> None:
        self.assertEqual(LINUX.invoke("runner/run-scenarios.sh", "a b", "x;reboot", "$(id)"),
                         "bash /synthaea/rig/runner/run-scenarios.sh 'a b' 'x;reboot' '$(id)'")

    def test_linux_quotes_a_single_quote_in_env(self) -> None:
        self.assertEqual(LINUX.invoke("provisioning/agent-build.sh", env={"SYNTHAEA_SOURCE": "it's"}),
                         "SYNTHAEA_SOURCE='it'\"'\"'s' bash /synthaea/rig/provisioning/agent-build.sh")

    def test_windows_doubles_single_quotes(self) -> None:
        self.assertEqual(WINDOWS.invoke("runner/run-scenarios.ps1", Flag("-Source"), "it's; Stop-Computer"),
                         "try { & C:\\synthaea\\rig\\runner\\run-scenarios.ps1 -Source 'it''s; Stop-Computer' }"
                         " catch { $_ | Out-String | Write-Output; exit 1 }")

    def test_windows_doubles_typographic_single_quotes(self) -> None:
        self.assertEqual(WINDOWS.quote("a\u2019b"), "'a\u2019\u2019b'")

    def test_windows_quotes_powershell_syntax(self) -> None:
        for word in ["$env:PATH", "a,b", "@x", "(1)", "a`b", "x|y", "a b", "#c", "", "-Machine"]:
            with self.subTest(word=word):
                self.assertEqual(WINDOWS.quote(word), f"'{word}'")

    def test_linux_quotes_the_empty_word(self) -> None:
        self.assertEqual(LINUX.quote(""), "''")


class GuestBoundaries(unittest.TestCase):
    def test_flags_must_look_like_flags(self) -> None:
        for guest in (LINUX, WINDOWS):
            with self.subTest(guest=guest.os), self.assertRaises(ValueError):
                guest.quote(Flag("--x; reboot"))

    def test_windows_takes_no_env(self) -> None:
        with self.assertRaises(ValueError):
            WINDOWS.invoke("runner/run-scenarios.ps1", env={"SYNTHAEA_SOURCE": SOURCE})

    def test_env_names_are_checked(self) -> None:
        with self.assertRaises(ValueError):
            LINUX.invoke("runner/run-scenarios.sh", env={"A=1 B": "x"})

    def test_unknown_guest_is_an_error(self) -> None:
        with self.assertRaises(rig.RigError):
            Guest.of(rig.Machine(name="bsd14", guest="bsd", matrix="freebsd-14", boxes={}))

    def test_script_paths(self) -> None:
        self.assertEqual(LINUX.script_path("runner/run-scenarios.sh"), "/synthaea/rig/runner/run-scenarios.sh")
        self.assertEqual(WINDOWS.script_path("runner/run-scenarios.ps1"),
                         "C:\\synthaea\\rig\\runner\\run-scenarios.ps1")


class NonAsciiLines(unittest.TestCase):
    def test_numbers_each_line_holding_a_byte_outside_ascii(self) -> None:
        content = "Write-Host 'ok'\r\n# a ’ quote\r\nexit 0\r\n# café\r\n".encode()
        self.assertEqual(rig.non_ascii_lines(content), [2, 4])

    def test_an_ascii_script_has_none(self) -> None:
        self.assertEqual(rig.non_ascii_lines(b"Set-StrictMode -Version Latest\r\n"), [])



class ChangedSourcesAreListedForTheGuest(unittest.TestCase):
    def test_a_first_upload_lists_every_file(self) -> None:
        now = {"agent/a.rs": [10, 1], "rig/rig.py": [20, 2]}
        self.assertEqual(rig.changed_since({}, now), ["agent/a.rs", "rig/rig.py"])

    def test_only_a_file_whose_size_or_time_differs_is_listed(self) -> None:
        sent = {"agent/a.rs": [10, 1], "agent/b.rs": [10, 1], "agent/c.rs": [10, 1]}
        now = {"agent/a.rs": [10, 1], "agent/b.rs": [11, 1], "agent/c.rs": [10, 5], "agent/d.rs": [1, 1]}
        self.assertEqual(rig.changed_since(sent, now), ["agent/b.rs", "agent/c.rs", "agent/d.rs"])

    def test_a_file_that_was_deleted_is_not_listed(self) -> None:
        self.assertEqual(rig.changed_since({"agent/gone.rs": [1, 1]}, {}), [])

    def test_a_missing_or_unreadable_record_means_nothing_was_sent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(rig.read_stamps(Path(tmp) / "absent.json"), {})
            broken = Path(tmp) / "broken.json"
            broken.write_text("{not json", encoding="utf-8")
            self.assertEqual(rig.read_stamps(broken), {})


class ReportNames(unittest.TestCase):
    def test_a_run_of_the_default_set_is_the_days_full_report(self) -> None:
        self.assertEqual(rig.report_name("debian12", [], date(2026, 11, 28)), "2026-11-28-debian12")

    def test_a_run_of_named_scenarios_is_partial(self) -> None:
        self.assertEqual(rig.report_name("win11", ["lsass-open"], date(2026, 11, 28)), "2026-11-28-win11-partial")


class MachineReports(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory(prefix="rig-reports-")
        self.addCleanup(scratch.cleanup)
        self.dir = Path(scratch.name)
        patcher = mock.patch.object(rig, "REPORTS", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name: str, mtime: int) -> Path:
        path = self.dir / name
        path.write_text("# report\n", encoding="utf-8")
        os.utime(path, (mtime, mtime))
        return path

    def test_lists_a_machines_full_and_partial_reports_newest_first(self) -> None:
        full = self.write("2026-11-28-win11.md", 100)
        partial = self.write("2026-11-28-win11-partial.md", 200)
        self.write("2026-11-28-debian12.md", 300)
        self.assertEqual(rig.machine_reports("win11"), [partial, full])

    def test_without_a_machine_lists_every_report(self) -> None:
        reports = [self.write("2026-11-28-win11.md", 100), self.write("2026-11-28-debian12-partial.md", 200)]
        self.assertEqual(rig.machine_reports(None), reports[::-1])



class JudgeCommand(unittest.TestCase):
    """`rig.py judge <run.json>`: the report of a run file a runner wrote, on stdout."""

    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory(prefix="rig-judge-")
        self.addCleanup(scratch.cleanup)
        self.run_file = Path(scratch.name) / "run.json"

    def judge(self, raised: list[str]) -> tuple[int, str]:
        scenario = {"name": "beacon", "outcome": "ran", "script_exit": 0, "seconds": 9,
                    "sidecar": "expected_detections:\n  - technique: T1571\n",
                    "alerts": [json.dumps({"technique": technique, "message": "m"}) for technique in raised],
                    "script_failures": []}
        self.run_file.write_text(json.dumps({
            "format": 1, "report": "20261108T183855Z-debian12", "machine": "debian12", "hostname": "h", "os": "Debian",
            "build": {}, "sources_at_run": "rig 1a2b", "started": "2026-11-08 18:38", "seconds": 9, "content": "rules/",
            "run_dir": "/r", "scenarios": [scenario]}), encoding="utf-8")
        with redirect_stdout(StringIO()) as out:
            rc = rig.cmd_judge(str(self.run_file))
        return rc, out.getvalue()

    def test_prints_the_report_and_exits_0_when_nothing_failed(self) -> None:
        rc, report = self.judge(["T1571"])
        self.assertEqual(rc, 0)
        self.assertTrue(report.startswith("# Lab run: 20261108T183855Z-debian12\n"))
        self.assertIn("| `beacon` | PASS |", report)

    def test_exits_1_when_a_scenario_failed(self) -> None:
        self.assertEqual(self.judge([])[0], 1)

    def test_a_missing_run_file_cannot_run(self) -> None:
        with self.assertRaises(rig.RigError) as raised:
            rig.cmd_judge(str(self.run_file))
        self.assertEqual(raised.exception.exit_code, 2)

    def test_a_run_file_that_names_a_path_is_not_written_to_reports(self) -> None:
        run = rig.read_run_file(json.dumps({
            "format": 1, "report": "../escape", "machine": "m", "hostname": "h", "os": "o", "build": {},
            "sources_at_run": "", "started": "", "seconds": 0, "content": "", "run_dir": "", "scenarios": []}), "test")
        with self.assertRaisesRegex(rig.RigError, "not a file name"):
            rig.write_report(run, [])


if __name__ == "__main__":
    unittest.main()
