# Machine matrix

The targets the rig must be able to produce, and what each one proves about the agent. How
to boot a row (the box per provider, its provisioning) is in
[`machines.json`](../machines.json); its `matrix` field names a row of the table below, so
keep the row names stable. [machines.md](machines.md) describes the catalog.

## Why a matrix

The agent's Linux sensors are eBPF programs driven by tracepoints and BPF-LSM hooks. Parent
lineage comes from `sched_process_fork` fields, the executed image from
`sched_process_exec`, and the command line from `/proc/<pid>/cmdline` read in user space, so
there is no table of per-kernel `task_struct` offsets to maintain. Every kernel is still a
portability test case: the tracepoint record layout, `__data_loc` string handling, the BTF
available at load time and the verifier's rules all drift across versions. The
`sched_process_fork` layout, for one, carries `comm` inline on 6.8 and 6.12 kernels and as
a `__data_loc` field on newer ones. The C library matters too: the agent links a prebuilt
ONNX Runtime that needs a recent glibc and libstdc++, and musl is a separate build.

On Windows the sensors are ETW consumers, the Event Log and a few socket and service APIs,
so the rows are about Windows SKUs rather than kernels.

## Targets

| Row (`matrix`) | Machine | Family | Kernel | Proves |
| --- | --- | --- | --- | --- |
| `ubuntu-24.04` | `ubuntu2404` | Debian | 6.8 | The primary development and validation target |
| `ubuntu-22.04` | `ubuntu2204` | Debian | 5.15 | The oldest supported LTS kernel, with the strictest verifier of the Debian family |
| `debian-12` | Validated on libvirt (`generic/debian12`, kernel 6.1.0-17), built with `--ort-compat`. 2026-11-08: 7 eBPF programs accepted, 15 scenarios. 2026-11-27: 15 programs, 21 scenarios, two failing (`argv`, `response`). 2026-11-28, agent `3ab443c2`: 20 pass, 1 skipped (`timestomp-linux` needs kernel 6.3), the same in five consecutive full runs. What changed in between is in the report's commit and in the scenarios' notes: three results used to vary between runs of one build. 2026-11-30, on VirtualBox (Windows 11 Home host, no Hyper-V), agent `8c14a3ad` (the T1547.006 kernel-module rule, and the T1055.008 ptrace rule of agent#441) and scenarios with `kernel-module-load`, `cron-d-write` and `ptrace-inject`: 24 pass, 1 skipped. 2026-12-01, agent `ee3ce051` with the T1055 `process_vm_writev` and T1055.009 `/proc/<pid>/mem` rules, 32 scenarios including `process-vm-write-inject` and `proc-mem-inject`: 31 pass, 1 skipped. Run again the same day on agent `c0a75789` (both rules on main of the day), rules `591b4e2` (the SigmaHQ import) and scenarios with `cron-bypass`, 33 scenarios: 32 pass, 1 skipped, no unexpected alert. Again on agent `ad060391` (the REMOTE-THREAD rule of agent#462 on main with agent#460) with the five scenarios of scenarios#71, 37 scenarios: 36 pass, 1 skipped, judged with the `RESPONSE-POLICY` follow-up of rig#77 | [`reports/2026-11-08-debian12.md`](../reports/2026-11-08-debian12.md), [`reports/2026-11-27-debian12.md`](../reports/2026-11-27-debian12.md), [`reports/2026-11-28-debian12.md`](../reports/2026-11-28-debian12.md), [`reports/2026-11-30-debian12.md`](../reports/2026-11-30-debian12.md), [`reports/2026-12-01-debian12.md`](../reports/2026-12-01-debian12.md) |
| `debian-13` | `debian13` | Debian | 6.12 | The newest Debian kernel |
| `fedora-41` | `fedora41` | RPM | 6.11, 6.17 with updates | The RPM family, SELinux enforcing, a `__data_loc` `sched_process_fork` once updated |
| `rocky-9` | `rocky9` | RPM (RHEL) | 5.14 | The enterprise RHEL-clone baseline; replay only (no LLVM recent enough for the probes) |
| `arch (rolling)` | `arch` | pacman | rolling | Kernel and LLVM drift as it happens |
| `alpine-3.24` | `alpine319` | musl, BusyBox | 6.18 (`virt`) | musl libc and a BusyBox userland instead of glibc and coreutils |
| `windows-11 / windows-10` | `win11`, `win10` | Windows client | | ETW sensors on client SKUs |
| `windows-server` | `winserver` | Windows server | | ETW sensors on server SKUs |
| `macos` | none | macOS | | EndpointSecurity sensors; real hardware or a local hypervisor, no Vagrant box |

The Alpine row targets 3.24, but the newest Alpine Vagrant box is `generic/alpine319`
(3.19, kernel 6.6). The row is about musl and BusyBox, not a kernel version, so the older
box still covers it.

## Validation status

A row is validated when the agent built in the guest, `agent status` loaded every eBPF
program through that kernel's verifier, and scenarios ran. Evidence is a report committed
under [`reports/`](../reports/) ([reports.md](reports.md#recording-a-result)).

| Row | Status | Evidence |
| --- | --- | --- |
| `debian-12` | Validated on libvirt (`generic/debian12`), built with `--offline` and `--ort-compat`: 7 eBPF programs accepted, the 15 default scenarios run (`timestomp-linux` skipped below 6.3). Run again on 2026-11-27 with `--ort-compat`: 15 programs accepted, 21 scenarios, the same two failures (`argv`, `response`). On 2026-11-28, with the `argv` scenario corrected: 13 pass, 7 with alerts beyond the expected ones, none failing. `response`, `beacon` and `profile-d-write` changed result between runs of the same day with no change to their code paths, so they depend on timing | [`reports/2026-11-08-debian12.md`](../reports/2026-11-08-debian12.md), [`reports/2026-11-27-debian12.md`](../reports/2026-11-27-debian12.md), [`reports/2026-11-28-debian12.md`](../reports/2026-11-28-debian12.md) |
| `ubuntu-24.04` | Validated on Hyper-V before the current runner existed: programs accepted, argv and lineage checks passed | No report committed |
| `debian-13` | Same as `ubuntu-24.04` | No report committed |
| `fedora-41` | Validated on Hyper-V on kernel 6.17.7: native build with clang/LLVM 19, programs accepted, lineage and argv checks on a `__data_loc` `sched_process_fork`, packaged service running under SELinux enforcing with no AVC denial | No report committed |
| `arch (rolling)` | Validated on kernel 7.2: the beacon scenario fired end to end | No report committed |
| `ubuntu-22.04` | Not validated; the `--ort-compat` route for this release is untested | |
| `rocky-9`, `alpine-3.24` | Not validated with the rig | |
| `windows-11` | Validated on libvirt (`gusztavvargadr/windows-11`, build 26200) on 2026-11-28, agent `94ae6444`: the agent builds in the guest and the nine default scenarios pass, read from their sidecars (credential-hive save, shadow-copy deletion, local admin add, LSASS open and remote task and service creation added on 28 and 29 November). Six runs in a row passed after agent#412, three of them right after a fresh boot; before it, Windows' own services and maintenance tasks raised extra alerts after a boot. The opt-in scenarios (`bits-job`, `windows-container`) were not run. Runs between the first and the stale-build fix may have tested an older binary ([windows.md](windows.md#three-things-the-rig-works-around)). 2026-11-30, on VirtualBox (Windows 11 Home host, no Hyper-V), agent `f58fe80a` (the LSASS token grading, agent#439): the nine pass. 2026-12-01, agent `37cbc7cd` (main with the two Linux injection rules), rules `591b4e2` (the SigmaHQ import), scenarios `09cb1cf` (with `ppid-spoof`, the padded schtasks date and the T1490 Sigma expectation of scenarios#70): the ten pass. Run again the same day on agent `8bd29714` (the REMOTE-THREAD rule, agent#462) with `remote-thread-inject`, 11 scenarios: 10 pass and one transient `T1059` self-spawn of `taskhostw.exe` in `service-install-persistence`, which passed when re-run alone | [`reports/2026-11-28-win11.md`](../reports/2026-11-28-win11.md), [`reports/2026-11-30-win11.md`](../reports/2026-11-30-win11.md), [`reports/2026-12-01-win11.md`](../reports/2026-12-01-win11.md) |
| `windows-10`, `windows-server` | Not run | |

A row without a committed report should be re-run with `python3 rig.py run <machine>` before
a result is quoted, and the report committed.

## Changing the matrix

This page comes first: a new target is added here, with what it proves, and only then to
`machines.json` ([machines.md](machines.md#adding-a-machine)). A validation worth recording
here cites its committed report.
