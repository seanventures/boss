"""G22: a test's own random-port listener answers in the sandbox, on a real kernel, and nothing else
does.

The Marquee Retail builds (2026-12) and the complex-app e2e tier: test suites that bind an
ephemeral port (`listen(0)`, supertest, Playwright's webServer) and connect to it were refused,
because the fence let a pool uid reach only $PORT and its loopback slice. scripts/sandbox/
entrypoint.sh now lets a pool uid open loopback connections to the kernel's ephemeral range on
127.0.0.1 / ::1, marked with its uid (CONNMARK), and refuses any answer from a socket another
uid owns: the client is reset (ECONNREFUSED), never left hanging.

This test installs the entrypoint's real fence (the block test_sandbox_loopback_isolation_1537.py
renders) in a container on a user-defined Docker network, the pattern of
test_sandbox_dns_through_docker_embedded_dns.py, and proves as sandbox uids:
  - a `listen(0)` socket on 127.0.0.1 answers its own client (and ::1 where the container has it);
  - a closed ephemeral port is refused at once, not a timeout;
  - an ephemeral listener owned by root (the control plane) or by another pool uid is refused;
  - the same uid's own 0.0.0.0 listener, reached through the container's own address, is refused;
  - Postgres 5432 on loopback and the cloud metadata address stay refused;
and, as root, that every refused listener is really there (the refusal is the fence's).

Needs Docker with NET_ADMIN for containers. Skipped without Docker, except on CI, where a missing
Docker fails the test rather than hiding it.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "sandbox" / "entrypoint.sh"
DEFAULT_IMAGE = ("python:3.11.18-slim-bookworm@sha256:"
                 "ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1")
IMAGE = os.environ.get("BOSS_SANDBOX_DNS_TEST_IMAGE") or DEFAULT_IMAGE
POOL_UID, OTHER_UID = 61000, 61001


def _docker_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _docker(*args: str, timeout: float = 120, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check and done.returncode != 0:
        raise AssertionError(f"docker {args[0]} failed ({done.returncode}): "
                             f"{(done.stderr or done.stdout)[-1500:]}")
    return done


if not _docker_ready():
    if os.environ.get("CI"):
        raise RuntimeError("Docker is needed for the real-kernel sandbox loopback test on CI")
    pytest.skip("needs a running Docker", allow_module_level=True)


# A listener on an ephemeral port, as `uid` (root or another pool uid): prints its port, then
# accepts forever.
LISTENER = r"""
import socket, sys
s = socket.socket(); s.bind((sys.argv[1], int(sys.argv[2]))); s.listen(64)
print(s.getsockname()[1], flush=True)
while True:
    c, _ = s.accept(); c.close()
"""

PROBE = r"""
import json, os, socket, sys, time
root_port, other_port, own_ip = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
out = {"uid": os.getuid()}

def attempt(key, fn):
    t = time.monotonic()
    try:
        out[key] = fn()
    except Exception as exc:
        out[key] = f"error: {type(exc).__name__}: {exc}"
    out[key + "_s"] = round(time.monotonic() - t, 2)

def connect(host, port, family=socket.AF_INET):
    def go():
        c = socket.socket(family); c.settimeout(8); c.connect((host, port)); c.close()
        return "connected"
    return go

def own(host, family=socket.AF_INET):
    def go():
        s = socket.socket(family); s.bind((host, 0)); s.listen(4)
        port = s.getsockname()[1]
        connect(host, port, family)(); s.close()
        return f"connected on {port}"
    return go

def closed():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    return connect("127.0.0.1", port)()

def own_any_via_container_ip():
    s = socket.socket(); s.bind(("0.0.0.0", 0)); s.listen(4)
    port = s.getsockname()[1]
    try:
        return connect(own_ip, port)()
    finally:
        s.close()

attempt("own_v4", own("127.0.0.1"))
if socket.has_ipv6 and os.path.exists("/proc/net/if_inet6") and open("/proc/net/if_inet6").read().strip():
    attempt("own_v6", own("::1", socket.AF_INET6))
attempt("closed_port", closed)
if os.getuid() != 0:
    attempt("root_ephemeral", connect("127.0.0.1", root_port))
    attempt("other_uid_ephemeral", connect("127.0.0.1", other_port))
    attempt("own_via_container_ip", own_any_via_container_ip)
attempt("postgres", connect("127.0.0.1", 5432))
attempt("metadata", connect("169.254.169.254", 80))
print(json.dumps(out))
"""

SETUP = r"""
set -eu
if ! command -v iptables >/dev/null 2>&1; then
  apt-get update -qq >/dev/null
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends iptables >/dev/null
fi
sed -n '/^ipv6_unavailable() {/,/^# --- heal_ownership (begin)/p' /fence/entrypoint.sh > /tmp/fence.sh
UID_RANGE=61000-61999 PORTS="8000,8090,8091" LINK_PORTS=18100:18199 \
  PREVIEW_PORTS=19000:19999 MODEL_PROXY_PORTS=18300:18331 LOOPBACK_PORTS=21000:30999 \
  LOOPBACK_PORT_STRIDE=10 LOOPBACK_ALLOWED_PORTS= SHIM_ROOT=/tmp/shim MODE=required \
  sh -eu /tmp/fence.sh
test -f /tmp/shim/.network-fenced
python3 -I -c "$LISTENER" 127.0.0.1 5432 > /tmp/pg.port &
python3 -I -c "$LISTENER" 127.0.0.1 0 > /tmp/root.port &
setpriv --reuid=61001 --regid=61001 --clear-groups -- python3 -I -c "$LISTENER" 127.0.0.1 0 > /tmp/other.port &
for f in pg root other; do
  i=0; while [ ! -s /tmp/$f.port ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i + 1)); done
done
own_ip=$(hostname -i | cut -d' ' -f1)
root_port=$(cat /tmp/root.port); other_port=$(cat /tmp/other.port)
python3 -I -c "$PROBE" "$root_port" "$other_port" "$own_ip"
# Root reaches every listener the pool is refused (the refusal is the fence's).
python3 -I -c "
import json, socket, sys
out = {'uid': 'root-check'}
for key, port in (('root_ephemeral', $root_port), ('other_uid_ephemeral', $other_port), ('postgres', 5432)):
    try:
        socket.create_connection(('127.0.0.1', port), timeout=5).close(); out[key] = 'connected'
    except Exception as exc:
        out[key] = f'error: {exc}'
print(json.dumps(out))"
setpriv --reuid=61000 --regid=61000 --clear-groups -- \
  python3 -I -c "$PROBE" "$root_port" "$other_port" "$own_ip"
"""


@pytest.fixture(scope="module")
def probes() -> dict:
    tag = uuid.uuid4().hex[:10]
    net = f"boss-eph-test-{tag}"
    try:
        _docker("network", "create", net)
        done = _docker(
            "run", "--rm", "--network", net, "--cap-add", "NET_ADMIN", "--user", "0",
            "--entrypoint", "sh", "-v", f"{SCRIPT}:/fence/entrypoint.sh:ro",
            "-e", f"PROBE={PROBE}", "-e", f"LISTENER={LISTENER}",
            IMAGE, "-c", SETUP, timeout=600, check=False)
        assert done.returncode == 0, f"fence setup failed ({done.returncode}): {done.stderr[-2000:]}"
        rows = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
        return {row["uid"]: row for row in rows}
    finally:
        _docker("network", "rm", net, check=False, timeout=60)


def _refused(row: dict, key: str) -> None:
    said = str(row.get(key))
    assert "ConnectionRefusedError" in said, (key, row)
    # A reset, not a hang: refused within the SYN retransmit, far inside the 8 s timeout.
    assert row[key + "_s"] < 4.0, (key, row)


def test_root_reaches_every_listener_so_a_refusal_is_the_fence(probes):
    check = probes["root-check"]
    for key in ("root_ephemeral", "other_uid_ephemeral", "postgres"):
        assert check[key] == "connected", (key, check)


def test_a_pool_uids_own_ephemeral_listener_answers(probes):
    row = probes[POOL_UID]
    assert str(row["own_v4"]).startswith("connected"), row
    if "own_v6" in row and "own_v6" in probes[0] and str(probes[0]["own_v6"]).startswith("connected"):
        assert str(row["own_v6"]).startswith("connected"), row


def test_a_closed_ephemeral_port_is_refused_at_once(probes):
    _refused(probes[POOL_UID], "closed_port")


@pytest.mark.parametrize("key", ["root_ephemeral", "other_uid_ephemeral", "own_via_container_ip",
                                 "postgres", "metadata"])
def test_every_other_listener_stays_refused(probes, key):
    _refused(probes[POOL_UID], key)
