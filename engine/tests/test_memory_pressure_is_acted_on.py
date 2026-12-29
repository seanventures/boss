"""Admission control (back-pressure): memory pressure is acted on, and every preview is health-checked (Phase 0b-C, 2026-12-28).

GET /v1/system/resources (#637) said ok / elevated / critical and nothing read it: the laptop's
8 GB Docker VM ran three builds and two previews into exhausted swap while admission's own
numbers still let a fourth start. And PR #640's per-service health covered a LOCAL preview only:
a container or rootfs preview read "running" as soon as its front door answered, with its API
dead behind it, and the refused-port diagnosis reached previews but not the build's serve proof
or its test command.

  * admission: ok admits as before; elevated starts one build at a time (the one started alone
    carries a warning for its card); critical holds every new build AND refuses a preview start,
    "memory critical: N builds/previews running; free memory or raise Docker memory"; the queue
    is left queued (host_capacity) so it starts by itself when pressure drops;
  * a container preview's declared services are published on loopback and checked; a dead API
    reads degraded; a rootfs preview is checked at its URL;
  * port_refused reaches the serve proof's error and a failed test command's output.
"""
from __future__ import annotations

import http.server
import inspect
import json
import socket
import threading
from pathlib import Path

import pytest

from boss_engine.services import admission, app_runtime_contract as contract
from boss_engine.services import memory_pressure as mp
from boss_engine.services import preview_service as ps
from boss_engine.services.workload_profiles import DEFAULTS

ROOT = Path(__file__).resolve().parents[2]
PROFILE = DEFAULTS["code.task"]


def _cap(available_mb: float, *, total_mb: float = 8192, swap_used_mb: float = 0.0,
         swap_total_mb: float = 0.0, psi60: float = 0.0) -> admission.Capacity:
    return admission.Capacity(total_mb, available_mb, cores=8, psi_full_avg60=psi60,
                              swap_used_mb=swap_used_mb, swap_total_mb=swap_total_mb)


OK = _cap(6000)
ELEVATED = _cap(1000)                               # 12% available
CRITICAL = _cap(6000, swap_used_mb=980, swap_total_mb=1024)   # swap 96% used


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ── the level, from the sample admission already takes ─────────────────────────────────────────

@pytest.mark.parametrize("cap, level", [(OK, "ok"), (ELEVATED, "elevated"), (CRITICAL, "critical"),
                                        (_cap(6000, psi60=12), "critical"),
                                        (_cap(300), "critical")])
def test_the_admission_sample_reads_the_same_levels_as_the_resources_view(cap, level):
    assert mp.from_capacity(cap)["level"] == level


def test_an_unreadable_machine_is_not_pressure():
    assert mp.from_capacity(admission.Capacity(0, 0))["level"] == "ok"


# ── admission under each level ────────────────────────────────────────────────────────────────

def test_ok_admits_as_before():
    d = admission.decide(OK, PROFILE, in_flight=1, slots=3, running_total=1)
    assert d.admitted and d.pressure == "ok" and d.warning is None


def test_elevated_starts_one_build_and_warns_its_card():
    alone = admission.decide(ELEVATED, PROFILE, in_flight=0, slots=3, running_total=0,
                             builds_running=0)
    assert alone.admitted and alone.pressure == "elevated"
    assert alone.warning and alone.warning.startswith("Admission control (back-pressure)")
    second = admission.decide(ELEVATED, PROFILE, in_flight=1, slots=3, running_total=1,
                              builds_running=1)
    assert not second.admitted and second.code == "memory_elevated"
    assert second.shortfall.startswith("memory elevated: 1 build running")
    # A build thinking with its heavy slot given back is still a build running.
    thinking = admission.decide(ELEVATED, PROFILE, in_flight=0, slots=3, running_total=0,
                                builds_running=1)
    assert not thinking.admitted


def test_critical_holds_every_new_build_even_with_nothing_running():
    for kw in ({"in_flight": 0, "running_total": 0, "builds_running": 0},
               {"in_flight": 2, "running_total": 2, "builds_running": 2},
               {"in_flight": 0, "running_total": 0, "builds_running": 0, "force_one": True}):
        d = admission.decide(CRITICAL, PROFILE, slots=3, previews_running=1, **kw)
        assert not d.admitted and d.code == "memory_critical" and d.pressure == "critical"
        assert d.shortfall == mp.critical_words(kw["builds_running"], 1)
    words = mp.critical_words(2, 1)
    assert words == ("memory critical: 3 builds/previews running (2 builds, 1 preview); "
                     "free memory or raise Docker memory")


class _Conn:
    def execute(self, *_a, **_k):
        return type("R", (), {"scalar": lambda self: 0})()

    def begin_nested(self):
        import contextlib

        return contextlib.nullcontext()


def _patch_admit(monkeypatch, *, builds: int, previews: int, total: int):
    from boss_engine.services import work_hold

    monkeypatch.setattr(work_hold, "active", lambda *_a, **_k: False)
    monkeypatch.setattr(admission, "load_profile", lambda *_a: PROFILE)
    monkeypatch.setattr(admission, "builds_at_once",
                        lambda *_a, **_k: {"value": 3, "auto": True})
    monkeypatch.setattr(admission, "_state", lambda *_a: {})
    monkeypatch.setattr(admission, "heavy_counts",
                        lambda *_a: {"holding": total, "waiting": 0, "total": total, "light": 0})
    monkeypatch.setattr(admission, "max_concurrent_builds",
                        lambda *_a: {"value": None, "source": "auto", "why": ""})
    monkeypatch.setattr(admission, "engine_sessions", lambda *_a: builds)
    monkeypatch.setattr(admission, "previews_live", lambda *_a: previews)
    monkeypatch.setattr(admission, "current_level", lambda *_a: admission.L0)


@pytest.mark.parametrize("cap, running, admitted, code", [
    (OK, 1, True, "ok"), (ELEVATED, 0, True, "ok"), (ELEVATED, 1, False, "memory_elevated"),
    (CRITICAL, 0, False, "memory_critical"), (CRITICAL, 2, False, "memory_critical")])
def test_admit_job_reads_pressure_at_lease(monkeypatch, cap, running, admitted, code):
    _patch_admit(monkeypatch, builds=running, previews=1, total=running)
    d = admission.admit_job(_Conn(), "code.task", cap=cap)
    assert d.admitted is admitted and (d.code == code or admitted)
    if code == "memory_critical":
        assert d.shortfall == mp.critical_words(running, 1)


def test_a_preview_is_refused_only_at_critical(monkeypatch):
    monkeypatch.setattr(admission, "engine_sessions", lambda *_a: 2)
    monkeypatch.setattr(admission, "previews_live", lambda *_a: 1)
    assert admission.admit_preview(_Conn(), cap=OK).admitted
    assert admission.admit_preview(_Conn(), cap=ELEVATED).admitted
    refused = admission.admit_preview(_Conn(), cap=CRITICAL)
    assert not refused.admitted and refused.shortfall == mp.critical_words(2, 1)


def test_a_refused_preview_start_makes_no_row(monkeypatch):
    """start_preview_async asks before its row: a critical refusal leaves nothing 'starting'."""
    import contextlib

    made = []

    class _C:
        def execute(self, stmt, params=None):
            made.append(str(stmt))
            return type("R", (), {"mappings": lambda self: type("M", (), {
                "first": lambda self: {"project_id": "p", "pull_request_url": None}})()})()

    monkeypatch.setattr(ps, "begin", lambda _e: contextlib.nullcontext(_C()))
    monkeypatch.setattr(admission, "admit_preview", lambda _c, **_k: admission.Decision(
        admitted=False, reason="x", code="memory_critical", shortfall=mp.critical_words(1, 1)))
    with pytest.raises(ps.PreviewRefused) as refused:
        ps.start_preview_async(object(), object(), "crun_x")
    assert "memory critical: 2 builds/previews running" in str(refused.value)
    assert not any("INSERT INTO app_previews" in s for s in made)


def test_the_queued_build_is_told_why_and_that_it_starts_by_itself(monkeypatch):
    from boss_engine.services import jobs

    seen = {}

    class _C:
        def execute(self, _stmt, params=None):
            if params and "last_error" in params:
                seen.update(json.loads(params["last_error"]))
            return None

    monkeypatch.setattr(jobs, "emit_event", lambda *_a, **_k: None)
    verdict = admission.decide(CRITICAL, PROFILE, in_flight=1, slots=3, running_total=1,
                               builds_running=1)
    jobs.JobLeaseService._defer_for_host_capacity(
        None, _C(), {"id": "job_1", "project_id": "p", "kind": "code.task", "last_error": None},
        verdict)
    assert seen["code"] == "host_capacity", "left queued: the next poll admits it"
    assert seen["hold"] == "memory_critical" and seen["pressure"] == "critical"
    assert seen["message"].startswith(
        "Queued by admission control (back-pressure): memory critical: 1 builds/previews running")
    assert "starts by itself when memory eases" in seen["message"]


def test_the_wait_reads_as_memory_on_the_card():
    src = inspect.getsource(__import__("boss_engine.services.stuck_work", fromlist=["x"]))
    assert 'err.get("hold") in ("memory_critical", "memory_elevated")' in src
    assert "Admission control: holding while memory is" in src


def test_an_admitted_build_under_elevated_pressure_is_warned_on_its_run():
    from boss_engine.services import jobs

    src = inspect.getsource(jobs.JobLeaseService)
    assert "self._note_memory_warning(connection, candidate, verdict)" in src
    assert "'{admission_warning}'" in src and '"job.memory_pressure_warning"' in src


def test_the_resources_view_says_what_admission_does(tmp_path):
    (tmp_path / "proc/pressure").mkdir(parents=True)
    (tmp_path / "proc/meminfo").write_text(
        "MemTotal: 8000000 kB\nMemAvailable: 6000000 kB\nSwapTotal: 1048576 kB\n"
        "SwapFree: 20000 kB\n")
    (tmp_path / "proc/pressure/memory").write_text(
        "some avg10=0 avg60=0 avg300=0 total=0\nfull avg10=0 avg60=0 avg300=0 total=0\n")
    out = mp.report(None, root=tmp_path)
    assert out["level"] == "critical"
    assert out["admission"]["level"] == "critical"
    assert out["admission"]["refusal"].startswith("memory critical: 0 builds/previews running")
    assert out["work"] == {"builds": 0, "previews": 0}
    assert "raise Docker's memory" in out["todo"]


# ── health on every substrate ─────────────────────────────────────────────────────────────────

class _Ok(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *_a):
        pass


class _Signin(_Ok):
    def do_GET(self):  # noqa: N802
        self.send_response(401)
        self.end_headers()


@pytest.fixture()
def web():
    servers = []

    def start(handler=_Ok):
        server = http.server.HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_address[1]

    yield start
    for s in servers:
        s.shutdown()


def test_a_container_preview_with_a_dead_api_reads_degraded(tmp_path, web, monkeypatch):
    app = tmp_path / "app"
    app.mkdir()
    (app / contract.SERVICES_FILE).write_text(json.dumps(
        [{"name": "api", "port_env": contract.INTERNAL_PORT_START_ENV, "health": "/healthz"}]))
    host_port = web()
    services, refused, publish, env = ps.container_preview_services(
        app, container_port=3000, host_port=host_port, web_health="/")
    assert refused is None
    api = services[1]
    # The API listens inside the container at the slice's first port, published on loopback.
    assert api["port"] == ps.CONTAINER_INTERNAL_PORTS[0]
    assert publish == ["-p", f"127.0.0.1:{api['probe_port']}:{api['port']}"]
    assert env[contract.INTERNAL_PORT_START_ENV] == str(ps.CONTAINER_INTERNAL_PORTS[0])
    assert all(s["reachable_by_app"] is None for s in services), "no fence in a container"
    monkeypatch.setattr(ps, "_docker_log_tail", lambda *_a, **_k: (
        "Error: connect ECONNREFUSED 127.0.0.1:4100\n"))
    report = ps.container_preview_health(services, refused, container="boss-prev-x",
                                         env={"PORT": "3000"}, within=0)
    assert report["state"] == "degraded"
    assert report["services"][0]["ok"] is True, "the front door answers"
    assert any(r.startswith("api:") for r in report["reasons"]), report
    assert any(r.startswith("port_refused:") for r in report["reasons"]), report
    # The API comes up on its published port: healthy.
    api["probe_port"] = web()
    monkeypatch.setattr(ps, "_docker_log_tail", lambda *_a, **_k: "")
    assert contract.check_services(services)["state"] == "ok"


def test_the_container_preview_publishes_checks_and_records_its_health():
    src = inspect.getsource(ps.start_container_preview)
    assert "container_preview_services(" in src and "*publish_args" in src
    assert "container_preview_health(" in src
    assert "record_preview_health(engine, preview_id, health_report" in src
    assert '"health": health_report' in src
    assert "contract_diagnosis(" in src, "a refused connect is named when it never served"
    monitor = inspect.getsource(ps.monitor_preview_health)
    assert "container_id" in monitor and "_docker_log_tail(" in monitor


def test_a_rootfs_preview_is_checked_at_its_url(web):
    up = ps.rootfs_preview_services(f"http://127.0.0.1:{web(_Signin)}/v1/preview/web/")
    assert contract.check_services(up)["state"] == "ok", "a sign-in page is a live front door"
    down = ps.rootfs_preview_services(f"http://127.0.0.1:{_free_port()}/")
    report = contract.check_services(down)
    assert report["state"] == "degraded" and "refused" in report["reasons"][0]
    src = inspect.getsource(ps.start_rootfs_preview)
    assert "rootfs_preview_services(remote_url)" in src
    assert "record_preview_health(engine, preview_id, health_report" in src


# ── port_refused reaches the serve proof and the test command ─────────────────────────────────

def test_a_failed_test_command_names_the_refused_port():
    out = "FAIL api.test.ts\n  connect ECONNREFUSED 127.0.0.1:5432\n"
    said = contract.with_refused_diagnosis(out)
    assert said.startswith(out) and "[boss] port_refused:" in said
    assert contract.with_refused_diagnosis(said) == said, "said once"
    assert contract.with_refused_diagnosis("1 failed: expected 2") == "1 failed: expected 2"
    from boss_engine.services import governed_code_task_service as gov

    src = inspect.getsource(gov._run_governed_code_task)
    assert src.count("fail_output = _contract_refused(fail_output)") == 2, \
        "both test runners (in-VM and BOSS's own) name it"


def test_the_serve_proof_names_the_refused_port():
    src = inspect.getsource(ps.prove_app_serves)
    assert "contract_diagnosis(" in src and 'record["failure_kind"] = "port_refused"' in src
    why = ps.contract_diagnosis("the app exited (code 1) before serving HTTP: boom",
                                "Error: connect ECONNREFUSED 127.0.0.1:4100", {"PORT": "3000"})
    assert why.startswith("port_refused:")
