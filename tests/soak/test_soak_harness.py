"""The soak harness's own checks (tests/soak/soak.py): no Docker, no install, under a second.

The gate is only as honest as its parsing: a reading it could not take must say NOT MEASURED,
never pass; an OOM kill, an API worker restart, a lost build, an orphan left behind or one
`critical` memory reading must each fail it on their own.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import pytest  # noqa: E402

from soak_harness import docker, gate  # noqa: E402
from soak_harness.driver import Driver, PreviewCycler, classify  # noqa: E402

REPO = HERE.parents[1]


@pytest.fixture(autouse=True)
def _no_real_install(monkeypatch, tmp_path):
    """No test reads the real install, its heavy lock or a saved session."""
    monkeypatch.setenv("BOSS_SOAK_INSTALL", str(tmp_path / "no-install"))
    monkeypatch.setenv("BOSS_SOAK_OPS_DIR", str(tmp_path / "boss-ops"))
    monkeypatch.setenv("BOSS_SOAK_ACCOUNTS_FILE", str(tmp_path / "no-accounts.json"))
    monkeypatch.setenv("BOSS_SOAK_SESSION_FILE", str(tmp_path / "session.json"))
    monkeypatch.delenv("BOSS_SOAK_API_KEY", raising=False)
    monkeypatch.delenv("BOSS_SOAK_OWNER_CLIENT", raising=False)
    # Every executor container's ACTUAL mounts: the masks in place (a test overrides this).
    monkeypatch.setattr(docker, "mounts", lambda c: dict(MASKED))


MASKED = {"/home/boss": {"type": "tmpfs", "mode": 0o1777},
          **{f"/home/boss/{d}": {"type": "tmpfs", "mode": 0o555} for d in (".claude", ".codex", ".grok")}}


# -- parsing --------------------------------------------------------------------------------- #

def test_cgroup_reading_has_rss_swap_and_oom_kills():
    out = ("anon 524288000\nfile 104857600\nshmem 0\n---\nlow 0\nhigh 0\nmax 3\noom 2\n"
           "oom_kill 1\n---\n10485760\n")
    assert docker.parse_cgroup(out) == {"rss_mb": 500, "cache_mb": 100, "shmem_mb": 0,
                                        "oom": 2, "oom_kill": 1, "swap_mb": 10}


def test_process_census_finds_orphans_zombies_and_api_workers():
    ps = "\n".join([
        "    1     0     0 Ss  5000   60 docker-init",
        "    8     1  1000 S   5000 2936 python",
        "  130     8  1000 S   4990 635764 python",
        "  131     8  1000 S   4990 490420 python",
        "  129     8  1000 S   4990   16 python",          # resource tracker: not a worker
        "  400   130 61003 S    100 9000 node",            # a build's child, owned: not an orphan
        "  401     1 61004 S    900 9000 node",            # re-parented to init: an orphan
        "  402   130 61005 Z     10    0 npm",             # a zombie
    ])
    census = docker.process_census(docker.parse_ps(ps))
    assert census["api_workers"] == [130, 131]
    assert census["orphans"] == 1 and census["orphan_comms"] == ["node"]
    assert census["zombies"] == 1 and census["sandbox_procs"] == 2


def test_worker_restart_lines_are_counted():
    log = ("INFO: Started server process [12]\n"
           "WARNING: Child process [131] died\n"
           "INFO: Waiting for child process [131]\n"
           "INFO: GET /health 200\n")
    assert docker.count_worker_restarts(log) == 2


# -- the build's class ----------------------------------------------------------------------- #

def test_build_outcomes_are_classed():
    assert classify({"status": "completed", "phase": "done"}) == "ok"
    assert classify({"status": "failed", "phase": "done",
                     "finalize_ctx": {"failure_class": "infra"}}) == "infra"
    assert classify({"status": "failed", "phase": "provisioning"}) == "infra"
    assert classify({"status": "failed", "phase": "review_panel",
                     "finalize_ctx": {"failure_class": "terminal"}}) == "product"
    assert classify({"status": "running", "phase": "awaiting_grant"}, timed_out=True) == "parked"
    assert classify({"status": "running", "phase": "implement"}, timed_out=True) == "lost"
    assert classify(None) == "lost"
    assert classify({"status": "completed"}, regressed=True) == "lost"


class FakeApi:
    """Builds that finish on their third poll; one is sent back to provisioning mid-way."""

    principal = "usr_test"
    auth_lost = False

    def __init__(self):
        self.polls: dict[str, int] = {}
        self.n = 0

    def post(self, path, body=None, **_):
        if path == "/v1/code-tasks":
            assert body["model_config"] == {"default": "scripted"}, "never a real engine"
            self.n += 1
            return 200, {"run_id": f"run-{self.n}"}
        if path.endswith("/preview"):
            return 200, {"id": "prev-1", "status": "starting"}
        return 200, {}

    def get(self, path, **_):
        if path.startswith("/v1/previews/"):
            return 200, {"id": "prev-1", "status": "running"}
        run_id = path.rsplit("/", 1)[-1]
        k = self.polls[run_id] = self.polls.get(run_id, 0) + 1
        if run_id == "run-2":
            phase = ["write_tests", "implement", "provisioning", "done"][min(k - 1, 3)]
        else:
            phase = ["design", "implement", "done"][min(k - 1, 2)]
        return 200, {"id": run_id, "status": "completed" if phase == "done" else "running",
                     "phase": phase, "finalize_ctx": {}}


def test_the_driver_keeps_builds_in_flight_and_records_each_outcome():
    rows: list[dict] = []
    api = FakeApi()
    d = Driver(api, rows.append, concurrency=2, poll=0)
    d.repo_owner, d.repo_name = "local_soak", "lumen"
    import time
    d.loop(deadline=time.monotonic() + 0.05)
    done = {r["run_id"]: r for r in rows if r["kind"] == "build"}
    assert done and all(r["class"] in ("ok", "lost") for r in done.values())
    assert done["run-1"]["class"] == "ok"
    assert done["run-2"]["class"] == "lost" and done["run-2"]["regressed"], \
        "a build sent back to provisioning after it had started is lost work"
    assert not d.inflight


def test_a_preview_cycle_starts_serves_and_stops():
    rows: list[dict] = []
    api = FakeApi()
    c = PreviewCycler(api, Driver(api, rows.append), rows.append, hold=0)
    row = c.cycle_once("run-1")
    assert row["class"] == "ok" and row["preview_id"] == "prev-1" and row["stopped"]


# -- the gate -------------------------------------------------------------------------------- #

def _sample(n, **over):
    s = {"kind": "sample", "at": f"t{n}", "n": n,
         "containers": {"api-1": {"oom_killed": False, "oom_kill_delta": 0, "restart_delta": 0,
                                  "rss_mb": 900}},
         "worker_restart_lines": 0,
         "procs": {"orphans": 0, "zombies": 0},
         "resources": {"level": "ok", "sandbox_orphans": 0},
         "pg": {"total": 20}, "disk": {"free_gb": 100.0}, "vm": {"swap_used_mb": 100}}
    s.update(over)
    return s


def _timeline(samples, builds=None, previews=None):
    rows = [{"kind": "meta", "duration_s": 600, "interval_s": 60, "previews": True,
             "mode": "smoke", "concurrency": 2}]
    rows += samples
    rows += builds if builds is not None else [{"kind": "build", "class": "ok", "run_id": "r1"}]
    rows += previews if previews is not None else [{"kind": "preview", "class": "ok"}]
    rows.append({"kind": "end", "elapsed_s": 600})
    return rows


def _status(result, name):
    return next(c["status"] for c in result["criteria"] if c["criterion"].startswith(name))


def test_a_clean_timeline_passes():
    result = gate.judge(_timeline([_sample(i) for i in range(10)]))
    assert result["verdict"] == "PASS", result["criteria"]


def test_each_breach_fails_the_gate_on_its_own():
    base = [_sample(i) for i in range(10)]
    oom = base[:5] + [_sample(5, containers={"db-1": {"oom_killed": True}})] + base[6:]
    assert _status(gate.judge(_timeline(oom)), "no OOM kills") == gate.FAIL
    restart = base[:5] + [_sample(5, worker_restart_lines=1)] + base[6:]
    assert _status(gate.judge(_timeline(restart)), "no API worker kills") == gate.FAIL
    crit = base[:5] + [_sample(5, resources={"level": "critical"})] + base[6:]
    assert _status(gate.judge(_timeline(crit)), "memory never critical") == gate.FAIL
    left = base[:-1] + [_sample(9, procs={"orphans": 2, "zombies": 0})]
    assert _status(gate.judge(_timeline(left)), "no orphaned processes") == gate.FAIL
    lost = _timeline(base, builds=[{"kind": "build", "class": "infra", "run_id": "r9"}])
    assert _status(gate.judge(lost), "no lost or infra-failed builds") == gate.FAIL
    for r in (oom, restart, crit, left):
        assert gate.judge(_timeline(r))["verdict"] == "FAIL"


def test_a_transient_orphan_the_reaper_clears_is_not_a_failure():
    s = [_sample(i) for i in range(10)]
    s[3] = _sample(3, procs={"orphans": 1, "zombies": 0})
    s[4] = _sample(4, procs={"orphans": 1, "zombies": 0})
    assert _status(gate.judge(_timeline(s)), "no orphaned processes") == gate.PASS


def test_what_was_never_read_is_not_measured_never_passed():
    blind = [_sample(i, containers={}, worker_restart_lines=None, procs=None,
                     resources={"unavailable": 404}) for i in range(10)]
    result = gate.judge(_timeline(blind))
    for name in ("no OOM kills", "no API worker kills", "no orphaned processes",
                 "memory never critical"):
        assert _status(result, name) == gate.NA, name
    assert result["verdict"] == "INCONCLUSIVE"


def test_an_interrupted_run_does_not_pass():
    rows = _timeline([_sample(i) for i in range(10)])
    rows[-1] = {"kind": "end", "elapsed_s": 120}
    assert _status(gate.judge(rows), "ran the whole window") == gate.FAIL


def test_drills_are_judged_and_summarised(tmp_path):
    rows = [{"kind": "meta", "mode": "drill-all"},
            {"kind": "drill", "drill": "api-restart", "passed": True, "detail": "ok"},
            {"kind": "drill", "drill": "runner-kill", "passed": False, "detail": "ended failed"}]
    path = tmp_path / "timeline.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    result = gate.judge(gate.load(path))
    assert result["verdict"] == "FAIL"
    md = gate.markdown(result, "drills")
    assert "| drill: api-restart | PASS |" in md and "| drill: runner-kill | FAIL |" in md


# -- never a paid model ---------------------------------------------------------------------- #

def _fine(engine=True, fixture=True, design=True):
    return lambda c: {"engine": engine, "fixture": fixture, "design": design}


def _access(env=(), logins=(), lock="scripted", paused=True):
    return lambda c, names, homes, files: {"env": list(env), "logins": list(logins),
                                           "provider_lock": lock, "logins_paused": paused}


RUNNING = {"api": ["boss-community-api-1"], "worker": ["boss-community-worker-1"],
           "build-runner": ["boss-community-build-runner-1"],
           "model-gateway": ["boss-community-model-gateway-1"], "kg-mcp": ["boss-community-kg-mcp-1"]}


def test_preflight_refuses_and_says_how_to_enable_when_the_scripted_engine_is_off(monkeypatch):
    import soak

    class Up(FakeApi):
        base_url, mode, auth_error = "http://api.test", "api-key", ""

        def healthy(self):
            return True

    monkeypatch.setattr(docker, "containers", lambda prefix: [f"{prefix}-api-1"])
    monkeypatch.setattr(docker, "services", lambda project: RUNNING)
    monkeypatch.setattr(docker, "model_access", _access())
    monkeypatch.setattr(docker, "scripted_status", _fine(False, False, False))
    out = soak.preflight(Up(), "boss-community")
    assert not out["ready"] and "paid model" in out["refusal"]
    help_text = "\n".join(out["how_to_enable"])
    assert "BOSS_SCRIPTED_ENGINE=1" in help_text and "soak.py enable" in help_text
    monkeypatch.setattr(docker, "scripted_status", _fine())
    ready = soak.preflight(Up(), "boss-community")
    assert ready["ready"], ready["safety_problems"]
    assert {"api", "worker", "build-runner", "runner"} <= set(ready["build_executors"])
    assert "build-runner-1" in ready["per_container"], "the runner is checked, not only the api"


def test_preflight_refuses_when_only_the_build_runner_is_off_the_scripted_engine(monkeypatch):
    """THE GAP THIS FIXES: builds run in the build-runner (#645); api and worker on the scripted
    engine prove nothing about where the build actually runs."""
    import soak

    class Up(FakeApi):
        base_url, mode, auth_error = "http://api.test", "owner-session", ""

        def healthy(self):
            return True

    monkeypatch.setattr(docker, "containers", lambda prefix: [])
    monkeypatch.setattr(docker, "services", lambda project: RUNNING)
    monkeypatch.setattr(docker, "model_access", _access())
    monkeypatch.setattr(docker, "scripted_status",
                        lambda c: {"engine": "build-runner" not in c, "fixture": True, "design": True})
    out = soak.preflight(Up(), "boss-community")
    assert not out["ready"]
    assert any("build-runner-1: BOSS_SCRIPTED_ENGINE missing" in p for p in out["safety_problems"])


def test_a_reachable_key_or_login_or_lock_refuses_and_names_only_the_variable(monkeypatch):
    from soak_harness import guard

    plan = guard.plan(None)
    monkeypatch.setattr(docker, "services", lambda project: RUNNING)
    monkeypatch.setattr(docker, "scripted_status", _fine())
    monkeypatch.setattr(docker, "model_access", _access())
    assert guard.check("boss-community", plan)["ok"]
    monkeypatch.setattr(docker, "model_access", _access(env=["ANTHROPIC_API_KEY"]))
    v = guard.check("boss-community", plan)
    assert not v["ok"] and any("build-runner-1: model credential set: ANTHROPIC_API_KEY" in p
                               for p in v["problems"])
    assert any("model-gateway-1: model credential set" in p for p in v["problems"])
    monkeypatch.setattr(docker, "model_access",
                        _access(logins=["/home/boss/.claude/.credentials.json"]))
    assert any("CLI login present" in p for p in guard.check("boss-community", plan)["problems"])
    monkeypatch.setattr(docker, "model_access", _access(lock=""))
    assert any("provider lock is unset" in p for p in guard.check("boss-community", plan)["problems"])
    monkeypatch.setattr(docker, "model_access", _access(paused=False))
    assert any("BOSS_SOAK_PAUSE_CLI_LOGINS is not 1" in p
               for p in guard.check("boss-community", plan)["problems"])
    monkeypatch.setattr(docker, "services", lambda project: {"api": ["boss-community-api-1"]})
    monkeypatch.setattr(docker, "model_access", _access())
    assert "worker: not running" in guard.check("boss-community", plan)["problems"]


def test_a_container_still_on_the_codex_volume_refuses_the_soak(monkeypatch):
    """THE LAPTOP, 2026-12-30: compose's merged config said tmpfs, the recreated container still
    had `volume /home/boss/.codex`. The guard reads the container's real mounts."""
    from soak_harness import guard

    plan = guard.plan(None)
    monkeypatch.setattr(docker, "services", lambda project: RUNNING)
    monkeypatch.setattr(docker, "scripted_status", _fine())
    monkeypatch.setattr(docker, "model_access", _access())
    live = dict(MASKED, **{"/home/boss/.codex": {"type": "volume", "mode": None}})
    monkeypatch.setattr(docker, "mounts", lambda c: live if "build-runner" in c else dict(MASKED))
    v = guard.check("boss-community", plan)
    assert not v["ok"]
    assert ("boss-community-build-runner-1: /home/boss/.codex is a volume mount, not the masking "
            "tmpfs") in v["problems"]
    assert not any("api-1" in p for p in v["problems"])


def test_the_model_probe_prints_names_never_values(tmp_path):
    import os
    import subprocess

    from soak_harness import overlay

    home = tmp_path / ".claude"
    home.mkdir()
    (home / ".credentials.json").write_text("{\"t\": \"x\"}")
    script = docker.model_probe(["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "bad;name"],
                                [str(home), str(tmp_path / ".codex")], list(overlay.LOGIN_FILES))
    env = {"PATH": os.environ["PATH"], "ANTHROPIC_API_KEY": "sk-ant-NEVER-PRINTED",
           "OPENAI_API_KEY": "", "BOSS_PROVIDER_LOCK": "scripted", "BOSS_SOAK_PAUSE_CLI_LOGINS": "1"}
    out = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True).stdout
    assert "NEVER-PRINTED" not in out
    row = docker.parse_model_probe(out)
    assert row == {"env": ["ANTHROPIC_API_KEY"], "logins": [str(home / ".credentials.json")],
                   "provider_lock": "scripted", "logins_paused": True}


def test_the_driver_refuses_a_build_once_the_scripted_engine_is_gone(monkeypatch):
    rows: list[dict] = []
    api = FakeApi()
    monkeypatch.setattr(docker, "services", lambda project: RUNNING)
    monkeypatch.setattr(docker, "model_access", _access())
    monkeypatch.setattr(docker, "scripted_status",
                        lambda c: {"engine": "build-runner" not in c, "fixture": True, "design": True})
    d = Driver(api, rows.append, prefix="boss-community")
    assert d.start_build() is None and api.n == 0, "nothing was sent to the API"
    assert rows[-1]["class"] == "harness" and d.stop.is_set()
    assert "build-runner" in rows[-1]["detail"]
