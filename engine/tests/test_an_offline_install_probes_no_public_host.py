"""An air-gapped install never probes a public host (deploy-e2e, 2027-01-01).

The environment watcher refreshed its network/DNS readings every 10 s against api.github.com. On
an install inside a boundary that is an outbound attempt every 10 s, found by the air-gapped
reference install's outbound counter. The readings now probe the install's own Git host when it
has one, nothing when the fence admits only the hosts the install lists
(BOSS_EGRESS_CONNECT_DEFAULTS=off), and api.github.com otherwise, as before.
"""
from __future__ import annotations

from contextlib import contextmanager

import pytest

from boss_engine.services import environment_blockers as eb


class _Conn:
    def __init__(self, store: dict) -> None:
        self.store = store

    def execute(self, _sql, params):
        self.store[params["k"]] = params["v"]


class _Engine:
    def __init__(self) -> None:
        self.store: dict = {}

    @contextmanager
    def begin(self):
        yield _Conn(self.store)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in ("BOSS_EGRESS_PROBE_HOST", "BOSS_GITHUB_API_URL", "BOSS_GITLAB_BASE_URL",
                "BOSS_EGRESS_CONNECT_DEFAULTS"):
        monkeypatch.delenv(key, raising=False)


def _probes(seen: list):
    def net(entry):
        seen.append(("net", entry.get("target")))
        return True

    def dns(entry):
        seen.append(("dns", entry.get("target")))
        return True

    return {eb.NETWORK_DOWN: net, eb.DNS: dns, eb.DISK_FULL: lambda entry: True}


def test_a_stock_install_still_probes_github() -> None:
    seen: list = []
    out = eb.refresh_readings(_Engine(), _probes(seen))
    assert ("net", "api.github.com") in seen and ("dns", "api.github.com") in seen
    assert set(out) == {eb.NETWORK_DOWN, eb.DNS, eb.DISK_FULL}


def test_the_fence_without_public_defaults_probes_no_host(monkeypatch) -> None:
    monkeypatch.setenv("BOSS_EGRESS_CONNECT_DEFAULTS", "off")
    seen: list = []
    out = eb.refresh_readings(_Engine(), _probes(seen))
    assert seen == [], "an install that reaches no public host must not probe one"
    assert set(out) == {eb.DISK_FULL}


@pytest.mark.parametrize("key,value,host", [
    ("BOSS_GITHUB_API_URL", "https://ghes.example/api/v3", "ghes.example"),
    ("BOSS_GITLAB_BASE_URL", "https://gitlab.example:8443", "gitlab.example"),
])
def test_a_self_hosted_git_host_is_what_is_probed(monkeypatch, key, value, host) -> None:
    monkeypatch.setenv("BOSS_EGRESS_CONNECT_DEFAULTS", "off")
    monkeypatch.setenv(key, value)
    seen: list = []
    eb.refresh_readings(_Engine(), _probes(seen))
    assert ("net", host) in seen and ("dns", host) in seen


@pytest.mark.parametrize("value", ["off", "none"])
def test_the_probe_can_be_switched_off(monkeypatch, value) -> None:
    monkeypatch.setenv("BOSS_EGRESS_PROBE_HOST", value)
    seen: list = []
    eb.refresh_readings(_Engine(), _probes(seen))
    assert seen == []


def test_no_reading_means_nothing_is_believed() -> None:
    class _C:
        def execute(self, *_a, **_k):
            class _R:
                def scalar(self):
                    return '{"disk_full": {"ok": true, "at": "2027-01-01T00:00:00+00:00"}}'
            return _R()
    confirm = eb.readings_confirm(_C())
    assert confirm(eb.NETWORK_DOWN, "x") is None and confirm(eb.DNS, "x") is None


def test_the_reaper_asks_for_the_test_server_only_with_a_test_database_to_judge(monkeypatch) -> None:
    """Resolving `db-test` leaves the host when nothing answers the name; an install with no test
    database on its server has nothing to decide, so it never asks."""
    from boss_engine.services import resource_reaper as rr

    asked: list = []
    monkeypatch.setattr(rr, "test_server_present", lambda *a, **k: asked.append(1) or False)

    class _Result:
        def __init__(self, value):
            self.value = value

        def scalar(self):
            return self.value

        def all(self):
            return self.value

    class _C:
        def execute(self, sql, *a, **k):
            return _Result("boss" if "current_database()" in str(sql) and "pg_database" not in str(sql) else [])

    class _E:
        @contextmanager
        def connect(self):
            yield _C()

    monkeypatch.delenv("BOSS_ENVIRONMENT", raising=False)
    got = rr.reap_test_databases(_E())
    assert got["dropped"] == [] and asked == []


# ── the Claude CLI's login-status probe (deploy-e2e, 2027-01-01) ──────────────────────────────
# `claude auth status` reads the local login, but the CLI looks up api.anthropic.com before it
# answers, so reading Setup on an air-gapped install was an outbound attempt.

def test_the_claude_login_probe_is_pointed_at_a_closed_local_port_when_air_gapped(monkeypatch):
    from boss_engine.services import cli_harness as ch

    monkeypatch.setenv("BOSS_EGRESS_CONNECT_DEFAULTS", "off")
    got = ch._offline_probe_env("/usr/local/bin/claude", ("auth", "status"))
    assert got == {"ANTHROPIC_BASE_URL": ch.OFFLINE_PROBE_BASE_URL}
    assert ch.OFFLINE_PROBE_BASE_URL.startswith("http://127.0.0.1:")


@pytest.mark.parametrize(("binary", "args"), [
    ("claude", ("--version",)), ("claude", ("-p", "hi")), ("codex", ("auth", "status")),
    ("/bin/echo", ("auth", "status")),
])
def test_no_other_probe_is_redirected(monkeypatch, binary, args):
    from boss_engine.services import cli_harness as ch

    monkeypatch.setenv("BOSS_EGRESS_CONNECT_DEFAULTS", "off")
    assert ch._offline_probe_env(binary, args) == {}


@pytest.mark.parametrize("value", [None, "on", ""])
def test_an_install_with_the_built_in_hosts_is_left_as_it_was(monkeypatch, value):
    from boss_engine.services import cli_harness as ch

    if value is None:
        monkeypatch.delenv("BOSS_EGRESS_CONNECT_DEFAULTS", raising=False)
    else:
        monkeypatch.setenv("BOSS_EGRESS_CONNECT_DEFAULTS", value)
    assert ch._offline_probe_env("claude", ("auth", "status")) == {}


def test_the_probe_environment_carries_the_redirect_to_the_cli(monkeypatch):
    from boss_engine.services import cli_harness as ch

    seen = {}

    class _Proc:
        returncode, stdout, stderr = 0, "{}", ""

    def _run(argv, **kwargs):
        seen.update(kwargs["env"])
        return _Proc()

    monkeypatch.setenv("BOSS_EGRESS_CONNECT_DEFAULTS", "off")
    monkeypatch.setattr(ch.owned_process, "run", _run)
    ch._run_probe("claude", ("auth", "status"))
    assert seen.get("ANTHROPIC_BASE_URL") == ch.OFFLINE_PROBE_BASE_URL
