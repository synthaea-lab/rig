#!/usr/bin/env python3
"""The Synthaea testing rig: boot a lab VM, build the agent in it, run scenarios, report.

    python rig.py list                          the machine catalog, with this host's boxes
    python rig.py up <machine>                  boot (and on first boot provision) a VM
    python rig.py build <machine> [--offline] [--ort auto|prebuilt|static] [--ort-compat] [--dry-run]
    python rig.py run <machine> [scenario ...] [--dry-run]
                                                run scenarios, copy the report to reports/
    python rig.py report [machine]              print the newest report
    python rig.py down <machine> [--destroy]    halt (or delete) the VM
    python rig.py check                         lint the rig's scripts and scenario catalog

Works the same on Linux (libvirt), Windows (Hyper-V, elevated shell) and Apple Silicon
(QEMU); RIG_PROVIDER overrides the provider. The rig works on its root directory: the
parent of this checkout, holding agent/, rules/ and scenarios/ (server/ optional) next to
rig/. RIG_ROOT (or SYNTHAEA_ROOT) overrides it. README.md is the guide.
"""

from __future__ import annotations

import argparse
import functools
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from tools.riglib import (
    EXIT_FAILED,
    RIG,
    ROOT,
    CheckFailed,
    RigError,
    echo_vagrant,
    provider,
    run_cli,
    vagrant_capture,
    vagrant_env,
    vagrant_run,
    vagrant_stream,
)

MACHINES_JSON = RIG / "machines.json"
REPORTS = RIG / "reports"
# Synced to /synthaea/<name> in Linux guests, uploaded to C:\synthaea\<name> in Windows ones.
SIBLINGS = ["agent", "rules", "scenarios", "server"]
REQUIRED = ["agent", "rules", "scenarios"]
WIN_SRC = "C:\\synthaea"


@dataclass(frozen=True)
class Machine:
    """One machines.json entry, with the fields rig.py uses (the Vagrantfile reads the rest)."""

    name: str
    guest: str
    matrix: str
    boxes: dict[str, str]

    @classmethod
    def from_entry(cls, name: str, entry: dict) -> Machine:
        return cls(name=name, guest=entry["guest"], matrix=entry["matrix"], boxes=dict(entry["boxes"]))


def load_catalog(path: Path) -> dict[str, Machine]:
    """The machines of the catalog at `path`, by name, in its order."""
    entries = json.loads(path.read_text(encoding="utf-8"))["machines"]
    return {name: Machine.from_entry(name, entry) for name, entry in entries.items()}


GUESTS = ("linux", "windows")
# A PowerShell script that throws leaves `vagrant winrm` exiting 0: only an `exit` reaches it.
# So the rig catches the error, prints it as the script would have, and exits 1 itself.
WINDOWS_FAILURE_EXITS_1 = "try {{ {call} }} catch {{ $_ | Out-String | Write-Output; exit 1 }}"
PROVIDERS = ("libvirt", "hyperv", "qemu", "virtualbox")
PROVISION_SUFFIX = {"linux": ".sh", "windows": ".ps1"}
MACHINE_FIELDS = {"guest", "matrix", "primary", "boxes", "provision", "prep", "qemu_ssh_port",
                  "memory_mb", "notes"}
PROVISIONING = RIG / "provisioning"


def catalog_problems(catalog: object) -> list[str]:
    """What is wrong with a parsed machines.json, one line per problem, naming the machine.
    Empty when the catalog holds what the Vagrantfile and rig.py rely on (its `_doc` states it)."""
    if not isinstance(catalog, dict):
        return ["the catalog is not a JSON object"]
    problems = defaults_problems(catalog.get("defaults"))
    entries = catalog.get("machines")
    if not isinstance(entries, dict) or not entries:
        return [*problems, "`machines` is not a non-empty object"]
    ports: dict[int, str] = {}
    for name, entry in entries.items():
        if not isinstance(entry, dict):
            problems.append(f"{name}: not a JSON object")
            continue
        problems += [f"{name}: {problem}" for problem in machine_problems(entry)]
        port = entry.get("qemu_ssh_port")
        if isinstance(port, int) and port in ports:
            problems.append(f"{name}: qemu_ssh_port {port} is already {ports[port]}'s")
        elif isinstance(port, int):
            ports[port] = name
    return problems


def defaults_problems(defaults: object) -> list[str]:
    """`defaults` gives each guest the memory_mb and provision a machine may leave out."""
    if not isinstance(defaults, dict):
        return ["`defaults` is not an object with an entry per guest (linux, windows)"]
    problems = []
    for guest in GUESTS:
        given = defaults.get(guest)
        if not isinstance(given, dict):
            problems.append(f"defaults: no `{guest}` entry")
            continue
        problems += [f"defaults.{guest}: {problem}" for problem in memory_problems(given.get("memory_mb"))]
        problems += [f"defaults.{guest}: {problem}" for problem in provision_problems(given.get("provision"), guest)]
    return problems


def machine_problems(entry: dict) -> list[str]:
    """What is wrong with one `machines` entry, without its name."""
    problems = [f"unknown field `{field}` (known: {', '.join(sorted(MACHINE_FIELDS))})"
                for field in entry if field not in MACHINE_FIELDS]
    guest = entry.get("guest")
    if guest not in GUESTS:
        problems.append(f"guest is {json.dumps(guest)}, not one of {', '.join(GUESTS)}")
    if not isinstance(entry.get("matrix"), str) or not entry["matrix"].strip():
        problems.append("matrix is not a docs/machine-matrix.md row name")
    problems += boxes_problems(entry.get("boxes"))
    if "provision" in entry and guest in GUESTS:
        problems += provision_problems(entry["provision"], guest)
    if "prep" in entry:
        problems += prep_problems(entry["prep"], guest)
    if "memory_mb" in entry:
        problems += memory_problems(entry["memory_mb"])
    if "qemu_ssh_port" in entry:
        problems += port_problems(entry["qemu_ssh_port"])
    return problems


def boxes_problems(boxes: object) -> list[str]:
    """`boxes` maps at least one known Vagrant provider to a box name."""
    if not isinstance(boxes, dict) or not boxes:
        return ["boxes is not a non-empty object of provider: box"]
    problems = [f"unknown provider `{prov}` in boxes (known: {', '.join(PROVIDERS)})"
                for prov in boxes if prov not in PROVIDERS]
    problems += [f"boxes.{prov} is not a box name" for prov, box in boxes.items()
                 if not isinstance(box, str) or not box.strip()]
    return problems


def provision_problems(provision: object, guest: str) -> list[str]:
    """`provision` is a relative / path into a sibling checkout, to a script the guest runs."""
    shape = (f"provision is {json.dumps(provision)}, not a relative / path into a sibling checkout "
             f"({', '.join(SIBLINGS)}) ending in {PROVISION_SUFFIX[guest]}")
    if not isinstance(provision, str):
        return [shape]
    parts = provision.split("/")
    sibling, *path_in_sibling = parts
    if ("\\" in provision or sibling not in SIBLINGS or not path_in_sibling
            or any(part in ("", ".", "..") for part in parts) or not provision.endswith(PROVISION_SUFFIX[guest])):
        return [shape]
    return []


def prep_problems(prep: object, guest: object) -> list[str]:
    """`prep` lists box fix-ups by file name in provisioning/; only Linux guests run them."""
    if guest == "windows":
        return ["prep is set, but Windows guests do not run prep scripts"]
    if not isinstance(prep, list) or not all(isinstance(script, str) for script in prep):
        return ["prep is not a list of script names"]
    return [f"prep script {json.dumps(script)} is not a .sh file in provisioning/" for script in prep
            if "/" in script or "\\" in script or not script.endswith(".sh")
            or not (PROVISIONING / script).is_file()]


def memory_problems(memory: object) -> list[str]:
    if isinstance(memory, bool) or not isinstance(memory, int) or memory <= 0:
        return [f"memory_mb is {json.dumps(memory)}, not a positive whole number"]
    return []


UNPRIVILEGED_PORTS = range(1024, 65536)


def port_problems(port: object) -> list[str]:
    if isinstance(port, bool) or not isinstance(port, int) or port not in UNPRIVILEGED_PORTS:
        return [f"qemu_ssh_port is {json.dumps(port)}, not a port number from 1024 to 65535"]
    return []


def check_catalog(path: Path) -> dict[str, Machine]:
    """The machines of the catalog at `path`, once it holds what the Vagrantfile and rig.py
    rely on; otherwise a RigError listing every problem, so a typo fails here, not at `vagrant up`."""
    try:
        catalog = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as err:
        raise RigError(f"{path.name} does not parse: {err}") from err
    problems = catalog_problems(catalog)
    if problems:
        raise RigError(f"{path.name} is invalid:\n" + "\n".join(f"  {problem}" for problem in problems))
    return load_catalog(path)


@functools.cache
def machines() -> dict[str, Machine]:
    """The rig's machine catalog, read from machines.json once per process."""
    return load_catalog(MACHINES_JSON)


def machine(name: str) -> Machine:
    """Machine `name` of the catalog, which must have a box for this host's provider."""
    catalog, prov = machines(), provider()
    if name not in catalog:
        raise RigError(f"unknown machine '{name}'; known: {' '.join(catalog)}")
    found = catalog[name]
    if prov not in found.boxes:
        raise RigError(f"{name} has no box for the {prov} provider (machines.json); "
                       f"it runs on: {' '.join(found.boxes)}")
    return found


def need_siblings() -> None:
    missing = [p for p in REQUIRED if not (ROOT / p).is_dir()]
    if missing:
        raise RigError(f"{ROOT} has no {', '.join(missing)}: clone them next to rig/ "
                       "(README.md, 'Setup'), or point RIG_ROOT at the directory that has them")


class Flag(str):
    """A command-line switch (`--machine`, `-Source`) that the guest's shell must see bare,
    where every other argument is quoted."""


FLAG = re.compile(r"--?[A-Za-z][A-Za-z0-9-]*")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# What PowerShell reads as one literal bare word: no quotes, $, @, `, braces, parentheses,
# commas, ;, |, &, <, >, # or whitespace, and no leading - (that would be a parameter name).
POWERSHELL_BARE = re.compile(r"[A-Za-z0-9_.:\\/][A-Za-z0-9_.:\\/+-]*")
# PowerShell ends a '...' string at any of these, and reads each one doubled as itself.
POWERSHELL_SINGLE_QUOTES = re.compile("['\u2018\u2019\u201a\u201b]")


@dataclass(frozen=True)
class Guest:
    """A lab VM's shell: bash over ssh in Linux guests, PowerShell over WinRM in Windows ones.
    It builds the one command line vagrant sends, quoting every argument for that shell."""

    os: str

    @classmethod
    def of(cls, target: Machine) -> Guest:
        if target.guest not in ("linux", "windows"):
            raise RigError(f"unknown guest '{target.guest}' in machines.json (linux or windows)")
        return cls(target.guest)

    @property
    def windows(self) -> bool:
        return self.os == "windows"

    def script_path(self, rel: str) -> str:
        """Where the rig's `rel` (a / path in this checkout) is in the guest's copy of it."""
        if self.windows:
            return WIN_SRC + "\\rig\\" + rel.replace("/", "\\")
        return f"/synthaea/rig/{rel}"

    def quote(self, arg: str) -> str:
        """`arg` as one literal word of the guest's shell. A Flag stays bare."""
        if isinstance(arg, Flag):
            if not FLAG.fullmatch(arg):
                raise ValueError(f"not a command-line switch: {arg!r}")
            return str(arg)
        if not self.windows:
            return shlex.quote(arg)
        if POWERSHELL_BARE.fullmatch(arg):
            return arg
        return "'" + POWERSHELL_SINGLE_QUOTES.sub(lambda quote: quote.group() * 2, arg) + "'"

    def command(self, program: str, *args: str, env: dict[str, str] | None = None) -> str:
        """The command line that runs `program` with `args` (and, in Linux guests, `env`)."""
        return self._line([self.quote(program)], args, env)

    def invoke(self, script: str, *args: str, env: dict[str, str] | None = None) -> str:
        """The command line that runs the rig's `script` (bash or PowerShell) with `args`."""
        if not self.windows:
            return self._line(["bash", self.quote(self.script_path(script))], args, env)
        return WINDOWS_FAILURE_EXITS_1.format(call=self._line(["&", self.quote(self.script_path(script))], args, env))

    def _line(self, head: list[str], args: tuple[str, ...], env: dict[str, str] | None) -> str:
        assignments = []
        for key, value in (env or {}).items():
            if self.windows:
                raise ValueError("Windows guest scripts take parameters, not environment variables")
            if not ENV_NAME.fullmatch(key):
                raise ValueError(f"not an environment variable name: {key!r}")
            assignments.append(f"{key}={self.quote(value)}")
        return " ".join([*assignments, *head, *map(self.quote, args)])

    def read_file(self, path: str) -> str:
        """The command line that prints the guest's file `path` (UTF-8)."""
        if self.windows:
            return self.command("Get-Content", Flag("-Raw"), Flag("-Encoding"), "UTF8", path)
        return self.command("cat", path)

    def shell(self, name: str, command: str) -> list[str]:
        """The vagrant arguments that run `command` in machine `name`'s shell."""
        if self.windows:
            return ["winrm", name, "--shell", "powershell", "--command", command]
        return ["ssh", name, "--command", command]


def git(path: Path, *args: str) -> str | None:
    """The stripped output of `git -C path args`, or None when git fails (not a repository,
    no commit yet): callers decide what a missing answer means."""
    res = subprocess.run(["git", "-C", str(path), *args], text=True, capture_output=True, check=False)
    return res.stdout.strip() if res.returncode == 0 else None


def source_info() -> str:
    """What the guest builds and runs: the commit (and a dirty mark) of each checkout.
    It runs two git processes per checkout, so a command computes it once."""
    parts = []
    for name in [*SIBLINGS, "rig"]:
        path = RIG if name == "rig" else ROOT / name
        sha = git(path, "rev-parse", "--short", "HEAD") if path.is_dir() else None
        if sha:
            dirty = "+dirty" if git(path, "status", "--porcelain", "--untracked-files=no") else ""
            parts.append(f"{name} {sha}{dirty}")
    return ", ".join(parts)


def sync(target: Machine) -> None:
    """Pushes the sources: rsync for Linux guests, a zip upload for Windows guests (WinRM)."""
    name, guest = target.name, Guest.of(target)
    if not guest.windows:
        vagrant_run("rsync", name)
        return
    archive = RIG / ".offline" / "synthaea-src.zip"
    archive.parent.mkdir(parents=True, exist_ok=True)
    sent_record = archive.with_name(f"sent-{name}.json")
    stamps = source_stamps()
    changed = changed_since(read_stamps(sent_record), stamps)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, path in source_files():
            zf.write(path, rel)
        zf.writestr(CHANGED_LIST, "".join(f"{rel}\n" for rel in changed))
    vagrant_run("upload", str(archive), "C:/synthaea-src.zip", name)
    vagrant_run(*guest.shell(name, guest.command("Expand-Archive", Flag("-Force"), "C:\\synthaea-src.zip", WIN_SRC)))
    vagrant_run(*guest.shell(name, guest.invoke("provisioning/touch-changed.ps1")))
    sent_record.write_text(json.dumps(stamps), encoding="utf-8")


# The list, in the uploaded zip, of the files whose content changed since the last upload to
# that machine. A zip carries the host's local times and the guest reads them in its own zone
# and against its own clock, so an expanded file can look older than the last build although
# it changed after it; cargo then rebuilds nothing. provisioning/touch-changed.ps1 stamps the
# listed files with the guest's "now", which is the only clock cargo compares against.
CHANGED_LIST = "rig-changed.txt"


def source_files() -> list[tuple[str, Path]]:
    """Every file a Windows guest receives, as (path in the zip, path here)."""
    found = []
    for part in [*SIBLINGS, "rig"]:
        base = RIG if part == "rig" else ROOT / part
        if not base.is_dir():
            continue
        listed = (git(base, "ls-files", "--cached", "--others", "--exclude-standard") or "").splitlines()
        found += [(f"{part}/{rel}", base / rel) for rel in listed if (base / rel).is_file()]
    return found


def source_stamps() -> dict[str, list[int]]:
    """Size and modification time of each source file: what tells a changed file here."""
    return {rel: [path.stat().st_size, path.stat().st_mtime_ns] for rel, path in source_files()}


def read_stamps(record: Path) -> dict[str, list[int]]:
    """The stamps recorded at the last upload to a machine; none when there was no upload."""
    try:
        return json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def changed_since(sent: dict[str, list[int]], now: dict[str, list[int]]) -> list[str]:
    """The files that are new or differ from what was last sent, in a stable order."""
    return sorted(rel for rel, stamp in now.items() if sent.get(rel) != stamp)


# --- commands -------------------------------------------------------------------------


def cmd_list() -> None:
    prov = provider()
    print(f"machines (provider for this host: {prov}; RIG_PROVIDER overrides), root {ROOT}:")
    for name, listed in machines().items():
        box = listed.boxes.get(prov, f"- (no {prov} box)")
        print(f"  {name:<11} {listed.guest:<8} {listed.matrix:<24} {box}")


def cmd_up(name: str) -> None:
    machine(name)
    need_siblings()
    vagrant_run("up", name, "--provider", provider())


@dataclass(frozen=True)
class LinuxBuildOptions:
    """How provisioning/agent-build.sh builds the agent (Windows guests take none of these)."""

    offline: bool
    ort: str
    ort_compat: bool

    def flags(self) -> list[str]:
        return ([Flag("--ort"), self.ort] + ([Flag("--offline")] if self.offline else [])
                + ([Flag("--ort-compat")] if self.ort_compat else []))


def build_command(name: str, guest: Guest, source: str, options: LinuxBuildOptions) -> list[str]:
    """The vagrant arguments that build the agent in the guest; `source` is source_info()."""
    if guest.windows:
        return guest.shell(name, guest.invoke("provisioning/agent-build.ps1", Flag("-Source"), source))
    return guest.shell(name, guest.invoke("provisioning/agent-build.sh", *options.flags(),
                                          env={"SYNTHAEA_SOURCE": source}))


PARTIAL_REPORT_SUFFIX = "-partial"


def report_name(name: str, scenarios: list[str], day: date) -> str:
    """The report's file name, without `.md`, for a run of `scenarios` in machine `name` on
    the host's local `day`: `<day>-<name>` for the default set, `<day>-<name>-partial` for
    named scenarios, so that a partial run never replaces the day's full report
    (docs/reports.md, "Why it is built this way")."""
    full = f"{day.isoformat()}-{name}"
    return full + PARTIAL_REPORT_SUFFIX if scenarios else full


def run_command(name: str, guest: Guest, source: str, report: str, scenarios: list[str]) -> list[str]:
    """The vagrant arguments that run `scenarios` (default: the catalog's) in the guest and
    write the report named `report` (report_name()); `source` is source_info()."""
    if guest.windows:
        return guest.shell(name, guest.invoke("runner/run-scenarios.ps1", Flag("-Machine"), name,
                                              Flag("-Source"), source, Flag("-Report"), report, *scenarios))
    return guest.shell(name, guest.invoke("runner/run-scenarios.sh", Flag("--machine"), name,
                                          Flag("--report"), report, *scenarios,
                                          env={"SYNTHAEA_SOURCE": source}))


def print_dry_run(args: list[str]) -> None:
    echo_vagrant(args)
    print("(dry run: nothing synced or run)")


def cmd_build(name: str, options: LinuxBuildOptions, dry_run: bool = False) -> None:
    target = machine(name)
    guest = Guest.of(target)
    need_siblings()
    args = build_command(name, guest, source_info(), options)
    if dry_run:
        print_dry_run(args)
        return
    sync(target)
    if options.offline and not guest.windows:
        subprocess.run([sys.executable, str(RIG / "tools" / "offline_bundle.py"), "--push", name],
                       check=True, env=vagrant_env())
    vagrant_run(*args)


REPORT_LINE = "REPORT: "


def cmd_run(name: str, scenarios: list[str], dry_run: bool = False) -> int:
    target = machine(name)
    guest = Guest.of(target)
    need_siblings()
    args = run_command(name, guest, source_info(), report_name(name, scenarios, date.today()), scenarios)
    if dry_run:
        print_dry_run(args)
        return 0
    sync(target)
    report = ""

    def note_report(line: str) -> None:
        """Keeps the guest path of the runner's last `REPORT: <path>` line."""
        nonlocal report
        if line.startswith(REPORT_LINE):
            report = line[len(REPORT_LINE):].strip()

    rc = vagrant_stream(*args, on_line=note_report)
    if not report:
        # The runner stopped before its report: keep its exit code, which says whether the
        # guest was not ready (2) or the catalog check failed (1); without one, a run failed.
        raise RigError("the runner wrote no report (see its output above)", rc or EXIT_FAILED)
    print(f"report: {fetch_report(name, guest, report)}")
    return rc


def fetch_report(name: str, guest: Guest, path: str) -> Path:
    """Copies the report at `path` in machine `name` to reports/ (LF line endings)."""
    fetched = vagrant_capture(*guest.shell(name, guest.read_file(path)))
    if fetched.returncode != 0:
        raise RigError(f"could not fetch {path} from {name}: {fetched.stderr.strip()}")
    dest = REPORTS / Path(path.replace("\\", "/")).name
    REPORTS.mkdir(exist_ok=True)
    dest.write_text(fetched.stdout.replace("\r\n", "\n"), encoding="utf-8", newline="\n")
    return dest


def machine_reports(name: str | None) -> list[Path]:
    """The reports of machine `name` (of every machine when None), full and partial, newest first."""
    patterns = [f"*-{name}.md", f"*-{name}{PARTIAL_REPORT_SUFFIX}.md"] if name else ["*-*.md"]
    found = {path for pattern in patterns for path in REPORTS.glob(pattern)}
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def cmd_report(name: str | None) -> None:
    reports = machine_reports(name)
    if not reports:
        raise RigError("no report yet: python rig.py run <machine>")
    print(reports[0].read_text(encoding="utf-8"))
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(reports[0].stat().st_mtime))
    others = f"; others: {', '.join(p.name for p in reports[1:6])}" if len(reports) > 1 else ""
    print(f"({reports[0]}, {stamp}{others})")


def cmd_down(name: str, destroy: bool) -> None:
    machine(name)
    vagrant_run(*(["destroy", "--force", name] if destroy else ["halt", name]))


def cmd_check() -> None:
    """What CI can check without a VM: the unit tests pass, the Python is ruff-clean, every
    PowerShell script is ASCII and parses, shell scripts parse and are shellcheck-clean, the catalogs
    match the scenarios, the two runners read the sidecars alike, run-scenarios.sh judges
    alert snapshots as tests/judge states, every PowerShell script run as a file sets strict
    mode first and no dot-sourced one changes its caller's modes, runner/windows/validate-admin.ps1
    loads its scenarios sibling, reads the agent's output and its phases judge faked hosts as
    stated, runner/LabAgent.ps1 writes the lab config and drives an agent by pid, the scripts
    that share powershell/RigCommon.ps1 load it and get its admin check and summary writer as
    stated, run-scenarios.ps1's functions behave and it binds scenario names to -Names only,
    the Windows provisioning and capture scripts' functions behave under strict mode, and
    vagrant/hyperv/helpers.ps1 names its commands Verb-Noun behind the short aliases."""
    bash = shutil.which("bash")
    if not bash:
        raise RigError("bash is needed for the checks (Git for Windows ships one)")
    try:
        run_checks(bash)
    except subprocess.CalledProcessError as err:
        # A check that runs a script fails through its exit code; bash -n, for one, exits 2 on
        # a syntax error. Whatever the code, a check failed.
        raise CheckFailed(f"{shlex.join(map(str, err.cmd))} exited {err.returncode} (above)") from err


def run_checks(bash: str) -> None:
    """The checks of cmd_check, in order; the first that fails raises."""
    check_unit_tests()
    check_python_lint()
    check_powershell_scripts_ascii()
    check_powershell_scripts_parse()
    scripts = sorted([*RIG.glob("*.sh"), *RIG.glob("*/*.sh"), *RIG.glob("runner/lib/*.sh")])
    for script in scripts:
        subprocess.run([bash, "-n", str(script.relative_to(RIG))], cwd=RIG, check=True)
    try:
        catalog = check_catalog(MACHINES_JSON)
    except RigError as err:
        raise CheckFailed(str(err)) from err
    print(f"rig: {len(scripts)} scripts parse, machines.json is valid ({len(catalog)} machines)", flush=True)
    check_shellcheck_clean(scripts)
    scenarios = ROOT / "scenarios" / "scenarios"
    if scenarios.is_dir():
        subprocess.run([bash, "runner/run-scenarios.sh", "--check", "--scenarios", scenarios.as_posix()],
                       cwd=RIG, check=True)
    else:
        print(f"skipped: no {scenarios} for the runner catalog check")
    check_runner_reads_catalog_as_stated(bash)
    check_runners_read_sidecars_alike(bash, scenarios)
    check_runner_judges_as_stated(bash)
    check_runner_judges_every_sidecar(bash, scenarios)
    check_powershell_strict_mode()
    check_admin_validation_loads_common()
    check_admin_validation_reads_agent_output()
    check_admin_validation_phases()
    check_lab_agent_lifecycle()
    check_rig_common()
    check_powershell_runner_functions()
    check_powershell_runner_binding()
    check_windows_script_functions()
    check_hyperv_helpers()


def check_unit_tests() -> None:
    """The stdlib unittest suites in tests/ (test_*.py) pass."""
    subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "--start-directory", "tests",
                    "--pattern", "test_*.py"], cwd=RIG, check=True)


def check_python_lint() -> None:
    """rig.py, tools/ and tests/ are clean under ruff.toml (the workspace scripts' rule set)."""
    ruff = shutil.which("ruff")
    if not ruff:
        print("skipped: no ruff for the Python lint")
        return
    found = subprocess.run([ruff, "check", "--config", "ruff.toml", "."], cwd=RIG, check=False)
    if found.returncode != 0:
        raise CheckFailed("ruff has findings in the rig's Python (above)")


def check_powershell_scripts_ascii() -> None:
    """Every PowerShell script is ASCII: Windows PowerShell 5.1 reads a file without a BOM in
    the ANSI code page, so a typographic quote or dash changes what the script says."""
    scripts = sorted(RIG.rglob("*.ps1"))
    offenders = [f"{script.relative_to(RIG).as_posix()}:{line_number}"
                 for script in scripts
                 for line_number in non_ascii_lines(script.read_bytes())]
    if offenders:
        raise CheckFailed("non-ASCII characters in PowerShell scripts: " + ", ".join(offenders))
    print(f"rig: {len(scripts)} PowerShell scripts are ASCII", flush=True)


def non_ascii_lines(content: bytes) -> list[int]:
    """The 1-based numbers of the lines of `content` that hold a byte outside ASCII."""
    return [number for number, line in enumerate(content.splitlines(), start=1) if not line.isascii()]


def check_powershell_scripts_parse() -> None:
    """Every PowerShell script parses, tests/ included, as tests/powershell-scripts-parse.ps1 states."""
    run_powershell_test("powershell-scripts-parse.ps1", "PowerShell parse check")


def check_shellcheck_clean(scripts: list[Path]) -> None:
    """Every shell script is shellcheck-clean at its default severity (style and up).
    A finding that is intended carries a `# shellcheck disable=...` with the reason."""
    shellcheck = shutil.which("shellcheck")
    if not shellcheck:
        print("skipped: no shellcheck for the shell script lint")
        return
    found = subprocess.run([shellcheck, *(script.relative_to(RIG).as_posix() for script in scripts)],
                           cwd=RIG, check=False)
    if found.returncode != 0:
        raise CheckFailed("shellcheck has findings in the scripts (above)")
    print(f"rig: {len(scripts)} scripts are shellcheck-clean", flush=True)


CATALOG_FIXTURE = RIG / "tests" / "catalog" / "scenarios.conf"


def check_runner_reads_catalog_as_stated(bash: str) -> None:
    """run-scenarios.sh reads each row of the catalog fixture in tests/catalog as its
    `# reads:` lines state (the columns of runner/scenarios.conf, trimmed, `-` as empty)."""
    command = [bash, "runner/run-scenarios.sh", "--catalog-rows", CATALOG_FIXTURE.as_posix()]
    read = subprocess.run(command, cwd=RIG, check=True, stdout=subprocess.PIPE, encoding="utf-8").stdout.splitlines()
    stated = stated_expectations(CATALOG_FIXTURE)
    if read != stated:
        raise CheckFailed("run-scenarios.sh reads tests/catalog/scenarios.conf otherwise than stated:\n"
                          + "\n".join(f"  reads {line}" for line in read))
    print(f"runner: run-scenarios.sh reads the {len(stated)} catalog fixture rows as stated", flush=True)


SIDECAR_FIXTURES = RIG / "tests" / "sidecars"


def check_runners_read_sidecars_alike(bash: str, scenarios: Path) -> None:
    """run-scenarios.sh and run-scenarios.ps1 each parse the sidecars' expected_detections
    (Linux guests have no pwsh, Windows guests no bash). The bash parser must read what each
    fixture in tests/sidecars states in its `# reads:` lines; where pwsh exists, the
    PowerShell parser must read the same as the bash one from the fixtures and every sidecar."""
    fixtures = sorted(SIDECAR_FIXTURES.glob("*.yaml"))
    sidecars = fixtures + (sorted(scenarios.glob("*.yaml")) if scenarios.is_dir() else [])
    from_bash = {sidecar: bash_expectations(bash, sidecar) for sidecar in sidecars}
    wrong = [f"  {fixture.name}: reads {from_bash[fixture]}, states {stated_expectations(fixture)}"
             for fixture in fixtures if from_bash[fixture] != stated_expectations(fixture)]
    if wrong:
        raise CheckFailed("run-scenarios.sh misreads these sidecar fixtures:\n" + "\n".join(wrong))
    print(f"runners: run-scenarios.sh reads the {len(fixtures)} sidecar fixtures as stated", flush=True)
    pwsh = shutil.which("pwsh")
    if not pwsh:
        print("skipped: no pwsh for the bash/PowerShell sidecar parser parity check")
        return
    from_pwsh = powershell_expectations(pwsh, sidecars)
    drift = [f"  {sidecar.name}: bash {from_bash[sidecar]} vs PowerShell {from_pwsh[sidecar]}"
             for sidecar in sidecars if from_bash[sidecar] != from_pwsh[sidecar]]
    if drift:
        raise CheckFailed("the runners read these sidecars differently:\n" + "\n".join(drift))
    print(f"runners: bash and PowerShell read {len(sidecars)} sidecars alike", flush=True)


def stated_expectations(fixture: Path) -> list[str]:
    """The lines a fixture states with `# reads: ...` (expectations, or catalog rows)."""
    prefix = "# reads: "
    return [line[len(prefix):].strip() for line in fixture.read_text(encoding="utf-8").splitlines()
            if line.startswith(prefix)]


def bash_expectations(bash: str, sidecar: Path) -> list[str]:
    return subprocess.run([bash, "runner/run-scenarios.sh", "--expectations", sidecar.as_posix()],
                          cwd=RIG, check=True, stdout=subprocess.PIPE, encoding="utf-8").stdout.splitlines()


def powershell_expectations(pwsh: str, sidecars: list[Path]) -> dict[Path, list[str]]:
    out = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-File",
                          str(RIG / "tests" / "print-ps-expectations.ps1"), *map(str, sidecars)],
                         cwd=RIG, check=True, stdout=subprocess.PIPE, encoding="utf-8").stdout
    read: dict[Path, list[str]] = {sidecar: [] for sidecar in sidecars}
    for line in out.splitlines():
        path, expectation = line.split("|", 1)
        read[Path(path)].append(expectation)
    return read


JUDGE_FIXTURES = RIG / "tests" / "judge"


def check_runner_judges_as_stated(bash: str) -> None:
    """Golden test of run-scenarios.sh's verdict: each case in tests/judge holds an alerts
    snapshot (alerts.ndjson, absent for none) and a `verdict` file naming the sidecar fixture
    and the script's exit code in `# sidecar:` / `# rc:` lines; its other lines are what
    `run-scenarios.sh --judge` must print."""
    wrong = []
    cases = sorted(case for case in JUDGE_FIXTURES.iterdir() if case.is_dir())
    for case in cases:
        stated = (case / "verdict").read_text(encoding="utf-8").splitlines()
        sidecar = SIDECAR_FIXTURES / stated_value(stated, "sidecar")
        judged = bash_verdict(bash, case / "alerts.ndjson", sidecar, int(stated_value(stated, "rc")))
        if judged != [line for line in stated if not line.startswith("#")]:
            wrong.append(f"  {case.name}: judged {judged}")
    if wrong:
        raise CheckFailed("run-scenarios.sh judges these tests/judge cases otherwise than stated:\n"
                          + "\n".join(wrong))
    print(f"runner: run-scenarios.sh judges the {len(cases)} snapshot fixtures as stated", flush=True)


def check_runner_judges_every_sidecar(bash: str, scenarios: Path) -> None:
    """Each real sidecar's expectations are judged at their bounds: a snapshot with every
    expected technique at min_count passes, one at min_count + tolerance + 1 fails."""
    sidecars = sorted(scenarios.glob("*.yaml")) if scenarios.is_dir() else []
    if not sidecars:
        print(f"skipped: no sidecars in {scenarios} for the runner verdict check")
        return
    wrong = []
    with tempfile.TemporaryDirectory(prefix="rig-judge-") as scratch:
        snapshot = Path(scratch) / "alerts.ndjson"
        for sidecar in sidecars:
            expected = [line.split("|") for line in bash_expectations(bash, sidecar)]
            at_min = {technique: int(min_count) for technique, min_count, _ in expected}
            write_alert_snapshot(snapshot, at_min)
            if verdict_status(bash_verdict(bash, snapshot, sidecar, 0)) != "PASS":
                wrong.append(f"  {sidecar.name}: does not PASS with {at_min}")
            if not expected:
                continue
            over = {technique: int(min_count) + int(tolerance) + 1 for technique, min_count, tolerance in expected}
            write_alert_snapshot(snapshot, over)
            if verdict_status(bash_verdict(bash, snapshot, sidecar, 0)) != "FAIL":
                wrong.append(f"  {sidecar.name}: does not FAIL with {over}")
    if wrong:
        raise CheckFailed("run-scenarios.sh misjudges these sidecars at their bounds:\n" + "\n".join(wrong))
    print(f"runner: run-scenarios.sh judges {len(sidecars)} sidecars at their bounds", flush=True)


def stated_value(lines: list[str], key: str) -> str:
    """The value of a `# key: value` line."""
    prefix = f"# {key}: "
    return next(line[len(prefix):].strip() for line in lines if line.startswith(prefix))


def write_alert_snapshot(path: Path, counts: dict[str, int]) -> None:
    """An alerts snapshot with `count` alerts per technique, in the agent's NDJSON shape."""
    alerts = [json.dumps({"technique": technique, "message": f"alert {index}"}, separators=(",", ":"))
              for technique, count in counts.items() for index in range(count)]
    path.write_text("".join(f"{alert}\n" for alert in alerts), encoding="utf-8", newline="\n")


def bash_verdict(bash: str, snapshot: Path, sidecar: Path, rc: int) -> list[str]:
    command = [bash, "runner/run-scenarios.sh", "--judge", snapshot.as_posix(), sidecar.as_posix(), str(rc)]
    return subprocess.run(command, cwd=RIG, check=True, stdout=subprocess.PIPE, encoding="utf-8").stdout.splitlines()


def verdict_status(verdict: list[str]) -> str:
    return next(line.removeprefix("status=") for line in verdict if line.startswith("status="))


def run_powershell_test(test: str, what: str, *args: str) -> None:
    """Runs tests/`test` with pwsh, or says the `what` check is skipped where there is no pwsh."""
    pwsh = shutil.which("pwsh")
    if not pwsh:
        print(f"skipped: no pwsh for the {what}")
        return
    subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-File", str(RIG / "tests" / test), *args],
                   cwd=RIG, check=True)


def run_powershell_test_with_scenarios(test: str, what: str) -> None:
    """run_powershell_test with `-Root ROOT`, for a test that reads the scenarios sibling, or
    says the `what` check is skipped where that sibling is not checked out."""
    if not (ROOT / "scenarios").is_dir():
        print(f"skipped: no {ROOT / 'scenarios'} for the {what}")
        return
    run_powershell_test(test, what, "-Root", str(ROOT))


def check_admin_validation_loads_common() -> None:
    """runner/windows/validate-admin.ps1 resolves and loads ROOT/scenarios/scenarios/common.ps1."""
    run_powershell_test_with_scenarios("validate-admin-resolves-siblings.ps1",
                                       "runner/windows/validate-admin.ps1 sibling-path check")


def check_powershell_strict_mode() -> None:
    """Every PowerShell script outside tests/ that runs as a file sets strict mode (Latest)
    first, and the dot-sourced ones set neither strict mode nor $ErrorActionPreference in
    their caller's session, as tests/strict-mode.ps1 states."""
    run_powershell_test("strict-mode.ps1", "PowerShell strict-mode check")


def check_admin_validation_reads_agent_output() -> None:
    """runner/windows/validate-admin.ps1 reads alerts and events that leave fields out, under
    strict mode and with the scenarios sibling's common.ps1, as
    tests/validate-admin-agent-output.ps1 states."""
    run_powershell_test_with_scenarios("validate-admin-agent-output.ps1", "runner/windows/validate-admin.ps1 agent-output check")


def check_admin_validation_phases() -> None:
    """The phases of runner/windows/validate-admin.ps1 that are functions record the results
    and make the calls tests/validate-admin-phases.ps1 states, against fakes of the host."""
    run_powershell_test("validate-admin-phases.ps1", "runner/windows/validate-admin.ps1 phase check")


def check_lab_agent_lifecycle() -> None:
    """runner/LabAgent.ps1 writes the lab agent.toml of tests/lab-agent/ (from
    runner/lab-agent.toml.template) and starts, waits for and stops an agent by pid (a fake
    one, where /bin/sh exists)."""
    run_powershell_test("lab-agent.ps1", "runner/LabAgent.ps1 lifecycle check")


def check_rig_common() -> None:
    """The scripts that dot-source powershell/RigCommon.ps1 parse and find it, keep no admin
    check or Say of their own, and its Assert-RigAdministrator and Write-RigSummary behave as
    tests/rig-common.ps1 states."""
    run_powershell_test("rig-common.ps1", "powershell/RigCommon.ps1 check")


def check_powershell_runner_functions() -> None:
    """runner/run-scenarios.ps1's functions count, format and run a scenario as
    tests/run-scenarios-functions.ps1 states."""
    run_powershell_test("run-scenarios-functions.ps1", "runner/run-scenarios.ps1 function check")


def check_powershell_runner_binding() -> None:
    """runner/run-scenarios.ps1 binds the scenario names rig.py passes after -Machine and
    -Source to -Names only, as tests/run-scenarios-binding.ps1 states."""
    run_powershell_test("run-scenarios-binding.ps1", "runner/run-scenarios.ps1 binding check")


def check_windows_script_functions() -> None:
    """The functions of provisioning/agent-build.ps1, provisioning/agent-install.ps1,
    tools/windows/capture-sysmon-etw.ps1 and tools/windows/observe-rdp.ps1 behave under strict
    mode, against faked programs, as tests/windows-script-functions.ps1 states."""
    run_powershell_test("windows-script-functions.ps1", "Windows script function check")


def check_hyperv_helpers() -> None:
    """vagrant/hyperv/helpers.ps1 names its commands Verb-Noun, keeps vup, vssh, ... as their
    aliases and runs the rig.py or vagrant command lines tests/hyperv-helpers.ps1 states."""
    run_powershell_test("hyperv-helpers.ps1", "vagrant/hyperv/helpers.ps1 check")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("up").add_argument("machine")
    p = sub.add_parser("build")
    p.add_argument("machine")
    p.add_argument("--offline", action="store_true", help="vendor crates on the host and push them (slow networks)")
    p.add_argument("--ort", choices=["auto", "prebuilt", "static"], default="auto", help="how ONNX Runtime is linked")
    p.add_argument("--ort-compat", action="store_true", help="Debian 12 / Ubuntu 22.04: newer glibc + libstdc++ first")
    p.add_argument("--dry-run", action="store_true", help="print the guest command instead of syncing and running it")
    p = sub.add_parser("run")
    p.add_argument("machine")
    p.add_argument("scenarios", nargs="*", help="default: every default scenario of runner/scenarios.conf")
    p.add_argument("--dry-run", action="store_true", help="print the guest command instead of syncing and running it")
    sub.add_parser("report").add_argument("machine", nargs="?")
    p = sub.add_parser("down")
    p.add_argument("machine")
    p.add_argument("--destroy", action="store_true", help="delete the VM instead of halting it")
    sub.add_parser("check")
    args = parser.parse_args()

    commands = {
        "list": cmd_list,
        "up": lambda: cmd_up(args.machine),
        "build": lambda: cmd_build(args.machine, LinuxBuildOptions(args.offline, args.ort, args.ort_compat), args.dry_run),
        "run": lambda: cmd_run(args.machine, args.scenarios, args.dry_run),
        "report": lambda: cmd_report(args.machine),
        "down": lambda: cmd_down(args.machine, args.destroy),
        "check": cmd_check,
    }
    return run_cli(commands[args.cmd])


if __name__ == "__main__":
    sys.exit(main())
