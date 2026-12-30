"""The soak's safety rails (tests/soak/soak.py): no Docker, no install, under a second.

  * THE OVERLAY covers every compose service that can run a build or an agent turn, derived from
    the compose file, so a new service cannot be missed (the build-runner was, after #645).
  * `enable` / `disable` run compose the install's way from any directory, and refuse while a
    heavy run holds ~/boss-ops/heavy.lock or the build-runner has a build in it.
  * THE OWNER SESSION signs in once per process, reuses its saved session, never prints a value.
"""
from __future__ import annotations

import copy
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
REPO = HERE.parents[1]
COMPOSE = REPO / "scripts" / "install" / "community-compose.yml"

from soak_harness import docker, overlay  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_install(monkeypatch, tmp_path):
    monkeypatch.setenv("BOSS_SOAK_INSTALL", str(tmp_path / "no-install"))
    monkeypatch.setenv("BOSS_SOAK_OPS_DIR", str(tmp_path / "boss-ops"))
    monkeypatch.setenv("BOSS_SOAK_ACCOUNTS_FILE", str(tmp_path / "no-accounts.json"))
    monkeypatch.setenv("BOSS_SOAK_SESSION_FILE", str(tmp_path / "session.json"))
    monkeypatch.delenv("BOSS_SOAK_API_KEY", raising=False)
    monkeypatch.delenv("BOSS_SOAK_OWNER_CLIENT", raising=False)


# -- the overlay ------------------------------------------------------------------------------ #

def test_every_service_that_runs_builds_is_an_executor():
    cls = overlay.classify(overlay.load(COMPOSE))
    assert {"api", "worker", "build-runner", "runner"} <= set(cls["executors"])
    assert "model-gateway" in cls["key_holders"]
    for quiet in ("db", "web", "egress", "kg-mcp", "mcp-tools"):
        assert quiet not in cls["executors"], quiet


def test_the_checked_in_overlay_covers_every_build_executing_service():
    """Fails when a compose service that runs builds (or holds a model key) lacks the overlay.
    Regenerate with: python3 tests/soak/soak_harness/overlay.py"""
    doc = overlay.load(COMPOSE)
    checked_in = HERE / "compose.scripted.yml"
    assert overlay.covered(doc, yaml.safe_load(checked_in.read_text())) == []
    assert checked_in.read_text() == overlay.generate(doc), (
        "tests/soak/compose.scripted.yml is behind scripts/install/community-compose.yml: "
        "regenerate it: python3 tests/soak/soak_harness/overlay.py")


def test_a_new_engine_service_is_caught_until_the_overlay_covers_it():
    doc = copy.deepcopy(overlay.load(COMPOSE))
    doc["services"]["review-runner"] = {
        "image": "boss-community-api:boss-community",
        "command": ["python", "-m", "apps.api.review_runner"]}
    doc["services"]["new-gateway"] = {"image": "x", "environment": {"MISTRAL_API_KEY": "${M:-}"}}
    stale = yaml.safe_load((HERE / "compose.scripted.yml").read_text())
    gaps = overlay.covered(doc, stale)
    assert any(g.startswith("review-runner: no BOSS_SCRIPTED_ENGINE") for g in gaps)
    assert "new-gateway: MISTRAL_API_KEY not blanked" in gaps
    assert overlay.covered(doc, yaml.safe_load(overlay.generate(doc))) == []
    fresh = yaml.safe_load(overlay.generate(doc))["services"]["api"]["environment"]
    assert fresh["MISTRAL_API_KEY"] == "", "an executor blanks every model key the file names"


def test_the_overlay_masks_logins_and_locks_the_provider():
    svc = yaml.safe_load(overlay.generate(overlay.load(COMPOSE)))["services"]["build-runner"]
    env = svc["environment"]
    assert env["BOSS_SCRIPTED_ENGINE"] == "1" and env["BOSS_PROVIDER_LOCK"] == "scripted"
    assert env["BOSS_SOAK_PAUSE_CLI_LOGINS"] == "1", "the operator's real logins are left alone"
    assert env["ANTHROPIC_API_KEY"] == "" and env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
    assert any(str(v).endswith("/opt/boss-soak/fixture:ro") for v in svc["volumes"])
    tmpfs = {v["target"]: v["tmpfs"]["mode"] for v in svc["volumes"] if isinstance(v, dict)}
    assert tmpfs["/home/boss"] == 0o1777
    for d in ("/home/boss/.claude", "/home/boss/.codex", "/home/boss/.grok"):
        assert tmpfs[d] == 0o555, d
    assert not any(k.startswith("BOSS_") and k.endswith("API_KEY") for k in env), "BOSS's own keys stay"


# -- the CLI logins (2026-12-30: auth.json reappeared under a writable mask) ------------------- #

def _merged(base: dict, over: dict) -> dict:
    """Compose's merge of one service's volumes: by mount target, the later file wins."""
    by_target = {}
    for v in (base.get("volumes") or []) + (over.get("volumes") or []):
        target = v["target"] if isinstance(v, dict) else str(v).split(":")[1]
        by_target[target] = v
    return by_target


def test_a_codex_volume_is_replaced_by_a_read_only_mask():
    """REPRODUCES THE LAPTOP REFUSAL. The compose file mounts ~/.codex as a named volume, and
    BOSS writes a connected CLI's auth.json back into ~/.codex from the secret store. #657's mask
    was an empty WRITABLE tmpfs, so the login came back; the mask must be read-only."""
    doc = overlay.load(COMPOSE)
    for name in ("api", "build-runner", "worker", "runner"):
        base = doc["services"][name]
        assert any(str(v).endswith(":/home/boss/.codex") for v in base["volumes"]), \
            f"{name} mounts ~/.codex as a volume (the reproduction's premise)"
        over = yaml.safe_load(overlay.generate(doc))["services"][name]
        codex = _merged(base, over)["/home/boss/.codex"]
        assert isinstance(codex, dict) and codex["type"] == "tmpfs", "the volume is not mounted"
        assert not codex["tmpfs"]["mode"] & 0o222, "nothing can write auth.json into it"
    old = yaml.safe_load(overlay.generate(doc))
    for svc in old["services"].values():
        for v in svc.get("volumes", []):
            if isinstance(v, dict) and v["target"] == "/home/boss/.codex":
                v.pop("tmpfs")                       # #657's mask: a writable tmpfs
    gaps = overlay.covered(doc, old)
    assert "build-runner: /home/boss/.codex masked but writable (BOSS would restore a login into it)" in gaps


def test_every_engine_cli_home_and_compose_mount_is_masked_read_only():
    """Derived, not listed: every coding CLI the engine declares (cli_harness default_home), every
    compose mount under HOME and every *_HOME / *_CONFIG_DIR variable is a read-only mask."""
    homes, _ = overlay.spec_homes()
    assert {".claude", ".codex", ".grok"} <= set(homes)
    doc = overlay.load(COMPOSE)
    dirs = overlay.credential_dirs(doc["services"]["api"])
    assert {f"/home/boss/{h}" for h in homes} <= set(dirs)
    assert overlay.user_home(doc["services"]["api"]) == "/home/boss", "the Dockerfile's HOME"


def test_a_new_cli_is_masked_without_editing_the_harness(tmp_path):
    root = tmp_path / "src"
    (root / "engine" / "boss_engine" / "services").mkdir(parents=True)
    (root / "engine" / "boss_engine" / "services" / "cli_harness.py").write_text(
        'X = Spec(home_env="NEWCLI_HOME", default_home="~/.newcli")\n')
    (root / "Dockerfile.community").write_text("ENV HOME=/home/agent \\\n")
    svc = {"environment": {"OTHER_CONFIG_DIR": "/home/agent/.other", "HOME": None},
           "volumes": ["vol:/home/agent/.mounted", "x:/var/lib/boss/x"]}
    assert overlay.credential_dirs(svc, root) == ["/home/agent/.mounted", "/home/agent/.newcli",
                                                  "/home/agent/.other"]
    assert overlay.masks(svc, root)[0] == {"type": "tmpfs", "target": "/home/agent",
                                           "tmpfs": {"mode": 0o1777}}


def test_the_guard_finds_a_login_anywhere_under_home(tmp_path):
    import subprocess

    home = tmp_path / "home"
    (home / ".config" / "somecli").mkdir(parents=True)
    (home / ".config" / "somecli" / "auth.json").write_text("{}")
    (home / ".codex").mkdir()
    (home / ".codex" / "auth.json").write_text("")        # empty: not a login
    script = docker.model_probe([], [str(home)], list(overlay.LOGIN_FILES))
    out = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                         env={"PATH": os.environ["PATH"]}).stdout
    assert docker.parse_model_probe(out)["logins"] == [str(home / ".config" / "somecli" / "auth.json")]


# -- enable / disable ------------------------------------------------------------------------- #

def _install(tmp_path: Path) -> Path:
    inst = tmp_path / "boss"
    (inst / "scripts" / "install").mkdir(parents=True)
    (inst / "scripts" / "install" / "community-compose.yml").write_text(COMPOSE.read_text())
    (inst / ".env").write_text("COMPOSE_PROJECT_NAME=\nANTHROPIC_API_KEY=sk-NEVER-PRINTED\n")
    return inst


def _compose_config(args: list[str], ignore_overlay: bool = False) -> str:
    """What `docker compose config --format json` answers for these -f files: services' volumes
    merged by target, the later file winning (long syntax throughout)."""
    files = [args[i + 1] for i, a in enumerate(args) if a == "-f"]
    if ignore_overlay:
        files = files[:1]
    merged: dict = {}
    for f in files:
        doc = yaml.safe_load(Path(f).read_text()) or {}
        for name, svc in (doc.get("services") or {}).items():
            by = merged.setdefault(name, {})
            for v in (svc or {}).get("volumes") or []:
                if isinstance(v, str):
                    src, tgt = v.split(":")[:2]
                    v = {"type": "bind" if src.startswith(("/", ".", "$")) else "volume",
                         "source": src, "target": tgt}
                by[v["target"]] = v
    return json.dumps({"services": {n: {"volumes": list(v.values())} for n, v in merged.items()}})


class Recorder:
    def __init__(self, idle=True, ignore_overlay=False):
        self.calls: list[dict] = []
        self.idle = idle
        self.ignore_overlay = ignore_overlay

    def __call__(self, args, **kw):
        self.calls.append({"args": list(args), "env": dict(kw.get("env") or {})})
        out = _compose_config(list(args), self.ignore_overlay) if "config" in args else ""

        class Done:
            returncode = 0 if (self.idle or "status" not in args) else 1
            stdout, stderr = out, ""
        return Done()


def test_enable_runs_compose_the_install_way_from_any_directory(tmp_path, monkeypatch):
    import soak

    inst = _install(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-from-the-shell")
    monkeypatch.setattr(docker, "services", lambda p: {
        "api": ["boss-community-api-1"], "worker": ["boss-community-worker-1"],
        "build-runner": ["boss-community-build-runner-1"],
        "model-gateway": ["boss-community-model-gateway-1"]})
    rec = Recorder()
    monkeypatch.setattr(soak.subprocess, "run", rec)
    monkeypatch.setattr(overlay.subprocess, "run", rec)
    printed: list[str] = []
    assert soak.toggle(True, inst, dry_run=True, out=printed.append) == 0
    config = next(c for c in rec.calls if "config" in c["args"])
    args = config["args"]
    assert args[:2] == ["docker", "compose"] and args[-3:] == ["config", "--format", "json"]
    assert "[soak enable] compose config: every credential location is a read-only tmpfs" in printed
    assert args[args.index("--project-name") + 1] == "boss-community"
    assert args[args.index("--project-directory") + 1] == str(inst.resolve() / "scripts" / "install")
    assert args[args.index("--env-file") + 1] == str(inst.resolve() / ".env")
    ov = Path(args[args.index("--env-file") - 1])
    assert ov.name == "soak-scripted.compose.yml" and args[args.index("--env-file") - 2] == "-f"
    assert not (inst / ".boss" / ov.name).exists(), "a dry run writes nothing into the install"
    assert overlay.covered(overlay.load(COMPOSE), yaml.safe_load(ov.read_text())) == []
    assert "build-runner" in args[args.index("--profile") + 1:]
    env = config["env"]
    assert "ANTHROPIC_API_KEY" not in env, "a shell key never reaches compose interpolation"
    assert env["BOSS_SOAK_FIXTURE"].endswith("tests/e2e/fixtures/complex-retail")
    rm_at = next(i for i, line in enumerate(printed) if " rm --stop --force " in line)
    up_at = next(i for i, line in enumerate(printed) if " up -d " in line)
    assert rm_at < up_at, "containers are removed before they are created (no inherited volumes)"
    assert " -v" not in printed[rm_at], "named volumes are kept"
    assert not any(" up " in " ".join(c["args"]) or "rm" in c["args"] for c in rec.calls), \
        "a dry run changes nothing"
    up = printed[up_at]
    for svc in ("api", "worker", "build-runner", "model-gateway"):
        assert up.endswith(svc) or f" {svc} " in up, svc
    assert "runner (" in " ".join(printed) or "left alone: runner" in " ".join(printed)
    assert "NEVER-PRINTED" not in "\n".join(printed) and "from-the-shell" not in "\n".join(printed)


def test_enable_refuses_when_composes_merged_config_does_not_mask(tmp_path, monkeypatch):
    """The dry run asserts from compose's own answer, not from the overlay's text."""
    import soak

    inst = _install(tmp_path)
    monkeypatch.setattr(docker, "services", lambda p: {"api": ["a"], "worker": ["w"]})
    rec = Recorder(ignore_overlay=True)
    monkeypatch.setattr(soak.subprocess, "run", rec)
    monkeypatch.setattr(overlay.subprocess, "run", rec)
    printed: list[str] = []
    assert soak.toggle(True, inst, dry_run=True, out=printed.append) == 2
    assert "api: /home/boss/.codex is a volume mount, not the masking tmpfs" in printed[-1]


def test_enable_removes_then_creates_the_containers(tmp_path, monkeypatch):
    import soak

    inst = _install(tmp_path)
    monkeypatch.setattr(docker, "services", lambda p: {"api": ["a"], "worker": ["w"]})
    rec = Recorder()
    monkeypatch.setattr(soak.subprocess, "run", rec)
    monkeypatch.setattr(overlay.subprocess, "run", rec)
    monkeypatch.setattr(soak, "wait_healthy", lambda c, t: [])
    monkeypatch.setattr(soak.guard_mod, "check", lambda p, plan: {"ok": True, "problems": []})
    assert soak.toggle(True, inst, out=lambda line: None) == 0
    verbs = [c["args"][c["args"].index("--env-file") + 2] for c in rec.calls if "--env-file" in c["args"]]
    assert verbs == ["config", "rm", "up"]


def test_enable_and_disable_refuse_while_a_heavy_run_holds_the_lock(tmp_path, monkeypatch):
    import soak

    inst = _install(tmp_path)
    lock = tmp_path / "boss-ops" / "heavy.lock"
    lock.mkdir(parents=True)
    (lock / "pid").write_text(str(os.getpid()))
    (lock / "what").write_text("pytest engine/tests")
    printed: list[str] = []
    for on in (True, False):
        assert soak.toggle(on, inst, out=printed.append) == 2
    assert all("REFUSED" in p and "heavy.lock" in p for p in printed)
    (lock / "pid").write_text("999999")            # a stale lock does not count
    assert overlay.heavy_lock_holder() is None


def test_enable_refuses_while_the_build_runner_has_a_build(tmp_path, monkeypatch):
    import soak

    inst = _install(tmp_path)
    monkeypatch.setattr(docker, "services", lambda p: {
        "api": ["boss-community-api-1"], "build-runner": ["boss-community-build-runner-1"]})
    rec = Recorder(idle=False)
    monkeypatch.setattr(soak.subprocess, "run", rec)
    printed: list[str] = []
    assert soak.toggle(True, inst, out=printed.append) == 2
    assert "has a build in it" in printed[-1]
    assert not any("up" in c["args"] for c in rec.calls), "nothing was recreated"


def test_disable_runs_without_the_overlay(tmp_path, monkeypatch):
    import soak

    inst = _install(tmp_path)
    monkeypatch.setattr(docker, "services", lambda p: {"api": ["a"], "worker": ["w"]})
    rec = Recorder()
    monkeypatch.setattr(soak.subprocess, "run", rec)
    monkeypatch.setattr(overlay.subprocess, "run", rec)
    printed: list[str] = []
    assert soak.toggle(False, inst, dry_run=True, out=printed.append) == 0
    args = rec.calls[-1]["args"]
    assert not any("compose.scripted" in a for a in args)
    assert "BOSS_SOAK_FIXTURE" not in rec.calls[-1]["env"]


# -- the owner session ------------------------------------------------------------------------ #

SECRET = "JBSWY3DPEHPK3PXP"


class FakeBoss(BaseHTTPRequestHandler):
    logins = 0
    sessions: set = set()

    def log_message(self, *a):
        pass

    def _json(self, status, body, cookie=None):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if cookie:
            self.send_header("Set-Cookie", f"boss_session={cookie}; Path=/; HttpOnly; Secure")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _cookie(self):
        raw = self.headers.get("Cookie") or ""
        return dict(p.strip().split("=", 1) for p in raw.split(";") if "=" in p).get("boss_session")

    def do_GET(self):
        if self.path == "/v1/auth/session":
            if self._cookie() in FakeBoss.sessions:
                return self._json(200, {"principal": {"id": "usr_owner"}, "csrf": "c1"})
            return self._json(200, {})
        if self.path == "/v1/expired":
            return self._json(401, {"error": "unauthenticated"})
        return self._json(404, {})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/v1/auth/login":
            FakeBoss.logins += 1
            assert body["password"] == "pw-NEVER-PRINTED"
            return self._json(200, {"next": "mfa"}, cookie="pending")
        if self.path == "/v1/auth/mfa/totp":
            assert len(body["code"]) == 6 and self._cookie() == "pending"
            FakeBoss.sessions.add("s1")
            return self._json(200, {"next": "done"}, cookie="s1")
        return self._json(404, {})


@pytest.fixture
def fake_boss():
    FakeBoss.logins, FakeBoss.sessions = 0, set()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeBoss)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _accounts(tmp_path: Path, monkeypatch) -> Path:
    f = tmp_path / "seed-accounts.json"
    f.write_text(json.dumps({"people": [{"role": "owner", "email": "owner@example.test",
                                         "password": "pw-NEVER-PRINTED", "totp_secret": SECRET}]}))
    os.chmod(f, 0o600)
    monkeypatch.setenv("BOSS_SOAK_ACCOUNTS_FILE", str(f))
    return f


def test_the_owner_signs_in_once_and_the_session_is_reused(fake_boss, tmp_path, monkeypatch, capsys):
    from soak_harness.api import Api, session_file

    _accounts(tmp_path, monkeypatch)
    api = Api(fake_boss)
    assert api.mode == "owner-session" and api.principal == "usr_owner"
    assert FakeBoss.logins == 1
    saved = session_file()
    assert saved.stat().st_mode & 0o077 == 0, "the session file is 0600"
    again = Api(fake_boss)                       # the next process (preflight, then run)
    assert again.principal == "usr_owner" and FakeBoss.logins == 1, "no second sign-in"
    out = capsys.readouterr()
    assert "NEVER-PRINTED" not in out.out + out.err and SECRET not in out.out + out.err
    assert "NEVER-PRINTED" not in repr(api._owner.__dict__)


def test_a_lost_session_is_not_signed_in_again(fake_boss, tmp_path, monkeypatch):
    from soak_harness.api import Api

    _accounts(tmp_path, monkeypatch)
    api = Api(fake_boss)
    FakeBoss.sessions.clear()                    # the API forgot the session
    status, _ = api.get("/v1/expired")
    assert status == 401 and api.auth_lost and FakeBoss.logins == 1


def test_owner_credentials_go_to_localhost_only_and_need_a_private_file(fake_boss, tmp_path,
                                                                        monkeypatch):
    from soak_harness import api as api_mod
    from soak_harness.api import Api

    assert api_mod.is_private(0o100600) and not api_mod.is_private(0o100640)
    assert not api_mod.is_private(0o100604)
    real = api_mod.is_private
    _accounts(tmp_path, monkeypatch)
    monkeypatch.setattr(api_mod, "is_private", lambda mode: False)   # as a group-readable file
    api = Api(fake_boss)
    assert api.mode == "anonymous" and "chmod 600" in api.auth_error and FakeBoss.logins == 0
    monkeypatch.setattr(api_mod, "is_private", real)
    remote = Api("http://127.0.0.1.example.invalid:9")
    assert "localhost only" in remote.auth_error and remote.mode == "anonymous"
    assert FakeBoss.logins == 0
