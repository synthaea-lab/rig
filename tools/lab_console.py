"""The lab console: the server's console on this host, for lab agents to upload to while scenarios
run, so their detections can be watched live (docs/lab-console.md).

It runs from the server checkout next to the rig, on what the server itself ships: its dev server,
its nginx mTLS proxy configuration (`server/nginx.conf`) and its certificate script
(`server/scripts/generate-dev-certs.sh`). The organization, the user and each machine's enrollment
go through the server's public API, as README-SETUP.md does them by hand. Everything it keeps is
under `.lab-console/` (ignored by git): secrets, certificates, logs and the console's pid.
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

from tools.riglib import RIG, ROOT, RigError

STATE_DIR = RIG / ".lab-console"
SERVER = ROOT / "server"
DB_CONTAINER = "synthaea-lab-console-db"
DB_VOLUME = "synthaea-lab-console-data"
DB_PORT = 5437
PROXY_CONTAINER = "synthaea-lab-console-proxy"
PROXY_PORT = 8443
CONSOLE_PORT = int(os.environ.get("RIG_CONSOLE_PORT", "3300"))
LAB_EMAIL = "lab@synthaea.lab"
LAB_ORGANIZATION = "Synthaea lab"
HEALTH_TIMEOUT_S = 180
HTTP_OK = 200
IPV4_DOTS = 3


@dataclass
class ConsoleState:
    """What the lab console keeps between runs: its secrets, its user, and its organization."""

    auth_secret: str = field(default_factory=lambda: secrets.token_hex(24))
    cron_secret: str = field(default_factory=lambda: secrets.token_hex(24))
    proxy_secret: str = field(default_factory=lambda: secrets.token_hex(24))
    db_password: str = field(default_factory=lambda: secrets.token_hex(16))
    password: str = field(default_factory=lambda: secrets.token_urlsafe(18))
    user_id: str | None = None
    tenant_id: str | None = None


def state_file() -> Path:
    return STATE_DIR / "state.json"


def load_state() -> ConsoleState:
    if not state_file().exists():
        return ConsoleState()
    return ConsoleState(**json.loads(state_file().read_text(encoding="utf-8")))


def save_state(state: ConsoleState) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state_file().write_text(json.dumps(asdict(state), indent=2), encoding="utf-8")
    state_file().chmod(0o600)


# --- pure helpers (tests/test_lab_console.py) -------------------------------------------------


def render_proxy_config(template: str, console_port: int, proxy_secret: str) -> str:
    """The server's nginx.conf, pointed at the console on this host instead of the compose
    stack's `server` container, with the proxy secret filled in."""
    upstream = "server server:3000;"
    placeholder = "${NGINX_PROXY_SECRET}"
    for needed in (upstream, placeholder):
        if needed not in template:
            raise RigError(f"server/nginx.conf has no `{needed}`: the lab console needs updating to it")
    return template.replace(upstream, f"server host.docker.internal:{console_port};").replace(placeholder, proxy_secret)


def certificate_sans(addresses: list[str]) -> str:
    """The extra subject alternative names of the proxy's certificate: every address of this
    host, so a guest reaches it by whichever gateway its network has."""
    return ",".join(f"IP:{address}" for address in addresses)


def trusted_origins(addresses: list[str], port: int) -> str:
    """The origins a browser may sign in from: localhost and every address of this host."""
    hosts = ["localhost", *addresses]
    return ",".join(f"http://{host}:{port}" for host in hosts)


def enrollment_id(machine: str) -> str:
    """The certificate CN, and the console's enrollment id, of a lab machine."""
    return f"lab-{machine}"


def gateway_from_route(output: str) -> str | None:
    """The default gateway in `ip route show default` output (`default via 192.168.121.1 ...`)."""
    words = output.split()
    if "via" in words and words.index("via") + 1 < len(words):
        return words[words.index("via") + 1]
    return None


# --- the host's side ---------------------------------------------------------------------------


def host_addresses() -> list[str]:
    """This host's IPv4 addresses, loopback excluded."""
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return [socket.gethostbyname(socket.gethostname())]
    return [word for word in out.split() if word.count(".") == IPV4_DOTS and not word.startswith("127.")]


def need_tools() -> None:
    for tool in ("docker", "npx", "openssl"):
        if not shutil.which(tool):
            raise RigError(f"the lab console needs `{tool}` on this host (docs/lab-console.md)")
    if not (SERVER / "package.json").exists():
        raise RigError(f"the lab console runs the server checkout, and {SERVER} has none: clone synthaea-lab/server")
    if not (SERVER / "node_modules").exists():
        raise RigError(f"run `npm ci` in {SERVER} first: the lab console runs its dev server")


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


def container_running(name: str) -> bool:
    found = docker("ps", "--filter", f"name=^{name}$", "--format", "{{.Names}}", check=False)
    return found.stdout.strip() == name


def database_url(state: ConsoleState) -> str:
    return f"postgresql://synthaea:{state.db_password}@127.0.0.1:{DB_PORT}/synthaea"


def start_database(state: ConsoleState) -> None:
    if container_running(DB_CONTAINER):
        return
    docker("rm", "-f", DB_CONTAINER, check=False)
    docker("run", "-d", "--name", DB_CONTAINER, "-e", "POSTGRES_USER=synthaea",
           "-e", f"POSTGRES_PASSWORD={state.db_password}", "-e", "POSTGRES_DB=synthaea",
           "-v", f"{DB_VOLUME}:/var/lib/postgresql/data", "-p", f"127.0.0.1:{DB_PORT}:5432", "postgres:15-alpine")
    for _ in range(60):
        if docker("exec", DB_CONTAINER, "pg_isready", "-U", "synthaea", check=False).returncode == 0:
            return
        time.sleep(1)
    raise RigError(f"the lab console's database did not start (docker logs {DB_CONTAINER})")


def enrollment_ca_env() -> dict[str, str]:
    """The enrollment CA the console signs agent certificates with: the lab's own dev CA, the same
    one nginx trusts as `ssl_client_certificate`, so a self-enrolled certificate is accepted at the
    mTLS proxy with no second trust anchor. Empty until `make_certificates()` has produced the CA;
    `up()` makes the CA before the console starts so the console reads it at boot."""
    ca_cert, ca_key = certs_dir() / "ca.crt", certs_dir() / "ca.key"
    if not (ca_cert.exists() and ca_key.exists()):
        return {}
    return {
        "ENROLLMENT_CA_CERT_PEM": ca_cert.read_text(encoding="ascii"),
        "ENROLLMENT_CA_KEY_PEM": ca_key.read_text(encoding="ascii"),
    }


def console_env(state: ConsoleState) -> dict[str, str]:
    addresses = host_addresses()
    base = f"http://{addresses[0] if addresses else 'localhost'}:{CONSOLE_PORT}"
    env = {
        **os.environ,
        **enrollment_ca_env(),
        "DATABASE_URL": database_url(state),
        "BETTER_AUTH_SECRET": state.auth_secret,
        "NEXTAUTH_SECRET": state.auth_secret,
        "NEXTAUTH_URL": base,
        "BETTER_AUTH_URL": base,
        "AUTH_TRUSTED_ORIGINS": trusted_origins(addresses, CONSOLE_PORT),
        "CRON_SECRET": state.cron_secret,
        "NGINX_PROXY_SECRET": state.proxy_secret,
        # The middleware looks the session up over its own loopback, on this port.
        "PORT": str(CONSOLE_PORT),
    }
    if state.user_id:
        env["PLATFORM_OPERATOR_USER_IDS"] = state.user_id
    return env


def migrate_schema(state: ConsoleState) -> None:
    """Applies the server's schema migrations (`npm run db:migrate`), as every server environment does."""
    subprocess.run(["npm", "run", "db:migrate"], cwd=SERVER, env=console_env(state), check=True, capture_output=True)


def pid_file() -> Path:
    return STATE_DIR / "console.pid"


def console_pid() -> int | None:
    try:
        pid = int(pid_file().read_text(encoding="utf-8"))
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def start_console(state: ConsoleState) -> None:
    if console_pid():
        return
    log = (STATE_DIR / "console.log").open("ab")
    proc = subprocess.Popen(["npx", "next", "dev", "-p", str(CONSOLE_PORT), "-H", "0.0.0.0"], cwd=SERVER,
                            env=console_env(state), stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    pid_file().write_text(str(proc.pid), encoding="utf-8")


def stop_console() -> None:
    pid = console_pid()
    if pid:
        os.killpg(pid, signal.SIGTERM)
    pid_file().unlink(missing_ok=True)


def console_url() -> str:
    return f"http://127.0.0.1:{CONSOLE_PORT}"


def wait_healthy() -> None:
    deadline = time.monotonic() + HEALTH_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{console_url()}/api/health", timeout=5) as res:
                if res.status == HTTP_OK:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(2)
    raise RigError(f"the lab console did not answer in {HEALTH_TIMEOUT_S} s (see {STATE_DIR / 'console.log'})")


class Session:
    """A signed-in console session, as a browser holds it: a cookie jar and the console's origin."""

    def __init__(self) -> None:
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, method: str, path: str, body: object | None = None, headers: dict[str, str] | None = None) -> dict:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(f"{console_url()}{path}", data=data, method=method, headers={
            "Content-Type": "application/json", "Origin": f"http://localhost:{CONSOLE_PORT}", **(headers or {})})
        try:
            with self.opener.open(request, timeout=30) as res:
                text = res.read().decode()
        except urllib.error.HTTPError as err:
            raise RigError(f"the lab console answered {err.code} to {method} {path}: {err.read().decode()[:300]}") from err
        return json.loads(text) if text else {}

    def sign_in(self, state: ConsoleState) -> None:
        self.call("POST", "/api/auth/sign-in/email", {"email": LAB_EMAIL, "password": state.password})
        if state.tenant_id:
            self.call("POST", "/api/auth/organization/set-active", {"organizationId": state.tenant_id})


def bootstrap(state: ConsoleState) -> None:
    """The lab's user and organization, made once through the public API (README-SETUP.md): sign
    up, become a platform operator (the console restarts to read it), create the organization."""
    if state.tenant_id:
        return
    if not state.user_id:
        user = {"email": LAB_EMAIL, "password": state.password, "name": "Lab"}
        answer = Session().call("POST", "/api/auth/sign-up/email", user)
        state.user_id = answer["user"]["id"]
        save_state(state)
        stop_console()
        start_console(state)
        wait_healthy()
    session = Session()
    session.sign_in(state)
    state.tenant_id = session.call("POST", "/api/admin/tenants", {"name": LAB_ORGANIZATION})["tenant"]["id"]
    save_state(state)


def certs_dir() -> Path:
    return STATE_DIR / "certs"


def make_certificates() -> None:
    if (certs_dir() / "server.crt").exists():
        return
    env = {**os.environ, "DEV_CERT_SANS": certificate_sans(host_addresses())}
    script = str(SERVER / "scripts" / "generate-dev-certs.sh")
    subprocess.run(["bash", script], cwd=STATE_DIR, env=env, check=True, capture_output=True)


def client_certificate(machine: str) -> Path:
    """`<machine>/` with ca.crt, client.crt and client.key: what the guest's agent presents."""
    out = certs_dir() / machine
    if (out / "client.crt").exists():
        return out
    out.mkdir(parents=True, exist_ok=True)
    cn = enrollment_id(machine)
    ext = out / "client.ext"
    ext.write_text("basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=clientAuth\n",
                   encoding="ascii")
    subprocess.run(["openssl", "req", "-new", "-nodes", "-out", str(out / "client.csr"), "-keyout", str(out / "client.key"),
                    "-subj", f"/O=Synthaea/OU=Lab agents/CN={cn}"], check=True, capture_output=True)
    subprocess.run(["openssl", "x509", "-req", "-days", "365", "-in", str(out / "client.csr"),
                    "-CA", str(certs_dir() / "ca.crt"), "-CAkey", str(certs_dir() / "ca.key"), "-CAcreateserial",
                    "-extfile", str(ext), "-out", str(out / "client.crt")], check=True, capture_output=True)
    for scratch in (ext, out / "client.csr"):
        scratch.unlink()
    shutil.copy(certs_dir() / "ca.crt", out / "ca.crt")
    return out


def start_proxy(state: ConsoleState) -> None:
    if container_running(PROXY_CONTAINER):
        return
    config = STATE_DIR / "nginx.conf"
    template = (SERVER / "nginx.conf").read_text(encoding="utf-8")
    config.write_text(render_proxy_config(template, CONSOLE_PORT, state.proxy_secret), encoding="utf-8")
    docker("rm", "-f", PROXY_CONTAINER, check=False)
    docker("run", "-d", "--name", PROXY_CONTAINER, "--add-host", "host.docker.internal:host-gateway", "-p", f"{PROXY_PORT}:8443",
           "-v", f"{config}:/etc/nginx/nginx.conf:ro", "-v", f"{certs_dir()}:/etc/nginx/certs:ro", "nginx:alpine")


def up() -> ConsoleState:
    """Starts whatever part of the lab console is not running, and returns its state."""
    need_tools()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    save_state(state)
    start_database(state)
    migrate_schema(state)
    # The CA is made before the console starts: the console reads it (ENROLLMENT_CA_*_PEM, via
    # console_env) at boot to sign self-enrolled agent certificates.
    make_certificates()
    start_console(state)
    wait_healthy()
    bootstrap(state)
    start_proxy(state)
    return state


def down() -> None:
    stop_console()
    docker("rm", "-f", PROXY_CONTAINER, check=False)
    docker("stop", DB_CONTAINER, check=False)


def enroll(state: ConsoleState, machine: str) -> Path:
    """Enrolls `machine` by pre-placing an operator-signed certificate (the Windows path, until the
    guest `cli enroll` flow is built there too) and returns the directory of its certificates."""
    certs = client_certificate(machine)
    session = Session()
    session.sign_in(state)
    agent = {"enrollmentId": enrollment_id(machine), "hostname": machine, "version": "lab"}
    session.call("POST", "/api/enrollment", agent)
    return certs


# The enrollment token's lifetime: long enough for a guest to run `cli enroll` once, short enough
# that a token left in a wiped guest directory is worthless by the next run.
ENROLLMENT_TOKEN_TTL_SECONDS = 3600


def mint_enrollment_token(state: ConsoleState, machine: str) -> str:
    """Mints a one-time enrollment token through the admin API, exactly as an operator would before
    handing it to a new agent. The agent presents it to `POST /api/v1/enroll` to be issued its own
    certificate; the server, not the console, picks the enrollment id."""
    session = Session()
    session.sign_in(state)
    answer = session.call("POST", "/api/enrollment/tokens",
                          {"maxUses": 1, "ttlSeconds": ENROLLMENT_TOKEN_TTL_SECONDS, "label": f"lab {machine}"})
    return answer["token"]


def enrollment_bundle(state: ConsoleState, machine: str) -> Path:
    """The real self-enrolment path (Linux): a directory with the console's CA and a fresh one-time
    token. The guest runs `cli enroll` with these to generate its own keypair, send a CSR, and be
    issued a certificate by the console — the production bootstrap flow, proven end to end. Unlike
    the pre-placed path, no client certificate is made here; the guest's key never leaves it."""
    out = certs_dir() / machine
    out.mkdir(parents=True, exist_ok=True)
    shutil.copy(certs_dir() / "ca.crt", out / "ca.crt")
    token_file = out / "token"
    token_file.write_text(mint_enrollment_token(state, machine), encoding="ascii")
    token_file.chmod(0o600)
    return out


def group_detections(state: ConsoleState) -> None:
    """Runs the console's grouping jobs now, so a run's detections become cases while it runs."""
    for job in ("group-detections", "join-fleet-cases"):
        bearer = {"Authorization": f"Bearer {state.cron_secret}"}
        request = urllib.request.Request(f"{console_url()}/api/cron/{job}", headers=bearer)
        try:
            with urllib.request.urlopen(request, timeout=60):
                pass
        except (urllib.error.URLError, OSError) as err:
            print(f"lab console: {job} failed: {err}", flush=True)


def describe(state: ConsoleState) -> str:
    addresses = host_addresses()
    # The first address `hostname -I` gives is the one of the default route: the one to open.
    where = f"http://{addresses[0] if addresses else 'localhost'}:{CONSOLE_PORT}"
    return (f"lab console: {where}\n  sign in as {LAB_EMAIL} / {state.password}\n"
            f"  agents upload to https://<this host>:{PROXY_PORT}")
