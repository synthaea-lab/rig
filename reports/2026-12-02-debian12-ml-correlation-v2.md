# Lab run: 2026-12-02-debian12-ml-correlation-v2

Proof that the T2 on-device ML model `correlation-iforest-linux/0.1.0` loads in the agent,
scores every process in-distribution, and neither regresses detection nor touches the benign
corpus. First lab deployment of a learned model that meets the registry's strict gate.

| | |
| --- | --- |
| Machine | `debian12` (synthaea-debian12), Debian GNU/Linux 13 (trixie) |
| Kernel | `6.1.0-17-amd64` (x86_64), glibc 2.41 |
| Agent | `/synthaea/agent/target/release/agent`, release, agent `e3d0ef10`, built 2026-12-01T16:51:55Z |
| Model | `correlation-iforest-linux/0.1.0`, `model.onnx sha256:ecb74010…`, staged under `/var/lib/synthaea/ml/registry/` (the agent's model root) |
| Run | `20261202T000723Z`, 3 scenarios in 0m53s, one standalone agent per scenario |

**PASS** — model loaded in all 3 agents, **0 OOD rejections**, expected detections intact,
benign corpus not killed.

| Scenario | Model loaded | Expected techniques | Fired | OOD rejections |
| --- | --- | --- | --- | --- |
| `beacon` | yes | T1071/T1041, T1571 | T1071/T1041 ×1, T1571 ×1 | 0 |
| `dropper-chain` | yes | T1105, T1105/T1059/T1071, T1571 | all ×1 | 0 |
| `benign-curl-download` | yes | (none — benign) | none from the workload | 0 |

## What this shows

- **The model loads and is read from the state dir.** Each of the three standalone agents
  logged `ML correlation scorer loaded model_dir=/var/lib/synthaea/ml/registry/correlation-iforest-linux/0.1.0`
  — the WARN (`ML correlation scorer unavailable`) that every prior lab run showed is gone.
- **No out-of-distribution rejections.** The first cut of the benign baseline (a narrower
  capture) tripped 210 OOD rejections, almost all on `spawn_count=2` (any `exec`-chain) and
  `unique_daddr_count`. Broadening the capture to include `exec`-chains and multi-destination
  localhost clients set realistic benign ranges, and this run scored every process
  in-distribution: **0 OOD rejections**.
- **Detection is not regressed.** `beacon` and `dropper-chain` raised exactly their expected
  techniques with the model loaded (these come from the rules/correlator; the model only adds a
  bounded log-odds term to the correlator belief, never an alert of its own).
- **The benign workload raises nothing.** `benign-curl-download` produced no detection from its
  workload. (A `T1562.001` appears in every scenario's log — the runner's own `kill -INT` that
  stops the agent at teardown, captured by `kill_loudness`; it is a harness artifact, unrelated
  to the model and to the benign workload, and the replay recorder ignores unexpected techniques.)

## Provenance

- Benign baseline: `captures/runs/2026-12-01-debian12-benign-correlation` (`events.jsonl`
  `sha256:3bfab3ed…`), aggregated to `ml/datasets/baselines/linux-debian12-rig-2026-12-01`
  (`correlation_train.jsonl` `sha256:9a4c4c9d…`, 14,352 vectors).
- Model record: dataset binding, conformal threshold −0.0170 at ≤5 FP/endpoint/day, feature
  bounds, and the `beacon` + `dropper-chain` scenario replays recorded from this run. Passes
  `verify_onnx` under `SYNTHAEA_STRICT_PROVENANCE=1`.

## Not yet automated

The model was staged into the guest's model root by hand for this proof. Staging
`ml/registry` into lab runs from the runner (so a re-run reproduces the load without manual
copying) is a follow-up — the `ml` repo is not a synced sibling of the rig today.
