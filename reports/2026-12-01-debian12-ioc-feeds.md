# Lab run: 2026-12-01-debian12-ioc-feeds

| | |
| --- | --- |
| Machine | `debian12` (synthaea-debian12), Debian GNU/Linux 13 (trixie) (C/C++ runtime partially upgraded from trixie by ort-compat; os-release follows base-files) |
| Kernel | `6.1.0-17-amd64` (x86_64), LSMs `lockdown,capability,landlock,yama,apparmor,tomoyo,bpf`, glibc 2.41 |
| Agent build | `/synthaea/agent/target/release/agent`, release, ONNX Runtime prebuilt, offline=0, built 2026-12-01T16:51:55Z in 0m35s with rustc 1.99.1 (58cf8f9c3 2026-10-13) |
| Sources at build | agent e3d0ef10, rules 0b71356, scenarios b0f7820, server 71ebe4e, rig 2f18738 |
| Sources at run | agent e3d0ef10, rules 0b71356, scenarios b0f7820, server 71ebe4e, rig 2f18738 |
| eBPF verifier | 15 programs accepted; 0 status check(s) not OK |
| Run | started 2026-12-01 16:52 UTC, 3 scenarios in 0m42s, one standalone agent per scenario, content = `rules/` |

**PASS 3**

| Scenario | Result | Expected (sidecar) | Fired | Unexpected | Time |
| --- | --- | --- | --- | --- | --- |
| `ioc-known-bad-connect` | PASS | IOC ×1 | IOC ×1 | — | 11s |
| `beacon` | PASS | T1071/T1041 ×1, T1571 ×1 | T1071/T1041 ×1, T1571 ×1 | — | 22s |
| `benign-curl-download` | PASS | no alert | — | — | 9s |

## Details

### `ioc-known-bad-connect`: PASS

Follow-up alerts (not judged): RESPONSE-POLICY ×1

Runner note: IOC address match (intel); connects to RFC 5737 203.0.113.10, so it reaches no real host

```
RESPONSE-POLICY  response armed: kill=false quarantine=false; no signed policy (observe-only)
IOC  comm=nc connection to address 203.0.113.10 is in indicator feed lab (unversioned)
```

### `beacon`: PASS

Follow-up alerts (not judged): RESPONSE-ESCALATE ×1, RESPONSE-POLICY ×1

```
RESPONSE-POLICY  response armed: kill=false quarantine=false; no signed policy (observe-only)
T1571  pid=5393 comm=nc new tcp listener on 0.0.0.0:4444 — not seen at agent startup
T1071/T1041  pid=5404 comm=nc → 127.0.0.1:4444 | 3x in 60s — suspected beaconing
RESPONSE-ESCALATE  escalated 5388:nc at High severity across 1 source(s): T1071/T1041
```

### `benign-curl-download`: PASS

Follow-up alerts (not judged): RESPONSE-POLICY ×1

Runner note: no-false-kills corpus (batch 2): HTTPS download of a benign static file to a temp path (never executed); SKIPs without curl/wget or network

```
RESPONSE-POLICY  response armed: kill=false quarantine=false; no signed policy (observe-only)
```

## eBPF verifier (`agent status`)

```
[OK]   privileges: uid=0
[OK]   kernel BTF present (/sys/kernel/btf/vmlinux)
[OK]   kernel: 6.1.0-17-amd64
... 15 programs accepted by the verifier
```

## Agent warnings

Distinct WARN/ERROR lines the agent logged across the run (timestamps stripped):

```
      3 WARN pipeline::sink::correlation: ML correlation scorer unavailable — agent works without ML model_dir=/var/lib/synthaea/ml/registry/correlation-iforest-linux/0.1.0 error=cannot read the model: No suc
```

Raw material (agent.log, scenario.log, alerts, events per scenario): `/home/vagrant/synthaea-rig/runs/20261201T165220Z` in the guest.
