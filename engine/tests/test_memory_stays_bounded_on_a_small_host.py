"""Memory stays bounded on a small host (WS1 memory, 2026-12-28).

Measured on the laptop install (8 GB Docker VM, 1 GB swap 99.9% used):
  * 90 idle `boss_app` Postgres sessions held 950 MB resident + 462 MB swapped (~15.7 MB each),
    idle 80 minutes on average: pools kept their busiest size forever (db.pool_shape);
  * `auto` started two ~600 MB API workers sized on a start-time MemAvailable (now the host
    profile: serve.memory_caps, host_sizing.api_workers);
  * egress reached its 384 MiB limit 69 times: a clone's 157 MB pack was read whole, ~2x
    (proxy._streaming_upstream), and CONNECT tunnels never timed out (connect._pipe);
  * nothing reported the pressure in one place (memory_pressure, GET /v1/system/resources).
"""
from __future__ import annotations

import ast
import socket
import threading
import time
from pathlib import Path

import pytest

from boss_engine import db

ROOT = Path(__file__).resolve().parents[2]
GB = 1024 ** 3


# ── Postgres pools keep few sessions idle, and renew them ─────────────────────────────────────────

def test_a_pool_keeps_its_peak_but_few_idle_sessions(monkeypatch):
    monkeypatch.delenv("BOSS_DB_POOL_KEEP", raising=False)
    monkeypatch.delenv("BOSS_DB_POOL_RECYCLE_SECONDS", raising=False)
    shape = db.pool_shape(18, 2)                         # the workflow advancer's pool
    assert shape["pool_size"] + shape["max_overflow"] == 20, "the peak is unchanged"
    assert shape["pool_size"] == db.POOL_KEEP
    assert shape["pool_recycle"] == db.POOL_RECYCLE_SECONDS
    assert db.pool_shape(1, 0) == {"poolclass": db.IdleClosingPool, "pool_size": 1, "max_overflow": 0,
                                   "pool_recycle": db.POOL_RECYCLE_SECONDS}
    monkeypatch.setenv("BOSS_DB_POOL_KEEP", "2")
    monkeypatch.setenv("BOSS_DB_POOL_RECYCLE_SECONDS", "0")
    assert db.pool_shape(5, 10) == {"poolclass": db.IdleClosingPool, "pool_size": 2, "max_overflow": 13,
                                    "pool_recycle": -1}


def test_a_burst_is_handed_back_down_to_the_kept_few(tmp_path):
    """A real QueuePool shaped by pool_shape: after a 12-connection burst, only POOL_KEEP stay
    open while idle (the rest were overflow, closed when handed back)."""
    from sqlalchemy import create_engine, text

    engine = create_engine(f"sqlite:///{tmp_path / 'p.db'}", **db.pool_shape(18, 2))
    held = [engine.connect() for _ in range(12)]
    for c in held:
        c.execute(text("SELECT 1"))
    for c in held:
        c.close()
    assert engine.pool.checkedin() <= db.POOL_KEEP
    engine.dispose()


LONG_LIVED_POOLS = ("engine/boss_engine", "apps/egress", "apps/model-gateway", "apps/api/app",
                    "apps/worker", "apps/runner")


def test_every_long_lived_pool_is_shaped():
    """A create_engine in the services that sets pool_size by hand keeps its busiest size open
    forever: it goes through db.pool_shape instead."""
    bad = []
    for base in LONG_LIVED_POOLS:
        for path in sorted((ROOT / base).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or path.name.startswith("test_"):
                continue
            source = path.read_text(encoding="utf-8")
            if "create_engine(" not in source:
                continue
            for node in ast.walk(ast.parse(source)):
                if (isinstance(node, ast.Call) and ast.unparse(node.func).endswith("create_engine")
                        and any(k.arg in ("pool_size", "max_overflow") for k in node.keywords)):
                    bad.append(f"{rel}:{node.lineno}")
    assert not bad, "pass **db.pool_shape(size, overflow) instead of pool_size=: " + ", ".join(bad)


# ── `auto` workers follow the host profile, held to a container limit and what is free ───────────

def test_auto_sizes_workers_by_the_host_profile(monkeypatch):
    """The #644 profiles give the API 2 workers on 8 GB, 4 on 16 GB, 8 on 32 GB (perf audit
    2027-01-01: on the laptop's 7.6 GB VM the old 4 GB reserve at 2 GB a worker served ONE, so
    every concurrent read queued behind the one before). A container limit and the memory
    available at start still hold it."""
    from apps.api import serve

    def held(total_gb, available_gb, limit_gb=None, asked=64):
        caps = serve.memory_caps(total=int(total_gb * GB), available=int(available_gb * GB),
                                 limit=int(limit_gb * GB) if limit_gb else None)
        return min([asked] + [n for n, _ in caps])

    assert held(7.65, 3.7) == 2, "the laptop's 8 GB VM serves two workers"
    assert held(16, 10) == 4 and held(32, 20) == 8
    assert held(64, 50) == 8, "above 32 GB the 32 GB profile's count"
    assert held(32, 1) == 1, "never more than the memory available at start holds"
    assert held(32, 20, limit_gb=1.6) == 2, "a container limit holds it at 768 MB a worker"
    assert held(7.65, 3.7, asked=1) == 1


# ── memory pressure, in one read ──────────────────────────────────────────────────────────────────

def _fake_root(tmp_path: Path, *, avail_kb: int, swap_free_kb: int, full60: float) -> Path:
    (tmp_path / "proc/pressure").mkdir(parents=True)
    (tmp_path / "proc/meminfo").write_text(
        f"MemTotal:        8024512 kB\nMemFree: 100 kB\nMemAvailable:    {avail_kb} kB\n"
        f"SwapTotal:       1048572 kB\nSwapFree:        {swap_free_kb} kB\n")
    (tmp_path / "proc/pressure/memory").write_text(
        f"some avg10=1.00 avg60=2.00 avg300=1.00 total=1\n"
        f"full avg10=0.50 avg60={full60:.2f} avg300=0.10 total=1\n")
    (tmp_path / "sys/fs/cgroup").mkdir(parents=True)
    (tmp_path / "sys/fs/cgroup/memory.current").write_text("2777493504\n")
    (tmp_path / "sys/fs/cgroup/memory.max").write_text("max\n")
    (tmp_path / "sys/fs/cgroup/memory.events").write_text("low 0\nhigh 0\nmax 69\noom 0\noom_kill 2\n")
    return tmp_path


def test_the_laptops_exhausted_swap_is_said_but_is_not_critical(tmp_path):
    """Swap 100% used with 2.1 GB available and no stall is history, not an OOM (recalibrated
    2026-12-29: reading it as critical held every build on the laptop). Under the memory floor
    with that swap, it is critical."""
    from boss_engine.services import memory_pressure as mp

    root = _fake_root(tmp_path, avail_kb=2241804, swap_free_kb=1160, full60=0.3)
    machine, stall, container = mp.meminfo(root), mp.psi(root), mp.cgroup(root)
    assert machine["SwapFree"] == 1160 * 1024 and stall["full_avg60"] == pytest.approx(0.3)
    assert container == {"current": 2777493504, "max": None, "events_max": 69, "events_oom_kill": 2}
    out = mp.verdict(machine, stall, container, idle_sessions=72)
    # Long-idle sessions are advisory (soak 2026-12-30): said, never the level.
    assert out["level"] == "ok" and out["oom"] is False
    assert any("swap is 100% used" in r for r in out["reasons"]), out
    assert any("72 database session" in r for r in out["reasons"]), out
    low = _fake_root(tmp_path / "low", avail_kb=300_000, swap_free_kb=1160, full60=0.3)
    out = mp.verdict(mp.meminfo(low), mp.psi(low), mp.cgroup(low))
    assert out["level"] == "critical" and out["oom"] is True, out


def test_a_healthy_machine_reads_as_ok(tmp_path):
    from boss_engine.services import memory_pressure as mp

    root = _fake_root(tmp_path, avail_kb=5_000_000, swap_free_kb=1_000_000, full60=0.0)
    assert mp.verdict(mp.meminfo(root), mp.psi(root), mp.cgroup(root)) == \
        {"level": "ok", "reasons": [], "oom": False}


def test_the_route_is_a_read_for_the_system_readers():
    source = (ROOT / "apps/api/app/routers/system_health.py").read_text()
    route = source.split('@router.get("/v1/system/resources")', 1)[1].split("def ", 1)[0]
    assert "@permit(P.SYSTEM_READ, scope=Scope.org())" in route
    matrix = (ROOT / "tests/identity/matrix.yaml").read_text()
    assert '"GET /v1/system/resources": ["permit system:read @ org", "OAPVU"]' in matrix


# ── egress: a clone streams; a quiet tunnel closes ────────────────────────────────────────────────

def test_a_successful_git_answer_streams_and_a_refusal_stays_whole(monkeypatch):
    import httpx

    from apps.egress.boss_egress import proxy

    pack = b"P" * (3 * proxy.STREAM_CHUNK + 17)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("missing"):
            return httpx.Response(404, content=b'{"message":"Not Found"}')
        return httpx.Response(200, content=pack,
                              headers={"content-type": "application/x-git-upload-pack-result"})

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client",
                        lambda **kw: real(transport=httpx.MockTransport(answer),
                                          **{k: v for k, v in kw.items() if k != "verify"}))
    ok = proxy._streaming_upstream("POST", "https://github.com/o/r.git/git-upload-pack", {}, b"x")
    assert ok.status == 200 and ok.body == b"" and ok.stream is not None
    assert b"".join(ok.stream) == pack
    gone = proxy._streaming_upstream("GET", "https://github.com/o/missing", {}, b"")
    assert gone.status == 404 and gone.stream is None and b"Not Found" in gone.body
    assert proxy.EgressResponse(200, {"Content-Length": "42"}, stream=iter(())).size() == 42
    assert proxy.EgressProxy.__init__.__code__.co_names.count("_streaming_upstream") == 1


def test_a_tunnel_quiet_both_ways_closes(monkeypatch):
    from apps.egress.boss_egress import connect

    a, a_peer = socket.socketpair()
    b, b_peer = socket.socketpair()
    for s in (a, b):
        s.settimeout(0.2)
    activity = connect._Activity()
    started = time.monotonic()
    t = threading.Thread(target=connect._pipe, args=(b, a, activity, 0.2), daemon=True)
    t.start()
    connect._pipe(a, b, activity, 0.2)
    t.join(timeout=5)
    assert not t.is_alive() and time.monotonic() - started < 3
    for s in (a, a_peer, b, b_peer):
        s.close()


def test_a_tunnel_busy_one_way_stays_open():
    from apps.egress.boss_egress import connect

    quiet, quiet_peer = socket.socketpair()
    sink, sink_peer = socket.socketpair()
    quiet.settimeout(0.2)
    activity = connect._Activity()
    stop = threading.Event()

    def download() -> None:          # the other direction keeps carrying bytes for ~1 s
        end = time.monotonic() + 1.0
        while time.monotonic() < end:
            activity.touch()
            time.sleep(0.05)
        stop.set()

    threading.Thread(target=download, daemon=True).start()
    started = time.monotonic()
    connect._pipe(quiet, sink, activity, 0.2)
    assert stop.is_set() and time.monotonic() - started >= 1.0, \
        "a quiet upload direction closed a tunnel whose download was still running"
    for s in (quiet, quiet_peer, sink, sink_peer):
        s.close()


def test_the_tunnel_idle_limit_is_on_by_default(monkeypatch):
    from apps.egress.boss_egress import connect

    monkeypatch.delenv("BOSS_EGRESS_TUNNEL_IDLE_SECONDS", raising=False)
    assert connect.tunnel_idle_seconds() == connect.TUNNEL_IDLE_SECONDS
    monkeypatch.setenv("BOSS_EGRESS_TUNNEL_IDLE_SECONDS", "0")
    assert connect.tunnel_idle_seconds() is None
