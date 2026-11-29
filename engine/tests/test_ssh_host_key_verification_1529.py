"""Tests for BOSSAPP-1529: SSH host key verification (TOFU + strict + card) and per-host SSH keys.

Covers:
  1. SSH never defaults to StrictHostKeyChecking=no (accept-new outside pin, yes when pinned).
  2. Host key recorded at enrolment (TOFU with SHA256 fingerprint shown) and verified strictly.
  3. Changed host key is refused on both deployment_fleet.run_on_host and builtin run_on_host,
     and raises a governed blocking decision card (`action='host_key_changed'`).
  4. Per-host SSH key isolation: a host without its own key cannot silently borrow the global
     SSH key or another host's key; explicit opt-in (`allow_global_ssh_key_fallback=True`)
     succeeds with an explicit warning and audit event.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services import (
    deploy_service,
    deployment_fleet,
    host_key_pin,
    secret_backends,
)
from boss_engine.tools.builtin import build_default_registry

HOST_KEY_A = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeHostKeyForBoss1529Primary0000001"
HOST_KEY_B = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeHostKeyForBoss1529Impostor000002"
KEY_A = "-----BEGIN OPENSSH PRIVATE KEY-----\nKEY-FOR-HOST-A-1529\n-----END OPENSSH PRIVATE KEY-----"
KEY_B = "-----BEGIN OPENSSH PRIVATE KEY-----\nKEY-FOR-HOST-B-1529\n-----END OPENSSH PRIVATE KEY-----"
GLOBAL_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nGLOBAL-FALLBACK-KEY-1529\n-----END OPENSSH PRIVATE KEY-----"


def _sqlite_engine():
    eng = create_engine("sqlite:///:memory:", future=True)
    with eng.begin() as c:
        c.execute(text("""
            CREATE TABLE deployment_hosts (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                name TEXT NOT NULL,
                address TEXT NOT NULL,
                ssh_user TEXT NOT NULL DEFAULT 'root',
                ssh_port INTEGER NOT NULL DEFAULT 22,
                key_secret_ref TEXT,
                key_public TEXT,
                arch TEXT,
                labels TEXT NOT NULL DEFAULT '{}',
                port_min INTEGER NOT NULL DEFAULT 8000,
                port_max INTEGER NOT NULL DEFAULT 8999,
                max_apps INTEGER,
                status TEXT NOT NULL DEFAULT 'verified',
                last_preflight_at TEXT,
                last_preflight TEXT NOT NULL DEFAULT '{}',
                notes TEXT,
                admin_identity_file TEXT,
                created_by TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                host_key_known_hosts TEXT,
                host_key_fingerprint TEXT,
                host_key_pinned_at TEXT,
                host_key_pinned_by TEXT,
                allow_global_ssh_key_fallback BOOLEAN NOT NULL DEFAULT 0
            )
        """))
        c.execute(text("""
            CREATE TABLE secret_refs (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                scope_type TEXT,
                scope_id TEXT,
                ref_kind TEXT,
                ref_key TEXT,
                secret_kind TEXT,
                storage_backend TEXT,
                status TEXT DEFAULT 'active'
            )
        """))
        c.execute(text("""
            CREATE TABLE decisions (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                task_id TEXT,
                question TEXT NOT NULL,
                recommendation TEXT NOT NULL DEFAULT '{}',
                cost_summary TEXT NOT NULL DEFAULT '{}',
                reason TEXT,
                risk_tier INTEGER DEFAULT 2,
                default_action TEXT DEFAULT 'hold',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """))
        c.execute(text("""
            CREATE TABLE events (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                actor TEXT,
                entity_type TEXT,
                entity_id TEXT,
                data TEXT NOT NULL DEFAULT '{}',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """))
    return eng


class _FakeSshServer:
    """Simulates ssh client StrictHostKeyChecking behaviour against a known_hosts file."""

    def __init__(self, key: str = HOST_KEY_A, address: str = "203.0.113.55") -> None:
        self.key = key
        self.address = address
        self.argvs: list[list[str]] = []
        self.executed: list[str] = []

    def run(self, argv, *args, **kwargs):
        line = argv if isinstance(argv, str) else " ".join(argv)
        opts = dict(o.split("=", 1) for o in re.findall(r"(?<=-o )(\S+=\S+)", line))
        self.argvs.append([argv] if isinstance(argv, str) else list(argv))
        mode = opts.get("StrictHostKeyChecking", "ask")
        assert mode != "no", f"StrictHostKeyChecking=no is forbidden: {argv}"
        kh_path = opts.get("UserKnownHostsFile")
        if kh_path:
            known = Path(kh_path).read_text() if Path(kh_path).exists() else ""
            if self.key.split()[1] in known:
                self.executed.append(argv[-1])
                return subprocess.CompletedProcess(argv, 0, "OK\n", "")
            if mode == "accept-new" and not known.strip():
                with open(kh_path, "a") as handle:
                    handle.write(f"[{self.address}]:22 {self.key}\n")
                self.executed.append(argv[-1])
                return subprocess.CompletedProcess(argv, 0, "OK\n", "")
            return subprocess.CompletedProcess(
                argv, 255, "", "Host key verification failed.\n"
            )
        self.executed.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, "OK\n", "")


def _install_sqlite_core_hooks(monkeypatch):
    """Route create_blocking_decision and emit_event to our SQLite tables cleanly."""
    from boss_engine.services import core

    created_decisions: list[dict] = []
    emitted_events: list[dict] = []

    def fake_create_decision(
        connection, project_id, task_id, question, recommendation, cost_summary, reason,
        *, risk_tier=2, default_action="hold",
    ):
        dec_id = f"dec_{len(created_decisions) + 1}"
        connection.execute(
            text(
                "INSERT INTO decisions "
                "(id, project_id, task_id, question, recommendation, cost_summary, "
                " reason, risk_tier, default_action, status) "
                "VALUES (:id, :p, :t, :q, :r, :c, :why, :tier, :da, 'pending')"
            ),
            {
                "id": dec_id,
                "p": project_id,
                "t": task_id,
                "q": question,
                "r": json.dumps(recommendation),
                "c": json.dumps(cost_summary),
                "why": reason,
                "tier": risk_tier,
                "da": default_action,
            },
        )
        created_decisions.append({
            "id": dec_id,
            "project_id": project_id,
            "question": question,
            "recommendation": recommendation,
            "reason": reason,
            "risk_tier": risk_tier,
        })
        return dec_id

    def fake_emit_event(connection, project_id, event_type, actor, entity_type, entity_id, data):
        ev_id = f"ev_{len(emitted_events) + 1}"
        connection.execute(
            text(
                "INSERT INTO events (id, project_id, event_type, actor, entity_type, entity_id, data) "
                "VALUES (:id, :p, :et, :a, :ent, :eid, :d)"
            ),
            {
                "id": ev_id,
                "p": project_id,
                "et": event_type,
                "a": actor,
                "ent": entity_type,
                "eid": entity_id,
                "d": json.dumps(data),
            },
        )
        emitted_events.append({
            "id": ev_id,
            "project_id": project_id,
            "event_type": event_type,
            "actor": actor,
            "entity_id": entity_id,
            "data": data,
        })
        return ev_id

    monkeypatch.setattr(core, "create_blocking_decision", fake_create_decision)
    monkeypatch.setattr(core, "emit_event", fake_emit_event)
    monkeypatch.setattr(deployment_fleet, "emit_event", fake_emit_event)
    return created_decisions, emitted_events


def _seed_host(
    eng,
    *,
    host_id: str,
    name: str,
    address: str = "203.0.113.55",
    project_id: str = "proj_1",
    key_secret_ref: str | None = None,
    allow_global: bool = False,
) -> dict:
    with eng.begin() as c:
        c.execute(
            text(
                "INSERT INTO deployment_hosts "
                "(id, project_id, name, address, ssh_user, ssh_port, key_secret_ref, "
                " status, allow_global_ssh_key_fallback) "
                "VALUES (:id, :p, :n, :a, 'deploy', 22, :k, 'verified', :g)"
            ),
            {
                "id": host_id,
                "p": project_id,
                "n": name,
                "a": address,
                "k": key_secret_ref,
                "g": 1 if allow_global else 0,
            },
        )
        return dict(c.execute(
            text("SELECT * FROM deployment_hosts WHERE id = :i"), {"i": host_id}
        ).mappings().one())


def _seed_secret(eng, *, ref_id: str, project_id: str, scope_id: str, scope_type: str = "deployment_host"):
    with eng.begin() as c:
        c.execute(
            text(
                "INSERT INTO secret_refs (id, project_id, scope_type, scope_id, ref_kind, ref_key) "
                "VALUES (:id, :p, :st, :si, 'database', :rk)"
            ),
            {"id": ref_id, "p": project_id, "st": scope_type, "si": scope_id, "rk": f"K_{ref_id}"},
        )


def test_ssh_options_never_default_to_strict_host_key_checking_no():
    opts = host_key_pin.ssh_options()
    joined = " ".join(opts)
    assert "StrictHostKeyChecking=no" not in joined
    assert "StrictHostKeyChecking=accept-new" in joined


def test_enrolment_records_host_key_and_changed_key_refuses_and_raises_card(monkeypatch):
    eng = _sqlite_engine()
    decisions, events = _install_sqlite_core_hooks(monkeypatch)
    fake_ssh = _FakeSshServer(key=HOST_KEY_A)
    monkeypatch.setattr(deploy_service, "owned_process", SimpleNamespace(run=fake_ssh.run))
    monkeypatch.setattr(secret_backends, "resolve_target_secret", lambda *_a, **_k: KEY_A)

    _seed_secret(eng, ref_id="sref_a", project_id="proj_1", scope_id="dh_alpha")
    host = _seed_host(eng, host_id="dh_alpha", name="alpha", key_secret_ref="sref_a")
    settings = SimpleNamespace(boss_edition="enterprise_self_hosted", ssh_outward_allowed=True)

    # Enrolment records TOFU key and exposes its SHA256 fingerprint to the operator.
    with eng.begin() as c:
        enrolled = host_key_pin.enroll_host_key(c, "dh_alpha", f"[203.0.113.55]:22 {HOST_KEY_A}")
    assert enrolled["pinned"] is True
    assert enrolled["fingerprint"].startswith("SHA256:")
    assert enrolled["pinned_by"] == "enrollment"

    # First run against matching key succeeds strictly with StrictHostKeyChecking=yes.
    with eng.begin() as c:
        res = deployment_fleet.run_on_host(c, settings, host, "uptime", actor="ceo")
    assert res.returncode == 0
    assert "StrictHostKeyChecking=yes" in " ".join(fake_ssh.argvs[-1])
    assert "StrictHostKeyChecking=no" not in " ".join(fake_ssh.argvs[-1])
    assert fake_ssh.executed == ["uptime"]

    # Host key changes (MITM / rebuilt box): refused before running command AND raises a card.
    fake_ssh.key = HOST_KEY_B
    with pytest.raises(host_key_pin.HostKeyChangedError) as exc_info:
        with eng.begin() as c:
            deployment_fleet.run_on_host(c, settings, host, "rm -rf /tmp/never", actor="ceo")

    assert fake_ssh.executed == ["uptime"], "command must not execute after host key mismatch"
    assert exc_info.value.host_id == "dh_alpha"
    assert exc_info.value.decision_id is not None
    assert len(decisions) == 1
    card = decisions[0]
    assert card["reason"] == "host_key_changed"
    assert card["recommendation"]["action"] == "host_key_changed"
    assert card["recommendation"]["host_id"] == "dh_alpha"
    assert card["recommendation"]["expected_fingerprint"] == enrolled["fingerprint"]
    assert any(e["event_type"] == "host.key_changed" and e["entity_id"] == "dh_alpha" for e in events)


def test_builtin_run_on_host_tofu_then_strict_and_raises_card_on_change(monkeypatch):
    eng = _sqlite_engine()
    decisions, events = _install_sqlite_core_hooks(monkeypatch)
    fake_ssh = _FakeSshServer(key=HOST_KEY_A)
    monkeypatch.setattr(deploy_service, "owned_process", SimpleNamespace(run=fake_ssh.run))
    monkeypatch.setattr(secret_backends, "resolve_target_secret", lambda *_a, **_k: KEY_A)

    _seed_secret(eng, ref_id="sref_a", project_id="proj_1", scope_id="dh_alpha")
    _seed_host(eng, host_id="dh_alpha", name="alpha", key_secret_ref="sref_a")

    class _Ctx:
        engine = eng
        settings = SimpleNamespace(
            boss_edition="enterprise_self_hosted",
            agent_host_shell=True,
            ssh_outward_allowed=True,
        )

        @contextmanager
        def begin(self):
            with eng.begin() as conn:
                yield conn

    reg = build_default_registry()

    # First run (unpinned host): TOFU records the key with accept-new, never StrictHostKeyChecking=no.
    first = reg.invoke(
        "run_on_host", _Ctx(), project_id="proj_1", actor="ceo",
        args={"host": "alpha", "command": "echo hello"},
        operator_confirmed=True,
    )
    assert first["ok"] is True, first
    assert "StrictHostKeyChecking=accept-new" in " ".join(fake_ssh.argvs[0])
    assert "StrictHostKeyChecking=no" not in " ".join(fake_ssh.argvs[0])

    with eng.begin() as c:
        stored = host_key_pin.stored(c, "dh_alpha")
    assert stored["host_key_fingerprint"].startswith("SHA256:")

    # Second run with same key uses StrictHostKeyChecking=yes and succeeds.
    second = reg.invoke(
        "run_on_host", _Ctx(), project_id="proj_1", actor="ceo",
        args={"host": "alpha", "command": "echo second"},
        operator_confirmed=True,
    )
    assert second["ok"] is True, second
    assert "StrictHostKeyChecking=yes" in " ".join(fake_ssh.argvs[1])

    # Third run with a DIFFERENT host key is refused and raises a decision card.
    fake_ssh.key = HOST_KEY_B
    third = reg.invoke(
        "run_on_host", _Ctx(), project_id="proj_1", actor="ceo",
        args={"host": "alpha", "command": "echo blocked"},
        operator_confirmed=True,
    )
    assert third["ok"] is False
    assert third["error"] == "host_key_changed"
    assert third["decision_id"] is not None
    assert "echo blocked" not in fake_ssh.executed
    assert len(decisions) == 1
    assert decisions[0]["recommendation"]["action"] == "host_key_changed"
    assert any(e["event_type"] == "host.key_changed" for e in events)


def test_host_without_its_own_key_cannot_borrow_global_or_another_hosts_key(monkeypatch, caplog):
    eng = _sqlite_engine()
    _decisions, events = _install_sqlite_core_hooks(monkeypatch)
    fake_ssh = _FakeSshServer(key=HOST_KEY_A)
    monkeypatch.setattr(deploy_service, "owned_process", SimpleNamespace(run=fake_ssh.run))

    secrets_by_ref = {"sref_alpha": KEY_A, "sref_beta": KEY_B}
    monkeypatch.setattr(
        secret_backends,
        "resolve_target_secret",
        lambda _c, target, _name, _s: secrets_by_ref.get(
            (target.get("secret_refs") or [{}])[0].get("secret_ref_id")
        ),
    )

    _seed_secret(eng, ref_id="sref_alpha", project_id="proj_1", scope_id="dh_alpha")
    _seed_host(eng, host_id="dh_alpha", name="alpha", key_secret_ref="sref_alpha")
    host_no_key = _seed_host(eng, host_id="dh_naked", name="naked", key_secret_ref=None, allow_global=False)
    host_borrowed = _seed_host(eng, host_id="dh_thief", name="thief", key_secret_ref="sref_alpha", allow_global=False)
    host_opt_in = _seed_host(eng, host_id="dh_legacy", name="legacy", key_secret_ref=None, allow_global=True)

    settings = SimpleNamespace(
        boss_edition="enterprise_self_hosted",
        ssh_outward_allowed=True,
        ssh_host_private_key=GLOBAL_KEY,
        ssh_host_private_key_file="",
    )

    # 1. Host with no per-host key CANNOT silently fall back to the global SSH key.
    with pytest.raises(deployment_fleet.HostKeyRequiredError, match="no per-host SSH key"):
        with eng.begin() as c:
            deployment_fleet.run_on_host(c, settings, host_no_key, "uptime", actor="ceo")
    assert fake_ssh.executed == []

    # 2. Host CANNOT borrow another host's key_secret_ref (scope_id mismatch).
    with pytest.raises(deployment_fleet.HostKeyRequiredError, match="cannot borrow another host's SSH key"):
        with eng.begin() as c:
            deployment_fleet.run_on_host(c, settings, host_borrowed, "uptime", actor="ceo")
    assert fake_ssh.executed == []

    # 3. Explicit per-host opt-in (`allow_global_ssh_key_fallback=True`) succeeds WITH a warning + audit event.
    caplog.set_level(logging.WARNING)
    with eng.begin() as c:
        res = deployment_fleet.run_on_host(c, settings, host_opt_in, "uptime", actor="ceo")
    assert res.returncode == 0
    assert fake_ssh.executed == ["uptime"]
    assert "global SSH key fallback" in caplog.text
    assert any(
        e["event_type"] == "host.global_ssh_key_fallback_used" and e["entity_id"] == "dh_legacy"
        for e in events
    )
