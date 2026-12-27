"""A sandboxed build resolves names through Docker's embedded DNS, on a real kernel.

The bug (laptop install, 2026-12-27): every app build that needed its database failed at verify
with `EAI_AGAIN build-services`. As root the api container resolved the name; as a sandbox uid it
could not. scripts/sandbox/entrypoint.sh allowed `-d 127.0.0.11 --dport 53`, but Docker's embedded
DNS DNATs 127.0.0.11:53 to a random high port in nat OUTPUT (DOCKER_OUTPUT) BEFORE the filter
table's OUTPUT chain sees the packet, so the rule never matched and the lookup fell through to
BOSS_SANDBOX_LO's REJECT. The stub-based tests (test_sandbox_loopback_isolation_1537.py) evaluated
the rendered rules against the pre-NAT port and passed.

This test installs the entrypoint's real fence (the same block those tests run) in a container on
a user-defined Docker network — so Docker's embedded DNS and its DNAT are really there — and
proves, as sandbox uids:
  - a name resolves (getaddrinfo, a raw UDP query and a raw TCP query to 127.0.0.11:53);
  - the build-services port the fence allows (5433) connects;
  - Postgres 5432 on the same host, the DNAT target port of the DNS listener itself, and the
    cloud metadata address stay refused;
and, as root, that the refused ports are really listening (the refusal is the fence's).

Needs Docker with NET_ADMIN for containers. Skipped without Docker, except on CI, where a missing
Docker fails the test rather than hiding it. BOSS_SANDBOX_DNS_TEST_IMAGE picks the image (default:
the image's own Python base; iptables is installed into it when missing).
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
# The same base Dockerfile.community builds the api/worker from.
DEFAULT_IMAGE = ("python:3.11.18-slim-bookworm@sha256:"
                 "ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1")
IMAGE = os.environ.get("BOSS_SANDBOX_DNS_TEST_IMAGE") or DEFAULT_IMAGE
ALIAS = "build-services"
DB_PORT = 5432          # the BOSS database's port: refused to the pool, always
BSVC_PORT = 5433        # BOSS_BUILD_SERVICES_SANDBOX_PORT on an install: allowed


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
        raise RuntimeError("Docker is needed for the real-kernel sandbox DNS test on CI")
    pytest.skip("needs a running Docker", allow_module_level=True)


PEER = f"""
import socket, threading
def serve(port):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port)); s.listen(64)
    while True:
        c, _ = s.accept(); c.close()
for p in ({DB_PORT}, {BSVC_PORT}):
    threading.Thread(target=serve, args=(p,), daemon=True).start()
threading.Event().wait()
"""

# Run as the probed uid. Prints one JSON object: what worked and what did not.
PROBE = r"""
import json, os, socket, struct, sys

host, db_port, bsvc_port, tcp_high = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
out = {"uid": os.getuid()}

def query(name):
    q = struct.pack(">HHHHHH", 0x4242, 0x0100, 1, 0, 0, 0)
    for label in name.split("."):
        q += bytes([len(label)]) + label.encode()
    return q + b"\x00" + struct.pack(">HH", 1, 1)

def answers(reply):
    _, flags, _, an, _, _ = struct.unpack(">HHHHHH", reply[:12])
    return (flags & 0x000F) == 0 and an > 0

def attempt(key, fn):
    try:
        out[key] = fn()
    except Exception as exc:
        out[key] = f"error: {type(exc).__name__}: {exc}"

def getaddrinfo():
    return sorted({a[4][0] for a in socket.getaddrinfo(host, None, socket.AF_INET)})

def udp_dns():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(5)
    s.sendto(query(host), ("127.0.0.11", 53))
    return answers(s.recv(512))

def tcp_dns():
    s = socket.create_connection(("127.0.0.11", 53), timeout=5)
    q = query(host); s.sendall(struct.pack(">H", len(q)) + q)
    n = struct.unpack(">H", s.recv(2))[0]
    data = b""
    while len(data) < n:
        data += s.recv(n - len(data))
    return answers(data)

def connect(addr, port):
    def go():
        socket.create_connection((addr, port), timeout=5).close()
        return "connected"
    return go

attempt("getaddrinfo", getaddrinfo)
attempt("udp_dns", udp_dns)
attempt("tcp_dns", tcp_dns)
attempt("bsvc_port", connect(host, bsvc_port))
attempt("db_port", connect(host, db_port))
attempt("dns_high_port", connect("127.0.0.11", tcp_high))
attempt("metadata", connect("169.254.169.254", 80))
print(json.dumps(out))
"""

SETUP = r"""
set -eu
if ! command -v iptables >/dev/null 2>&1; then
  apt-get update -qq >/dev/null
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends iptables >/dev/null
fi
# The entrypoint's fence, exactly as test_sandbox_loopback_isolation_1537.py runs it.
sed -n '/^ipv6_unavailable() {/,/^# --- heal_ownership (begin)/p' /fence/entrypoint.sh > /tmp/fence.sh
UID_RANGE=61000-61999 PORTS="8000,8090,8091,$BSVC_PORT" LINK_PORTS=18100:18199 \
  PREVIEW_PORTS=19000:19999 MODEL_PROXY_PORTS=18300:18331 LOOPBACK_PORTS=21000:30999 \
  LOOPBACK_PORT_STRIDE=10 LOOPBACK_ALLOWED_PORTS= SHIM_ROOT=/tmp/shim MODE=required \
  sh -eu /tmp/fence.sh
test -f /tmp/shim/.network-fenced
test -f /tmp/shim/.network-sealed
tcp_high=$(iptables-save -t nat 2>/dev/null | sed -n 's/.*-p tcp .*--dport 53 .*--to-destination 127.0.0.11:\([0-9]*\).*/\1/p' | head -n1)
if [ -z "$tcp_high" ]; then
  tcp_high=$(iptables-legacy-save -t nat 2>/dev/null | sed -n 's/.*-p tcp .*--dport 53 .*--to-destination 127.0.0.11:\([0-9]*\).*/\1/p' | head -n1)
fi
[ -n "$tcp_high" ] || { echo "no Docker embedded-DNS DNAT rule found" >&2; exit 3; }
for who in 0 61000 61937; do
  if [ "$who" = 0 ]; then
    python3 -I -c "$PROBE" "$ALIAS" "$DB_PORT" "$BSVC_PORT" "$tcp_high"
  else
    setpriv --reuid="$who" --regid="$who" --clear-groups -- \
      python3 -I -c "$PROBE" "$ALIAS" "$DB_PORT" "$BSVC_PORT" "$tcp_high"
  fi
done
"""


@pytest.fixture(scope="module")
def probes() -> dict[int, dict]:
    tag = uuid.uuid4().hex[:10]
    net, peer = f"boss-dns-test-{tag}", f"boss-dns-peer-{tag}"
    try:
        _docker("network", "create", net)
        _docker("run", "-d", "--rm", "--name", peer, "--network", net, "--network-alias", ALIAS,
                "--entrypoint", "python3", IMAGE, "-c", PEER, timeout=600)
        done = _docker(
            "run", "--rm", "--network", net, "--cap-add", "NET_ADMIN", "--user", "0",
            "--entrypoint", "sh",
            "-v", f"{SCRIPT}:/fence/entrypoint.sh:ro",
            "-e", f"PROBE={PROBE}", "-e", f"ALIAS={ALIAS}",
            "-e", f"DB_PORT={DB_PORT}", "-e", f"BSVC_PORT={BSVC_PORT}",
            IMAGE, "-c", SETUP, timeout=600, check=False)
        assert done.returncode == 0, f"fence setup failed ({done.returncode}): {done.stderr[-2000:]}"
        rows = [json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")]
        return {row["uid"]: row for row in rows}
    finally:
        _docker("rm", "-f", peer, check=False, timeout=60)
        _docker("network", "rm", net, check=False, timeout=60)


def test_root_sees_every_service_so_a_refusal_is_the_fence(probes):
    root = probes[0]
    assert root["getaddrinfo"] and not str(root["getaddrinfo"]).startswith("error"), root
    for key in ("bsvc_port", "db_port", "dns_high_port"):
        assert root[key] == "connected", (key, root)


@pytest.mark.parametrize("uid", [61000, 61937], ids=["pool", "sealed-range-uid"])
def test_a_sandbox_uid_resolves_names_through_docker_dns(probes, uid):
    row = probes[uid]
    if uid >= 61900:
        # The sealed sub-pool (the Acceptance Agent) is loopback-only by design: no DNS at all.
        for key in ("getaddrinfo", "udp_dns", "tcp_dns", "bsvc_port"):
            assert str(row[key]).startswith("error"), (key, row)
        return
    assert isinstance(row["getaddrinfo"], list) and row["getaddrinfo"], row
    assert row["udp_dns"] is True, row
    assert row["tcp_dns"] is True, row
    assert row["bsvc_port"] == "connected", row


@pytest.mark.parametrize("uid", [61000, 61937], ids=["pool", "sealed-range-uid"])
def test_a_sandbox_uid_still_cannot_reach_postgres_metadata_or_the_dns_port_itself(probes, uid):
    row = probes[uid]
    # Refused by the fence, not merely unreachable for want of a name (the sealed range cannot
    # resolve build-services at all, which is also a refusal of the database).
    for key in ("db_port", "dns_high_port", "metadata"):
        said = str(row[key])
        assert "ConnectionRefusedError" in said or (
            uid >= 61900 and key == "db_port" and "gaierror" in said), (key, row)
