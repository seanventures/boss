"""A waiting run is resumed by a hook: a named wait one authenticated caller answers (BOSSAPP-1516).

services/run_hooks.py, driven as the API drives it: the workflow advancer woken by NOTIFY moves
the run once a delivery lands. What is held here:

  * a signed delivery resumes the run, and its next step starts within 500 ms;
  * every refusal a sender can cause — unknown, forged, unsigned, stale, expired, answered — is
    the same answer, and the token alone never resumes anything;
  * a retried delivery is a duplicate and resumes once; a payload the schema refuses changes
    nothing; expiry is block, escalate or default, as a gate's SLA is;
  * person / service_account / github / internal policies admit exactly whom they name;
  * a child run's end resolves its parent's "Run another workflow" step through an internal
    hook, in the child's own transaction;
  * the signing secret is never in an event, a step, a run's context or a log line.
"""
from __future__ import annotations

import json
import logging
import time
import uuid

import pytest
from sqlalchemy import text

from boss_engine.services import run_hooks
from boss_engine.services import workflow_capability_runner as runner
from boss_engine.services import workflows

from .test_a_workflow_advances_on_the_event import (  # noqa: F401 - fixtures used by name
    Costs,
    _noop,
    _status,
    _steps_now,
    _until,
    advancer,
)
from .test_workflow_capability_runner import (  # noqa: F401 - fixtures used by name
    RecordingRegistry,
    _publish,
    _start,
    eng,
    project,
)


@pytest.fixture()
def hooked(eng, project):  # noqa: F811
    """The project, with its hook secrets cleaned up after (secret_refs outlives a run)."""
    yield project
    with eng.begin() as c:
        for table in ("run_hooks", "secret_versions", "secret_refs", "inbound_webhooks"):
            try:
                with c.begin_nested():
                    if table == "secret_versions":
                        c.execute(text("DELETE FROM secret_versions WHERE secret_ref_id IN "
                                       "(SELECT id FROM secret_refs WHERE project_id = :p)"),
                                  {"p": project})
                    else:
                        c.execute(text(f"DELETE FROM {table} WHERE project_id = :p"),  # noqa: S608
                                  {"p": project})
            except Exception:  # noqa: BLE001
                pass


def _hook_step(step_id="h", nxt=("b",), **extra):
    return {"id": step_id, "kind": "hook", "caller": {"policy": "hmac"}, "next": list(nxt),
            **extra}


def _run(c, project_id, key, steps, entry="a"):
    _, version = _publish(c, project_id, f"{key}_{uuid.uuid4().hex[:6]}", steps, entry)
    return _start(c, project_id, version["id"], {})["id"]


def _open_hook(eng, run_id, step_id="h"):  # noqa: F811
    with eng.connect() as c:
        return c.execute(text(
            "SELECT h.*, s.output->'hook'->>'path' AS path FROM run_hooks h "
            "JOIN workflow_step_runs s ON s.id = h.step_run_id "
            "WHERE h.run_id = :r AND s.step_id = :s ORDER BY h.created_at DESC LIMIT 1"),
            {"r": run_id, "s": step_id}).mappings().first()


def _sender(eng, hook):  # noqa: F811
    """The sender: the URL's token and the secret it was handed."""
    with eng.connect() as c:
        secret = run_hooks._read_secret(c, hook["project_id"], hook["secret_ref_id"])  # noqa: SLF001
    return hook["path"].rsplit("/", 1)[-1], secret


def _signed(token, secret, body: bytes, *, ts=None, delivery=None, sig=None):
    ts = int(time.time()) if ts is None else ts
    headers = {"x-boss-timestamp": str(ts),
               "x-boss-signature": (sig if sig is not None
                                    else run_hooks.sign(secret, ts, token, body))}
    if delivery:
        headers["x-boss-delivery"] = delivery
    return headers


def _post(eng, token, body, headers):  # noqa: F811
    with eng.begin() as c:
        return run_hooks.receive_signed(c, token, body, headers)


def _waiting_hook_run(eng, project, monkeypatch, **hook):  # noqa: F811
    tool = Costs()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    with eng.begin() as c:
        # The hook is the entry step, so it opens as the run starts, with or without an
        # advancer running the steps around it.
        run_id = _run(c, project, "hooked", [_hook_step(**hook), _noop("b", [])], entry="h")
    return run_id, tool


# ── resume ───────────────────────────────────────────────────────────────────────────────────


def test_a_signed_delivery_resumes_the_run_and_its_next_step_starts_within_500_ms(
        eng, hooked, monkeypatch, advancer):  # noqa: F811
    advancer()
    run_id, _tool = _waiting_hook_run(eng, hooked, monkeypatch,
                                      payload_schema={"type": "object", "required": ["ok"]})
    assert _until(lambda: (_open_hook(eng, run_id) or {}).get("status") == "open", 10), \
        _steps_now(eng, run_id)
    hook = _open_hook(eng, run_id)
    token, secret = _sender(eng, hook)
    body = json.dumps({"ok": True, "order": 42}).encode()
    answered = _post(eng, token, body, _signed(token, secret, body, delivery="d-1"))
    assert answered["status"] == "received", answered
    assert _until(lambda: _status(eng, run_id) == "completed", 5), _steps_now(eng, run_id)
    with eng.connect() as c:
        received = c.execute(text("SELECT received_at FROM run_hooks WHERE id = :h"),
                             {"h": hook["id"]}).scalar()
        started = c.execute(text("SELECT started_at FROM workflow_step_runs "
                                 "WHERE workflow_run_id = :r AND step_id = 'b'"),
                            {"r": run_id}).scalar()
        out = c.execute(text("SELECT output FROM workflow_step_runs WHERE workflow_run_id = :r "
                             "AND step_id = 'h'"), {"r": run_id}).scalar()
    assert (started - received).total_seconds() < 0.5, (started - received)
    assert out["payload"] == {"ok": True, "order": 42} and out["received_via"] == "hmac"


def test_a_retried_delivery_is_a_duplicate_and_resumes_the_run_once(
        eng, hooked, monkeypatch):  # noqa: F811
    run_id, _tool = _waiting_hook_run(eng, hooked, monkeypatch)
    hook = _open_hook(eng, run_id)
    token, secret = _sender(eng, hook)
    body = b'{"n": 1}'
    first = _post(eng, token, body, _signed(token, secret, body, delivery="evt-7"))
    again = _post(eng, token, body, _signed(token, secret, body, delivery="evt-7"))
    assert first["status"] == "received" and again["status"] == "duplicate", (first, again)
    # Without a delivery id, the signed timestamp and body are the key: an exact replay too.
    ts = int(time.time())
    with eng.connect() as c:
        rows = c.execute(text("SELECT count(*) FROM run_hook_deliveries WHERE hook_id = :h"),
                         {"h": hook["id"]}).scalar()
        events = c.execute(text("SELECT count(*) FROM events WHERE event_type = 'hook.received' "
                                "AND entity_id = :r"), {"r": run_id}).scalar()
        succeeded = c.execute(text(
            "SELECT count(*) FROM workflow_step_runs WHERE workflow_run_id = :r AND step_id = 'h' "
            "AND status = 'succeeded'"), {"r": run_id}).scalar()
    assert rows == 1 and events == 1 and succeeded == 1
    # A NEW delivery to an answered hook is the one refusal, not a second resume.
    other = _post(eng, token, b'{"n": 2}', _signed(token, secret, b'{"n": 2}', ts=ts,
                                                    delivery="evt-8"))
    assert other == run_hooks.REFUSED


def test_every_refusal_a_sender_can_cause_reads_the_same(eng, hooked, monkeypatch):  # noqa: F811
    run_id, _tool = _waiting_hook_run(eng, hooked, monkeypatch)
    hook = _open_hook(eng, run_id)
    token, secret = _sender(eng, hook)
    body = b'{"x": 1}'
    answers = {
        "unknown token": _post(eng, run_hooks.new_token(), body,
                               _signed("t", secret, body)),
        "garbage token": _post(eng, "../../etc/passwd", body, _signed("t", secret, body)),
        "no signature": _post(eng, token, body, {"x-boss-timestamp": str(int(time.time()))}),
        "forged": _post(eng, token, body, _signed(token, "rhsec_not_it", body)),
        "stale": _post(eng, token, body, _signed(token, secret, body, ts=int(time.time()) - 3600)),
        "tampered body": _post(eng, token, b'{"x": 2}', _signed(token, secret, body)),
    }
    assert all(a == run_hooks.REFUSED for a in answers.values()), answers
    with eng.connect() as c:
        state = c.execute(text("SELECT status, refused_count FROM run_hooks WHERE id = :h"),
                          {"h": hook["id"]}).mappings().first()
    assert state["status"] == "open" and state["refused_count"] >= 4
    assert _steps_now(eng, run_id)["h"]["status"] == "waiting"
    # Expired: the same answer, even correctly signed.
    with eng.begin() as c:
        c.execute(text("UPDATE run_hooks SET status = 'expired' WHERE id = :h"), {"h": hook["id"]})
    assert _post(eng, token, body, _signed(token, secret, body)) == run_hooks.REFUSED


def test_a_payload_the_schema_refuses_changes_nothing(eng, hooked, monkeypatch):  # noqa: F811
    run_id, _tool = _waiting_hook_run(eng, hooked, monkeypatch, payload_schema={
        "type": "object", "required": ["verdict"], "additionalProperties": False,
        "properties": {"verdict": {"type": "string", "enum": ["pass", "fail"]}}})
    hook = _open_hook(eng, run_id)
    token, secret = _sender(eng, hook)
    for bad in (b'{"verdict": "maybe"}', b'{}', b'{"verdict": "pass", "extra": 1}', b'[1]',
                b'not json'):
        answer = _post(eng, token, bad, _signed(token, secret, bad, delivery=bad.hex()[:20]))
        assert answer["status"] == "invalid" and answer["problems"], (bad, answer)
    assert _steps_now(eng, run_id)["h"]["status"] == "waiting"
    good = b'{"verdict": "pass"}'
    # The refused attempt never took its delivery id: the corrected one goes through.
    assert _post(eng, token, good, _signed(token, secret, good))["status"] == "received"


# ── expiry ───────────────────────────────────────────────────────────────────────────────────


def _expire_now(eng, run_id):  # noqa: F811
    with eng.begin() as c:
        c.execute(text("UPDATE run_hooks SET expires_at = now() - interval '1 second' "
                       "WHERE run_id = :r AND status = 'open'"), {"r": run_id})
        c.execute(text("UPDATE workflow_step_runs SET run_after = now() - interval '1 second' "
                       "WHERE workflow_run_id = :r AND step_kind = 'hook'"), {"r": run_id})


def test_expiry_block_stops_the_run_at_the_step_with_why(eng, hooked, monkeypatch):  # noqa: F811
    run_id, _tool = _waiting_hook_run(eng, hooked, monkeypatch, on_expiry="block")
    _expire_now(eng, run_id)
    with eng.begin() as c:
        assert workflows.a_wait_is_over(c, run_id)
        workflows.advance_run(c, hooked, run_id)
    steps = _steps_now(eng, run_id)
    assert steps["h"]["status"] == "failed" and "expired" in steps["h"]["last_error"]
    assert _status(eng, run_id) == "failed"
    assert _open_hook(eng, run_id)["status"] == "expired"


def test_expiry_default_goes_on_with_the_default_payload(eng, hooked, monkeypatch):  # noqa: F811
    run_id, _tool = _waiting_hook_run(eng, hooked, monkeypatch, on_expiry="default",
                                      default_payload={"verdict": "pass"})
    _expire_now(eng, run_id)
    with eng.begin() as c:
        swept = runner.sweep_gate_timeouts(c, project_id=hooked)
    assert swept["hooks"]["expired"], swept
    out = _steps_now(eng, run_id)["h"]
    assert out["status"] == "succeeded" and out["output"]["payload"] == {"verdict": "pass"}
    assert out["output"]["defaulted"] is True


def test_expiry_escalate_says_so_once_and_keeps_waiting(eng, hooked, monkeypatch):  # noqa: F811
    run_id, _tool = _waiting_hook_run(eng, hooked, monkeypatch, on_expiry="escalate")
    _expire_now(eng, run_id)
    for _ in range(3):
        with eng.begin() as c:
            workflows.advance_run(c, hooked, run_id)
    with eng.connect() as c:
        said = c.execute(text("SELECT count(*) FROM events WHERE project_id = :p "
                              "AND event_type = 'workflow.hook_escalated'"),
                         {"p": hooked}).scalar()
        assert not workflows.a_wait_is_over(c, run_id)
    assert said == 1
    assert _steps_now(eng, run_id)["h"]["status"] == "waiting"
    hook = _open_hook(eng, run_id)
    assert hook["status"] == "open"   # an escalated hook can still be answered
    token, secret = _sender(eng, hook)
    assert _post(eng, token, b"{}", _signed(token, secret, b"{}"))["status"] == "received"


def test_retention_drops_a_received_payload(eng, hooked, monkeypatch):  # noqa: F811
    run_id, _tool = _waiting_hook_run(eng, hooked, monkeypatch)
    hook = _open_hook(eng, run_id)
    token, secret = _sender(eng, hook)
    _post(eng, token, b'{"a": 1}', _signed(token, secret, b'{"a": 1}', delivery="r1"))
    with eng.begin() as c:
        c.execute(text("UPDATE run_hooks SET retain_until = now() - interval '1 second' "
                       "WHERE id = :h"), {"h": hook["id"]})
        swept = run_hooks.sweep(c, project_id=hooked)
        row = c.execute(text("SELECT status, payload FROM run_hooks WHERE id = :h"),
                        {"h": hook["id"]}).mappings().first()
        kept = c.execute(text("SELECT count(*) FROM run_hook_deliveries WHERE hook_id = :h"),
                         {"h": hook["id"]}).scalar()
    assert swept["disposed"] == 1 and row["status"] == "disposed" and row["payload"] is None
    assert kept == 0


# ── who may resume ───────────────────────────────────────────────────────────────────────────


def _policy_hook(eng, project, policy, monkeypatch):  # noqa: F811
    tool = Costs()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    with eng.begin() as c:
        run_id = _run(c, project, "policy", [
            {"id": "gate", "kind": "decision", "question": "Go?", "next": ["h"]},
            {"id": "h", "kind": "hook", "caller": policy, "next": ["b"]}, _noop("b", [])],
            entry="gate")
    return run_id


def test_a_person_hook_admits_a_member_with_the_permission_and_no_one_else(
        eng, hooked, monkeypatch):  # noqa: F811
    with eng.begin() as c:
        run_id = _run(c, hooked, "person", [
            {"id": "h", "kind": "hook", "caller": {"policy": "person"}, "next": ["b"]},
            _noop("b", [])], entry="h")
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([Costs()]))
    hook = _open_hook(eng, run_id)
    members = {"alice"}
    monkeypatch.setattr(run_hooks, "_member_holds",
                        lambda _c, _p, actor, permission: actor in members
                        and permission == run_hooks.RESUME_PERMISSION)
    with eng.begin() as c:
        for caller in (run_hooks.Caller(kind="person", actor="mallory"),
                       run_hooks.Caller(kind="agent", actor="alice"),
                       run_hooks.Caller(kind="hmac", actor="signed_sender"),
                       run_hooks.Caller(kind="service_account", actor="alice",
                                        principal_id="sva_x")):
            assert run_hooks.resume_authenticated(
                c, run_id=run_id, hook_id=hook["id"], payload={}, caller=caller) == \
                run_hooks.REFUSED, caller
        # The right hook id under ANOTHER run is the same refusal.
        assert run_hooks.resume_authenticated(
            c, run_id="wfr_other", hook_id=hook["id"], payload={},
            caller=run_hooks.Caller(kind="person", actor="alice")) == run_hooks.REFUSED
        answered = run_hooks.resume_authenticated(
            c, run_id=run_id, hook_id=hook["id"], payload={"ok": 1},
            caller=run_hooks.Caller(kind="person", actor="alice"), delivery_id="p1")
    assert answered["status"] == "received"
    assert _steps_now(eng, run_id)["h"]["output"]["received_by"] == "alice"


def test_a_person_hook_keeps_separation_of_duties(eng, hooked, monkeypatch):  # noqa: F811
    run_id = _policy_hook(eng, hooked, {"policy": "person", "distinct_from": ["gate"]},
                          monkeypatch)
    with eng.begin() as c:
        decision = c.execute(text("SELECT decision_id FROM workflow_step_runs "
                                  "WHERE workflow_run_id = :r AND step_id = 'gate'"),
                             {"r": run_id}).scalar()
        c.execute(text("UPDATE decisions SET status = 'approved', approved_by = 'alice', "
                       "approved_at = now() WHERE id = :d"), {"d": decision})
        workflows.advance_run(c, hooked, run_id)
    hook = _open_hook(eng, run_id)
    assert hook is not None and hook["status"] == "open"
    monkeypatch.setattr(run_hooks, "_member_holds", lambda *_a: True)
    with eng.begin() as c:
        same = run_hooks.resume_authenticated(
            c, run_id=run_id, hook_id=hook["id"], payload={},
            caller=run_hooks.Caller(kind="person", actor="alice"))
        other = run_hooks.resume_authenticated(
            c, run_id=run_id, hook_id=hook["id"], payload={},
            caller=run_hooks.Caller(kind="person", actor="bob"))
    assert same == run_hooks.REFUSED and other["status"] == "received"


def test_a_service_account_hook_needs_the_scope_and_the_named_account(
        eng, hooked, monkeypatch):  # noqa: F811
    with eng.begin() as c:
        run_id = _run(c, hooked, "sa", [
            {"id": "h", "kind": "hook",
             "caller": {"policy": "service_account", "principal_id": "sva_ci"},
             "next": ["b"]}, _noop("b", [])], entry="h")
    hook = _open_hook(eng, run_id)
    monkeypatch.setattr(run_hooks, "_principal_holds",
                        lambda _c, _p, principal, permission: principal in ("sva_ci", "sva_x"))
    sa = run_hooks.Caller
    with eng.begin() as c:
        for caller in (sa(kind="service_account", actor="x", principal_id="sva_x"),   # not named
                       sa(kind="service_account", actor="ci", principal_id="sva_ci",
                          scopes=frozenset({"workflow_run:read"})),                     # no scope
                       sa(kind="service_account", actor="ci", principal_id="sva_ci",
                          project_ids=frozenset({"p_elsewhere"})),                     # other project
                       sa(kind="person", actor="ci", principal_id="sva_ci")):
            assert run_hooks.resume_authenticated(
                c, run_id=run_id, hook_id=hook["id"], payload={}, caller=caller) == \
                run_hooks.REFUSED, caller
        ok = run_hooks.resume_authenticated(
            c, run_id=run_id, hook_id=hook["id"], payload={},
            caller=sa(kind="service_account", actor="ci", principal_id="sva_ci",
                      scopes=frozenset({run_hooks.RESUME_PERMISSION})))
    assert ok["status"] == "received"


def _inbound(eng, project_id, event, body):  # noqa: F811
    with eng.begin() as c:
        iid = f"iwh_{uuid.uuid4().hex[:10]}"
        c.execute(text(
            "INSERT INTO inbound_webhooks (id, project_id, source, delivery_key, "
            "repo_full_name, provider_event, action, status, signature_status, payload_hash, "
            "payload) VALUES (:i, :p, 'github', :d, 'O/App', :e, 'completed', "
            "'accepted', 'valid', 'h', CAST(:b AS JSONB))"),
            {"i": iid, "p": project_id, "d": f"d-{uuid.uuid4().hex[:8]}", "e": event,
             "b": json.dumps({event: body})})
        return run_hooks.route_github_event(c, inbound_webhook_id=iid)


def _github_run(eng, project_id, sha="abc123"):  # noqa: F811
    with eng.begin() as c:
        _, version = _publish(c, project_id, f"gh_{uuid.uuid4().hex[:6]}", [
            {"id": "h", "kind": "hook", "caller": {"policy": "github"},
             "token": "github:check:{input.repository}:{input.sha}:Build / Test",
             "next": ["b"]},
            _noop("b", [])], "h")
        return _start(c, project_id, version["id"], {"repository": "o/app", "sha": sha})["id"]


def test_a_github_event_resumes_only_its_own_projects_hook_for_the_named_check(
        eng, hooked, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([Costs()]))
    with eng.begin() as c:
        run_id = _run(c, hooked, "gh", [
            {"id": "h", "kind": "hook", "caller": {"policy": "github"},
             "token": "github:check:{input.repository}:{input.sha}:build", "next": ["b"]},
            _noop("b", [])], entry="h")
    # The token resolves from the run's input; this run had none, so the step says why.
    assert "repository" in (_steps_now(eng, run_id)["h"]["last_error"] or "")
    run_id = _github_run(eng, hooked)
    passed = {"head_sha": "ABC123", "conclusion": "success", "status": "completed"}
    # ANOTHER CHECK FINISHING FIRST (a ten-second lint) releases nothing; nor does a check suite.
    assert _inbound(eng, hooked, "check_run", {**passed, "name": "lint"}) == []
    assert _inbound(eng, hooked, "check_suite", passed) == []
    with eng.begin() as c:
        other_project = c.execute(text("SELECT id FROM projects WHERE id <> :p LIMIT 1"),
                                  {"p": hooked}).scalar()
    if other_project:
        assert _inbound(eng, other_project, "check_run", {**passed, "name": "Build / Test"}) == []
    assert _steps_now(eng, run_id)["h"]["status"] == "waiting"
    done = _inbound(eng, hooked, "check_run", {**passed, "name": "Build / Test"})
    assert [d["status"] for d in done] == ["received"], done
    out = _steps_now(eng, run_id)["h"]["output"]
    assert out["payload"]["conclusion"] == "success" and out["payload"]["passed"] is True
    assert out["received_via"] == "github"


def test_a_failed_check_fails_the_step_it_never_reads_as_success(eng, hooked, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([Costs()]))
    run_id = _github_run(eng, hooked, sha="def456")
    done = _inbound(eng, hooked, "check_run", {"head_sha": "def456", "conclusion": "failure",
                                               "status": "completed", "name": "Build / Test"})
    assert [d["status"] for d in done] == ["received"], done
    step = _steps_now(eng, run_id)["h"]
    assert step["status"] == "failed" and "concluded failure" in step["last_error"]
    assert (_steps_now(eng, run_id).get("b") or {}).get("status") in (None, "pending")


def test_an_internal_hook_is_never_a_workflows_to_open_or_a_networks_to_answer():
    step = {"id": "h", "kind": "hook", "caller": {"policy": "internal"}}
    assert any(f == "caller" for f, _ in run_hooks.step_spec_problems(step))
    for kind in ("person", "service_account", "hmac", "github", "agent"):
        with pytest.raises(run_hooks.HookRefused):
            run_hooks.authorize(None, {"caller_policy": {"policy": "internal"},
                                       "project_id": "p", "run_id": "r"},
                                run_hooks.Caller(kind=kind, actor="x"))


def test_a_hook_step_is_checked_when_it_is_published():
    step = {"id": "h", "kind": "hook", "caller": {"policy": "nobody"},
            "payload_schema": {"type": "thing", "oneOf": []}, "on_expiry": "default",
            "expires_in_seconds": 0}
    fields = {f for f, _ in run_hooks.step_spec_problems(step)}
    assert {"caller", "payload_schema", "expires_in_seconds", "default_payload"} <= fields
    fine = {"id": "h", "kind": "hook", "caller": "person",
            "payload_schema": {"type": "object", "properties": {"n": {"type": "integer"}}}}
    assert run_hooks.step_spec_problems(fine) == []
    assert fine["caller"] == {"policy": "person", "permission": "run_hook:resume"}
    assert fine["on_expiry"] == "block" and fine["expires_in_seconds"] == 7 * 24 * 3600
    gh = {"id": "h", "kind": "hook", "caller": {"policy": "github"}}
    assert any(f == "token" for f, _ in run_hooks.step_spec_problems(gh))


# ── child runs ───────────────────────────────────────────────────────────────────────────────


def test_a_child_runs_end_releases_its_parent_through_an_internal_hook(
        eng, hooked, monkeypatch, advancer):  # noqa: F811
    tool = Costs()
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([tool]))
    advancer()
    with eng.begin() as c:
        _, child = _publish(c, hooked, f"child_{uuid.uuid4().hex[:6]}", [_noop("c1", [])], "c1")
        run_id = _run(c, hooked, "parent", [
            _noop("a", ["sub"]),
            {"id": "sub", "kind": "subworkflow",
             "binding": {"workflow_version_id": child["id"]}, "next": ["b"]},
            _noop("b", [])])
    assert _until(lambda: _status(eng, run_id) == "completed", 10), _steps_now(eng, run_id)
    with eng.connect() as c:
        hook = c.execute(text(
            "SELECT h.status, h.purpose, h.caller_policy, h.received_at, s.child_workflow_run_id "
            "FROM run_hooks h JOIN workflow_step_runs s ON s.id = h.step_run_id "
            "WHERE h.run_id = :r"), {"r": run_id}).mappings().one()
        child_done = c.execute(text(
            "SELECT completed_at FROM workflow_runs WHERE id = :c"),
            {"c": hook["child_workflow_run_id"]}).scalar()
        sub = c.execute(text("SELECT completed_at FROM workflow_step_runs "
                             "WHERE workflow_run_id = :r AND step_id = 'sub'"),
                        {"r": run_id}).scalar()
    assert hook["status"] == "received" and hook["purpose"] == "subworkflow"
    assert hook["caller_policy"] == {"policy": "internal"}
    # Released IN the child's own transaction: the step ended when the child did.
    assert abs((sub - child_done).total_seconds()) < 0.05, (sub, child_done)


def test_a_failed_child_blocks_its_parent_through_the_hook(eng, hooked, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([Costs()]))
    with eng.begin() as c:
        _, child = _publish(c, hooked, f"child_{uuid.uuid4().hex[:6]}", [_noop("c1", [])], "c1")
        run_id = _run(c, hooked, "parent_fail", [
            {"id": "sub", "kind": "subworkflow",
             "binding": {"workflow_version_id": child["id"]}, "next": []}], entry="sub")
        child_id = c.execute(text("SELECT child_workflow_run_id FROM workflow_step_runs "
                                  "WHERE workflow_run_id = :r"), {"r": run_id}).scalar()
        workflows.cancel_run(c, project_id=hooked, run_id=child_id, actor="test",
                             reason="stopped by a person")
    assert _status(eng, run_id) == "blocked"
    with eng.connect() as c:
        assert c.execute(text("SELECT status FROM run_hooks WHERE run_id = :r"),
                         {"r": run_id}).scalar() == "received"


# ── secrets ──────────────────────────────────────────────────────────────────────────────────


def test_the_signing_secret_is_never_in_an_event_a_step_or_a_log(
        eng, hooked, monkeypatch, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    run_id, _tool = _waiting_hook_run(eng, hooked, monkeypatch)
    hook = _open_hook(eng, run_id)
    token, secret = _sender(eng, hook)
    _post(eng, token, b"{}", _signed(token, "rhsec_wrong", b"{}"))
    with eng.begin() as c:
        rotated = run_hooks.rotate_secret(c, project_id=hooked, run_id=run_id,
                                          hook_id=hook["id"], actor="test")
    new = rotated["secret"]
    assert new != secret and new.startswith("rhsec_")
    # The old secret stops verifying at once; the new one works.
    assert _post(eng, token, b"{}", _signed(token, secret, b"{}")) == run_hooks.REFUSED
    assert _post(eng, token, b"{}", _signed(token, new, b"{}"))["status"] == "received"
    with eng.connect() as c:
        events = json.dumps([dict(r) for r in c.execute(text(
            "SELECT event_type, data FROM events WHERE project_id = :p"),
            {"p": hooked}).mappings()], default=str)
        stored = json.dumps([dict(r) for r in c.execute(text(
            "SELECT s.output, r.context FROM workflow_step_runs s "
            "JOIN workflow_runs r ON r.id = s.workflow_run_id WHERE r.id = :r"),
            {"r": run_id}).mappings()], default=str)
        hooks_row = json.dumps(dict(c.execute(text("SELECT * FROM run_hooks WHERE id = :h"),
                                              {"h": hook["id"]}).mappings().one()), default=str)
    for value in (secret, new):
        assert value not in events and value not in stored and value not in hooks_row
        assert value not in caplog.text
    assert "hook.created" in events and "hook.received" in events
    assert token not in hooks_row   # the hook keeps only the token's hash


# ── the security review of #402 ─────────────────────────────────────────────────────────────


def _named_secret(eng, project_id, name="partner_key"):  # noqa: F811
    from boss_engine.config import get_settings
    from boss_engine.services.secret_backends import default_secret_backend
    from boss_engine.services.secrets_service import put_secret

    value = "rhsec_shared_" + uuid.uuid4().hex
    with eng.begin() as c:
        settings = get_settings()
        put_secret(c, settings, project_id=project_id, name=name, value=value,
                   backend=default_secret_backend(settings), actor="test")
    return value


def _fixed_token_run(eng, project_id, token):  # noqa: F811
    with eng.begin() as c:
        return _run(c, project_id, "fixed", [
            {"id": "h", "kind": "hook", "caller": {"policy": "hmac", "secret": "partner_key"},
             "token": token, "next": ["b"]}, _noop("b", [])], entry="h")


def test_a_delivery_signed_for_one_hook_never_verifies_at_another_sharing_its_secret(
        eng, hooked, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([Costs()]))
    secret = _named_secret(eng, hooked)
    staging = f"deploy-staging-{uuid.uuid4().hex[:6]}"
    prod = f"deploy-prod-{uuid.uuid4().hex[:6]}"
    staging_run, prod_run = _fixed_token_run(eng, hooked, staging), _fixed_token_run(eng, hooked, prod)
    body = b'{"go": true}'
    captured = _signed(staging, secret, body, delivery="evt-stage")
    # Replayed at production's URL: the token is inside the signature, so it does not verify.
    assert _post(eng, prod, body, captured) == run_hooks.REFUSED
    assert _steps_now(eng, prod_run)["h"]["status"] == "waiting"
    assert _post(eng, staging, body, captured)["status"] == "received"
    assert _steps_now(eng, staging_run)["h"]["status"] == "succeeded"


def test_a_delivery_replayed_into_a_later_hook_with_the_same_token_is_refused(
        eng, hooked, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([Costs()]))
    secret = _named_secret(eng, hooked)
    token = f"order-{uuid.uuid4().hex[:8]}"
    first = _fixed_token_run(eng, hooked, token)
    body = b'{"paid": true}'
    for delivery in ("evt-1", None):        # with a delivery id, and keyed by the signature
        captured = _signed(token, secret, body, delivery=delivery)
        if delivery is None:
            first = _fixed_token_run(eng, hooked, token)
        assert _post(eng, token, body, captured)["status"] == "received"
        later = _fixed_token_run(eng, hooked, token)     # the same token, answered again later
        assert _post(eng, token, body, captured) == run_hooks.REFUSED, delivery
        assert _steps_now(eng, later)["h"]["status"] == "waiting"
        # A FRESH delivery from the sender is taken.
        fresh = _signed(token, secret, body, delivery=f"new-{delivery}")
        assert _post(eng, token, body, fresh)["status"] == "received"
    assert _steps_now(eng, first)["h"]["status"] == "succeeded"


def test_a_late_delivery_past_expiry_is_refused_before_any_sweep(eng, hooked, monkeypatch):  # noqa: F811
    run_id, _tool = _waiting_hook_run(eng, hooked, monkeypatch, on_expiry="block")
    hook = _open_hook(eng, run_id)
    token, secret = _sender(eng, hook)
    with eng.begin() as c:
        c.execute(text("UPDATE run_hooks SET expires_at = now() - interval '1 second' "
                       "WHERE id = :h"), {"h": hook["id"]})
    assert _post(eng, token, b"{}", _signed(token, secret, b"{}")) == run_hooks.REFUSED
    assert _steps_now(eng, run_id)["h"]["status"] == "waiting"   # left for on_expiry: block


def test_a_permission_no_legacy_capability_carries_is_held_by_no_legacy_member(
        eng, hooked):  # noqa: F811
    assert run_hooks._legacy_permission("deployment:production") is None  # noqa: SLF001
    assert run_hooks._legacy_permission("run_hook:resume") == "workflow_execute"  # noqa: SLF001
    with eng.connect() as c:
        # 'ceo' holds every legacy capability; a narrow permission still is not widened.
        assert not run_hooks._member_holds(c, "boss-dogfood", "ceo",  # noqa: SLF001
                                           "deployment:production")


def test_a_token_is_unique_per_project_and_the_refusal_names_no_other_project(
        eng, hooked, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runner, "_tool_registry", lambda: RecordingRegistry([Costs()]))
    token = f"shared-{uuid.uuid4().hex[:8]}"
    with eng.begin() as c:
        mine = _run(c, hooked, "u1", [{"id": "h", "kind": "hook", "caller": "hmac",
                                       "token": token, "next": []}], entry="h")
        other = c.execute(text("SELECT id FROM projects WHERE id <> :p LIMIT 1"),
                          {"p": hooked}).scalar()
        theirs = run_hooks.create_hook(c, run_id=mine, project_id=other, step_run_id=None,
                                       policy="internal", token=token) if other else None
    assert theirs is None or theirs["id"]        # another project may hold the same token
    with eng.begin() as c:
        again = _run(c, hooked, "u2", [{"id": "h", "kind": "hook", "caller": "hmac",
                                        "token": token, "next": []}], entry="h")
    error = _steps_now(eng, again)["h"]["last_error"]
    assert "in this project" in error and (other or "x") not in error
    if theirs:
        with eng.begin() as c:
            c.execute(text("DELETE FROM run_hooks WHERE id = :h"), {"h": theirs["id"]})


def test_a_body_nested_past_the_parser_is_invalid_not_an_error(eng, hooked, monkeypatch):  # noqa: F811
    run_id, _tool = _waiting_hook_run(eng, hooked, monkeypatch)
    token, secret = _sender(eng, _open_hook(eng, run_id))
    deep = b"[" * 100_000 + b"]" * 100_000
    answer = _post(eng, token, deep, _signed(token, secret, deep))
    assert answer["status"] == "invalid", answer


def test_a_url_hook_token_with_a_slash_is_refused_at_publish():
    step = {"id": "h", "kind": "hook", "caller": "hmac", "token": "order/{input.id}"}
    assert any(f == "token" and "'/'" in d for f, d in run_hooks.step_spec_problems(step))
    assert run_hooks.github_key("github:check:O/App:ABC:Build / Test") == \
        "github:check:o/app:abc:build-/-test"


def test_a_miss_takes_as_long_as_a_forged_signature_for_a_real_hook(
        eng, hooked, monkeypatch):  # noqa: F811
    """No timing oracle: an unknown token and a real token with a forged signature do the same
    work (a secret read or its dummy derivation, one HMAC) and write nothing on the request
    path. Medians of interleaved samples, each in its own transaction as the route has it."""
    import statistics

    run_id, _tool = _waiting_hook_run(eng, hooked, monkeypatch)
    token, _secret = _sender(eng, _open_hook(eng, run_id))
    body = b'{"x": 1}'
    times: dict[str, list[float]] = {"unknown": [], "forged": []}
    for i in range(60):
        for name, target in (("unknown", run_hooks.new_token()), ("forged", token)):
            headers = _signed(target, "rhsec_forged", body)
            noted: list = []
            started = time.perf_counter()
            with eng.begin() as c:
                answer = run_hooks.receive_signed(c, target, body, headers, refusals=noted)
            if i >= 10:                          # warm-up samples dropped
                times[name].append((time.perf_counter() - started) * 1000)
            assert answer == run_hooks.REFUSED
    medians = {k: statistics.median(v) for k, v in times.items()}
    print(f"\nrun hook refusal timing (ms, median of 50): {medians}")
    assert abs(medians["unknown"] - medians["forged"]) < 1.5, medians
