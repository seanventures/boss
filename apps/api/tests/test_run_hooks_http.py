"""Run hooks over HTTP (BOSSAPP-1516): the public signed door and the authenticated resume.

The public door takes a signed POST with no session and resumes the run; every refusal a sender
can cause is the same 404 with the same body; a retried delivery is 200 duplicate; a body past
the cap is 413 and a flood is 429 before any lookup. The authenticated door resumes a person's
hook for a member and refuses — identically — another run's, another project's, a closed hook
and a caller the policy does not name. Both commit the step's release before answering, so the
run's next step is ready by the time the 202 arrives.
"""
import json
import time
from uuid import uuid4

import pytest
from sqlalchemy import text

from apps.api.app import main as api_main
from boss_engine.services import run_hooks
from boss_engine.services import workflows

PROJECT = "boss-dogfood"


def _start(engine, steps, entry="h", project=PROJECT):
    key = f"hooked_{uuid4().hex[:10]}"
    with engine.begin() as connection:
        definition = workflows.create_definition(
            connection, project_id=project, workflow_key=key, name="Hooked", description=None,
            actor="ceo", namespace=workflows.PRODUCT_NAMESPACE)
        version = workflows.publish_version(
            connection, project_id=project, definition_id=definition["id"], actor="ceo",
            spec={"entry_step": entry, "steps": steps})
        return workflows.start_run(connection, project_id=project, actor="ceo", input_data={},
                                   dedupe_key=f"dk_{uuid4().hex[:10]}",
                                   workflow_version_id=version["id"])["id"]


def _hold(step_id="after"):
    return {"id": step_id, "kind": "timer", "wait_seconds": 3600, "binding": {}, "next": []}


def _hook(engine, run_id):
    with engine.connect() as connection:
        return connection.execute(text(
            "SELECT h.*, s.output->'hook'->>'path' AS path FROM run_hooks h "
            "JOIN workflow_step_runs s ON s.id = h.step_run_id WHERE h.run_id = :r"),
            {"r": run_id}).mappings().first()


def _step(engine, run_id, step_id):
    with engine.connect() as connection:
        return connection.execute(text(
            "SELECT status, output, updated_at FROM workflow_step_runs "
            "WHERE workflow_run_id = :r AND step_id = :s"),
            {"r": run_id, "s": step_id}).mappings().first()


@pytest.fixture
def signed_run(engine):
    run_id = _start(engine, [{"id": "h", "kind": "hook", "caller": {"policy": "hmac"},
                              "payload_schema": {"type": "object", "required": ["ok"]},
                              "next": ["after"]}, _hold()])
    hook = _hook(engine, run_id)
    with engine.connect() as connection:
        secret = run_hooks._read_secret(connection, hook["project_id"],  # noqa: SLF001
                                        hook["secret_ref_id"])
    return run_id, hook["path"], secret


def _send(client, path, body: bytes, secret: str, *, ts=None, delivery=None, sig=None):
    ts = int(time.time()) if ts is None else ts
    headers = {"Content-Type": "application/json", "X-BOSS-Timestamp": str(ts),
               "X-BOSS-Signature": sig if sig is not None else run_hooks.sign(
                   secret, ts, path.rsplit("/", 1)[-1], body)}
    if delivery:
        headers["X-BOSS-Delivery"] = delivery
    return client.post(path, content=body, headers=headers)


def test_a_signed_post_with_no_session_resumes_the_run(client, engine, signed_run, monkeypatch):
    run_id, path, secret = signed_run
    # The door is exempt from transport auth; the hook's own signature is what authenticates.
    monkeypatch.setattr(api_main.settings, "require_api_auth", True)
    body = json.dumps({"ok": True}).encode()
    posted_at = time.monotonic()
    answered = _send(client, path, body, secret, delivery="evt-1")
    took = time.monotonic() - posted_at
    assert answered.status_code == 202, answered.text
    assert answered.json()["status"] == "received" and answered.json()["run_id"] == run_id
    # Committed before the answer: the step is done and the next one already waiting.
    assert _step(engine, run_id, "h")["status"] == "succeeded"
    assert _step(engine, run_id, "after")["status"] == "waiting"
    assert took < 0.5, took
    again = _send(client, path, body, secret, delivery="evt-1")
    assert again.status_code == 200 and again.json()["status"] == "duplicate"


def test_every_refusal_is_the_same_404(client, engine, signed_run):
    run_id, path, secret = signed_run
    body = b'{"ok": true}'
    responses = [
        _send(client, run_hooks.public_path(run_hooks.new_token()), body, secret),   # unknown
        _send(client, path, body, "rhsec_forged"),                                  # forged
        client.post(path, content=body, headers={"Content-Type": "application/json"}),  # unsigned
        _send(client, path, body, secret, ts=int(time.time()) - 900),               # stale
        _send(client, path, body, secret, sig="v1=" + "0" * 64),                    # garbage
    ]
    assert {(r.status_code, r.text) for r in responses} == {(404, '{"detail":"Not Found"}')}, \
        [(r.status_code, r.text) for r in responses]
    assert _step(engine, run_id, "h")["status"] == "waiting"
    # Expired reads exactly the same, correctly signed.
    with engine.begin() as connection:
        connection.execute(text("UPDATE run_hooks SET status = 'expired' WHERE run_id = :r"),
                           {"r": run_id})
    expired = _send(client, path, body, secret)
    assert (expired.status_code, expired.text) == (404, '{"detail":"Not Found"}')


def test_a_body_the_schema_refuses_is_422_and_changes_nothing(client, engine, signed_run):
    run_id, path, secret = signed_run
    refused = _send(client, path, b'{"other": 1}', secret)
    assert refused.status_code == 422 and refused.json()["problems"] == ["payload.ok is required."]
    assert _step(engine, run_id, "h")["status"] == "waiting"


def test_an_oversized_body_is_413_before_any_lookup(client, signed_run):
    _run_id, path, secret = signed_run
    big = b'{"ok": "' + b"x" * (run_hooks.MAX_BODY_BYTES + 10) + b'"}'
    assert _send(client, path, big, secret).status_code == 413


def test_only_a_proven_sender_spends_the_tokens_allowance(client, engine, signed_run,
                                                          monkeypatch):
    """Knowing a hook's URL is not enough to block its real sender: forged requests are the
    one 404 however many arrive, and the per-token limit counts only signature-valid ones."""
    run_id, path, secret = signed_run
    monkeypatch.setattr(run_hooks, "TOKEN_LIMIT_PER_MINUTE", 2)
    forged = [_send(client, path, b'{"ok": 1}', "rhsec_forged").status_code for _ in range(6)]
    assert forged == [404] * 6, forged
    real = [_send(client, path, json.dumps({"ok": i}).encode(), secret,
                  delivery=f"d{i}").status_code for i in range(3)]
    assert real == [202, 404, 429], real   # received; then answered (closed); then limited
    assert _step(engine, run_id, "h")["status"] == "succeeded"


def test_a_resume_body_nested_past_the_parser_is_422(client, engine):
    run_id = _start(engine, [{"id": "h", "kind": "hook", "caller": {"policy": "person"},
                              "next": []}])
    hook = _hook(engine, run_id)
    deep = b'{"payload": ' + b"[" * 100_000 + b"]" * 100_000 + b"}"
    answered = client.post(f"/v1/runs/{run_id}/hooks/{hook['id']}/resume", content=deep,
                           headers={"Content-Type": "application/json"})
    assert answered.status_code == 422, answered.text


def test_a_person_hook_is_resumed_by_a_member_and_refused_alike_for_everyone_else(
        client, engine):
    run_id = _start(engine, [{"id": "h", "kind": "hook", "caller": {"policy": "person"},
                              "next": ["after"]}, _hold()])
    hook = _hook(engine, run_id)
    url = f"/v1/runs/{run_id}/hooks/{hook['id']}/resume"
    not_found = (404, '{"detail":"Not Found"}')

    stranger = client.post(url, json={"payload": {}, "actor": f"nobody_{uuid4().hex[:6]}"})
    other_run = _start(engine, [{"id": "h", "kind": "hook", "caller": {"policy": "person"},
                                 "next": []}])
    wrong_run = client.post(f"/v1/runs/{other_run}/hooks/{hook['id']}/resume",
                            json={"payload": {}, "actor": "ceo"})
    no_run = client.post(f"/v1/runs/wfr_{uuid4().hex[:12]}/hooks/{hook['id']}/resume",
                         json={"payload": {}, "actor": "ceo"})
    assert {(r.status_code, r.text) for r in (stranger, wrong_run, no_run)} == {not_found}, \
        [(r.status_code, r.text) for r in (stranger, wrong_run, no_run)]
    assert _step(engine, run_id, "h")["status"] == "waiting"

    resumed = client.post(url, json={"payload": {"approved": True}, "actor": "ceo",
                                     "delivery_id": "p-1"})
    assert resumed.status_code == 202, resumed.text
    step = _step(engine, run_id, "h")
    assert step["status"] == "succeeded" and step["output"]["payload"] == {"approved": True}
    assert step["output"]["received_by"] == "ceo"
    duplicate = client.post(url, json={"payload": {"approved": True}, "actor": "ceo",
                                       "delivery_id": "p-1"})
    assert duplicate.status_code == 200 and duplicate.json()["status"] == "duplicate"
    answered = client.post(url, json={"payload": {}, "actor": "ceo", "delivery_id": "p-2"})
    assert (answered.status_code, answered.text) == not_found


def test_a_signed_hook_is_never_resumed_through_the_authenticated_door(client, engine,
                                                                        signed_run):
    run_id, _path, _secret = signed_run
    hook = _hook(engine, run_id)
    refused = client.post(f"/v1/runs/{run_id}/hooks/{hook['id']}/resume",
                          json={"payload": {"ok": True}, "actor": "ceo"})
    assert (refused.status_code, refused.text) == (404, '{"detail":"Not Found"}')


def test_the_hook_list_never_shows_a_secret_and_rotation_shows_one_once(
        client, engine, signed_run):
    run_id, path, secret = signed_run
    listed = client.get(f"/v1/runs/{run_id}/hooks")
    assert listed.status_code == 200, listed.text
    [row] = listed.json()["hooks"]
    assert row["has_secret"] and secret not in listed.text and path.rsplit("/", 1)[-1] \
        not in listed.text
    rotated = client.post(f"/v1/runs/{run_id}/hooks/{row['id']}/rotate-secret",
                          json={"actor": "ceo"})
    assert rotated.status_code == 200, rotated.text
    new = rotated.json()["secret"]
    assert new != secret
    assert _send(client, path, b'{"ok": 1}', secret).status_code == 404
    assert _send(client, path, b'{"ok": 1}', new).status_code == 202


def test_a_miss_answers_as_late_as_a_forged_signature_for_a_real_hook(
        client, signed_run, monkeypatch):
    """No timing oracle at the door: an unknown token and a real token with a forged signature
    answer after the same floor, waited out after the transaction ended. (Refusal counting is
    a background task that runs after a real server has answered; the test client would wait
    for it, so it is left out of the measurement.)"""
    import statistics

    _run_id, path, _secret = signed_run
    monkeypatch.setattr(run_hooks, "IP_LIMIT_PER_MINUTE", 100_000)
    monkeypatch.setattr(run_hooks, "note_refusals", lambda *_a, **_k: None)
    times: dict[str, list[float]] = {"unknown": [], "forged": []}
    for i in range(45):
        for name, target in (("unknown", run_hooks.public_path(run_hooks.new_token())),
                             ("forged", path)):
            started = time.perf_counter()
            answered = _send(client, target, b'{"ok": 1}', "rhsec_forged")
            if i >= 5:
                times[name].append((time.perf_counter() - started) * 1000)
            assert answered.status_code == 404
    medians = {k: statistics.median(v) for k, v in times.items()}
    print(f"\nrun hook door refusal timing (ms, median of 40): {medians}")
    assert min(medians.values()) >= run_hooks.REFUSAL_FLOOR_SECONDS * 1000
    assert abs(medians["unknown"] - medians["forged"]) < 3.0, medians


def test_a_github_actions_run_resumes_a_ci_hook_through_the_real_webhook_door(
        client, engine, monkeypatch):
    """END TO END: GitHub's signed `workflow_run` delivery, through /v1/webhooks/github and the
    inbound ingest (where it used to be stored `unrouted`), resumes the hook waiting on that
    one workflow; another workflow finishing first does not."""
    import hashlib
    import hmac

    from apps.api.tests.test_github_branch_topology import _setup_repository

    _setup_repository(client, monkeypatch)
    settings = api_main.inbound_webhooks.settings
    monkeypatch.setattr(settings, "github_webhook_secret", "run-hook-gh-secret")
    monkeypatch.setattr(settings, "webhook_inbound_secret", "")
    monkeypatch.setattr(settings, "webhook_inbound_secrets_json", "")
    monkeypatch.setattr(settings, "webhook_project_map_json", "")
    sha = uuid4().hex + "abcdefgh"
    key = f"ci_{uuid4().hex[:10]}"
    with engine.begin() as connection:
        definition = workflows.create_definition(
            connection, project_id=PROJECT, workflow_key=key, name="CI", description=None,
            actor="ceo", namespace=workflows.PRODUCT_NAMESPACE)
        version = workflows.publish_version(
            connection, project_id=PROJECT, definition_id=definition["id"], actor="ceo",
            spec={"entry_step": "ci", "steps": [
                {"id": "ci", "kind": "hook", "caller": {"policy": "github"},
                 "token": "github:ci:{input.repository}:{input.sha}:Build",
                 "next": ["after"]}, _hold()]})
        run_id = workflows.start_run(
            connection, project_id=PROJECT, actor="ceo",
            input_data={"repository": "example-org/boss", "sha": sha},
            dedupe_key=f"dk_{uuid4().hex[:10]}", workflow_version_id=version["id"])["id"]
    assert _step(engine, run_id, "ci")["status"] == "waiting"

    def deliver(name: str, conclusion: str):
        raw = json.dumps({"action": "completed", "repository": {"full_name": "example-org/boss"},
                          "sender": {"login": "github-actions[bot]"},
                          "workflow_run": {"name": name, "head_sha": sha, "status": "completed",
                                           "conclusion": conclusion,
                                           "html_url": "https://github.com/x/y/actions/runs/1"}},
                         separators=(",", ":")).encode()
        digest = hmac.new(b"run-hook-gh-secret", raw, hashlib.sha256).hexdigest()
        return client.post("/v1/webhooks/github", content=raw, headers={
            "X-Hub-Signature-256": f"sha256={digest}", "X-GitHub-Event": "workflow_run",
            "X-GitHub-Delivery": f"gh-{uuid4().hex}", "Content-Type": "application/json"})

    lint = deliver("Lint", "success")
    assert lint.status_code == 202, lint.text
    assert _step(engine, run_id, "ci")["status"] == "waiting"   # not the workflow it waits on
    build = deliver("Build", "success")
    assert build.status_code == 202, build.text
    step = _step(engine, run_id, "ci")
    assert step["status"] == "succeeded", step
    assert step["output"]["payload"]["conclusion"] == "success"
    assert step["output"]["received_via"] == "github"
