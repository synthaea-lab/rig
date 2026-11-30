# Lab console

The lab console is the server's console running on the host, for the lab agents to upload to
while scenarios run. With it, a scenario's detections show up on the console as they fire:
the case, its attack stages, its process tree and its timeline grow while the attack plays.

```bash
python3 rig.py console up                        # start it (or check that it is running)
python3 rig.py run debian12 dropper-chain --console
python3 rig.py console status                    # where it is, and how to sign in
python3 rig.py console down                      # stop it; its database volume is kept
```

`run --console` starts the console if it is not running, prints its address and the lab
sign-in, and runs the scenarios with each agent connected. The report and the verdicts are
the same as without it: the judge still reads the alert file the runner snapshots.

## What it runs

Everything comes from the server checkout next to the rig (`server/`, with `npm ci` done),
on the host:

| Part | What | Where |
| --- | --- | --- |
| Database | PostgreSQL 15 in a container (`synthaea-lab-console-db`), its data in the `synthaea-lab-console-data` volume | `127.0.0.1:5437` |
| Console | The server's dev server (`next dev`), on every address of the host so it can be opened from the network | `:3300` (`RIG_CONSOLE_PORT`) |
| Proxy | The server's own `nginx.conf` in a container (`synthaea-lab-console-proxy`), pointed at the console, checking the agents' client certificates | `:8443` |
| Certificates | A dev CA, the proxy's certificate (every address of the host in its names) from `server/scripts/generate-dev-certs.sh`, and one client certificate per machine, CN `lab-<machine>` | `.lab-console/certs/` |
| Organization | "Synthaea lab", and the user `lab@synthaea.lab`, made once through the console's API as [README-SETUP.md](https://github.com/synthaea-lab/server/blob/main/README-SETUP.md) does by hand | `.lab-console/state.json` |

`.lab-console/` (ignored by git, excluded from every sync to a guest) holds the secrets, the CA
key, the lab password and the console's log (`console.log`).

## What a connected run does

1. **Enrolls the machine** in the lab organization (`POST /api/enrollment`, id `lab-<machine>`)
   and copies its CA and client certificate into the guest (`/tmp/synthaea-console-certs`,
   `C:\synthaea-rig\console-certs`).
2. **Finds the host** from the guest: its default gateway (`192.168.121.1` on libvirt).
3. **Runs the runner with `--console <url> <certs>`** (`-Console`, `-ConsoleCerts` on Windows).
   Each scenario's agent starts with `--server`, `--ca-cert`, `--cert` and `--key` instead of
   `--standalone`, and uploads every detection and event through the proxy, as an enrolled
   agent does in production. Before stopping the agent the runner waits one upload tick (6 s);
   the agent also drains its queue on the way out.
4. **Groups the detections into cases** every 10 s while the run lasts, and once at its end,
   by calling the console's grouping jobs (`group-detections`, `join-fleet-cases`) as its
   scheduler would.

## Limits

- **The runner's own stop is on the console.** Stopping the agent between scenarios is a
  T1562.001 against it, so a "T1562.001 activity" case appears for the lab machine. The judge
  never counts it (the runner snapshots the alerts before the stop).
- **A lab console, not a deployment.** The console and the proxy listen on every address of
  the host, with a lab password printed on the terminal and a dev CA. Run it on a trusted
  network, and `console down` when done.
- **Windows.** The Windows runner takes `-Console` the same way; a connected Windows run has
  not been verified in the lab yet.

## Why it is built this way

- **The real upload path.** A standalone agent keeps no structured detection: the record with
  the event and the process exists only in the upload queue, which needs a control plane. So
  the lab console is not an importer of alert files; the lab agents enroll and upload as
  production agents do, and a connected run tests enrollment, mTLS and the upload on the way.
- **The server's own pieces.** The proxy is the server's `nginx.conf`, the certificates its
  script, the organization and enrollment its public API. A change there changes the lab
  console with it, and one the lab console cannot follow (`nginx.conf` without its upstream or
  its secret placeholder) is refused, not worked around.
- **Next to the run, not instead of it.** The verdicts still come from the alert file: a
  console problem cannot change a report.
