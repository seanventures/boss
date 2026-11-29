"""Tests for step-bound output write authorization and provenance (BOSSAPP-1541).

Proves:
1. A caller holding ``workflow_run:control`` WITHOUT the step's own ``X-Step-Run-Token``
   is refused with HTTP 403.
2. Tokens minted for step A, run B, stale attempt #1, wrong secret, tampered payload,
   or expired timestamp are all refused (HTTP 403).
3. Writes to finished/terminal steps (succeeded, completed, failed, cancelled,
   skipped, deadlettered) are refused (HTTP 409) even with a valid token.
4. Valid step run tokens and matching ``in_process_step_writer`` contexts succeed and
   persist canonical ``writer_provenance = f"{principal}:step:{step_id}#{attempt}"``
   and ``writer_principal`` on every chunk.
5. GET /v1/workflow-runs/{run_id}/steps/{step_id}/output returns chunks with writer
   provenance and enforces project scoping and ``@permit(P.WORKFLOW_READ, ...)``.
"""
from __future__ import annotations

from contextlib import contextmanager

from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from apps.api.app.routers import step_output as step_output_router_mod
from boss_engine.identity import P, access_of
from boss_engine.services import step_output_auth


TEST_SECRET = b"test-step-output-secret-32-bytes-minimum-key!"


def _make_sqlite_engine():
    engine = create_engine(
        "sqlite:///:memory:",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE workflow_step_runs ("
                "  id TEXT PRIMARY KEY,"
                "  project_id TEXT NOT NULL,"
                "  workflow_run_id TEXT NOT NULL,"
                "  step_id TEXT NOT NULL,"
                "  iteration INTEGER NOT NULL DEFAULT 0,"
                "  status TEXT NOT NULL DEFAULT 'running',"
                "  attempt INTEGER NOT NULL DEFAULT 1,"
                "  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
                ")"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE workflow_step_output_chunks ("
                "  id TEXT PRIMARY KEY,"
                "  project_id TEXT NOT NULL,"
                "  workflow_run_id TEXT NOT NULL,"
                "  step_id TEXT NOT NULL,"
                "  attempt INTEGER NOT NULL,"
                "  seq INTEGER NOT NULL,"
                "  stream TEXT NOT NULL DEFAULT 'stdout',"
                "  content TEXT NOT NULL,"
                "  writer_provenance TEXT NOT NULL,"
                "  writer_principal TEXT NOT NULL,"
                "  created_at TIMESTAMP,"
                "  UNIQUE (workflow_run_id, step_id, attempt, seq)"
                ")"
            )
        )
    return engine


def _seed_step(
    engine,
    *,
    id: str = "wsr_1",
    project_id: str = "proj_1",
    run_id: str = "wfr_1",
    step_id: str = "build",
    status: str = "running",
    attempt: int = 1,
) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO workflow_step_runs "
                "(id, project_id, workflow_run_id, step_id, iteration, status, attempt) "
                "VALUES (:id, :project_id, :run_id, :step_id, 0, :status, :attempt)"
            ),
            {
                "id": id,
                "project_id": project_id,
                "run_id": run_id,
                "step_id": step_id,
                "status": status,
                "attempt": attempt,
            },
        )


def _client_for(engine, monkeypatch) -> TestClient:
    @contextmanager
    def _begin(_eng=None):
        with engine.begin() as conn:
            yield conn

    monkeypatch.setattr(step_output_router_mod, "get_engine", lambda: engine)
    monkeypatch.setattr(step_output_router_mod, "begin", _begin)
    monkeypatch.setattr(step_output_auth, "default_step_output_secret", lambda: TEST_SECRET)

    app = FastAPI()
    app.include_router(step_output_router_mod.router)
    return TestClient(app)


def test_token_mint_and_verify_enforces_binding_signature_and_expiry():
    token = step_output_auth.mint_step_output_token(
        TEST_SECRET,
        run_id="wfr_1",
        step_id="step_a",
        attempt=2,
        principal="agent:coder",
        ttl_seconds=120,
        now=1000,
    )
    claims = step_output_auth.verify_step_output_token(
        TEST_SECRET,
        token,
        expected_run_id="wfr_1",
        expected_step_id="step_a",
        expected_attempt=2,
        now=1050,
    )
    assert claims.principal == "agent:coder"
    assert claims.attempt == 2

    # Tampered signature is refused.
    tampered = token[:-2] + ("AA" if not token.endswith("AA") else "BB")
    with pytest.raises(step_output_auth.StepOutputAuthError):
        step_output_auth.verify_step_output_token(
            TEST_SECRET,
            tampered,
            expected_run_id="wfr_1",
            expected_step_id="step_a",
            expected_attempt=2,
            now=1050,
        )

    # Wrong secret is refused.
    with pytest.raises(step_output_auth.StepOutputAuthError):
        step_output_auth.verify_step_output_token(
            b"some-other-secret-key-not-the-right-one!!",
            token,
            expected_run_id="wfr_1",
            expected_step_id="step_a",
            expected_attempt=2,
            now=1050,
        )

    # Expired token is refused.
    with pytest.raises(step_output_auth.StepOutputAuthError, match="expired"):
        step_output_auth.verify_step_output_token(
            TEST_SECRET,
            token,
            expected_run_id="wfr_1",
            expected_step_id="step_a",
            expected_attempt=2,
            now=1120,
        )

    # Wrong run / step / attempt are each refused.
    for kw in (
        {"expected_run_id": "wfr_other", "expected_step_id": "step_a", "expected_attempt": 2},
        {"expected_run_id": "wfr_1", "expected_step_id": "step_b", "expected_attempt": 2},
        {"expected_run_id": "wfr_1", "expected_step_id": "step_a", "expected_attempt": 3},
    ):
        with pytest.raises(step_output_auth.StepOutputAuthError):
            step_output_auth.verify_step_output_token(TEST_SECRET, token, now=1050, **kw)


def test_workflow_run_control_caller_without_step_run_token_is_refused_403(monkeypatch):
    """Even a caller authorized with workflow_run:control cannot write without X-Step-Run-Token."""
    engine = _make_sqlite_engine()
    _seed_step(engine, run_id="wfr_1", step_id="write", status="running", attempt=1)
    client = _client_for(engine, monkeypatch)

    resp = client.post(
        "/v1/workflow-runs/wfr_1/steps/write/output",
        json={"project_id": "proj_1", "content": "spoofed chunk", "attempt": 1},
    )
    assert resp.status_code == 403

    with engine.connect() as conn:
        chunks = step_output_auth.list_step_output_chunks(
            conn, project_id="proj_1", run_id="wfr_1", step_id="write"
        )
        assert chunks == []


def test_token_for_wrong_step_wrong_run_or_stale_attempt_is_refused(monkeypatch):
    engine = _make_sqlite_engine()
    _seed_step(engine, id="wsr_a", run_id="wfr_1", step_id="step_a", status="running", attempt=1)
    _seed_step(engine, id="wsr_b", run_id="wfr_1", step_id="step_b", status="running", attempt=2)
    _seed_step(engine, id="wsr_other", run_id="wfr_2", step_id="step_b", status="running", attempt=2)
    client = _client_for(engine, monkeypatch)

    # 1) Token minted for step A is refused on step B.
    tok_step_a = step_output_auth.mint_step_output_token(
        TEST_SECRET, run_id="wfr_1", step_id="step_a", attempt=1, principal="agent:a"
    )
    resp_wrong_step = client.post(
        "/v1/workflow-runs/wfr_1/steps/step_b/output",
        headers={step_output_auth.STEP_RUN_TOKEN_HEADER: tok_step_a},
        json={"project_id": "proj_1", "content": "wrong step"},
    )
    assert resp_wrong_step.status_code == 403

    # 2) Token minted for run B (wfr_2) is refused on run A (wfr_1).
    tok_run_2 = step_output_auth.mint_step_output_token(
        TEST_SECRET, run_id="wfr_2", step_id="step_b", attempt=2, principal="agent:b"
    )
    resp_wrong_run = client.post(
        "/v1/workflow-runs/wfr_1/steps/step_b/output",
        headers={step_output_auth.STEP_RUN_TOKEN_HEADER: tok_run_2},
        json={"project_id": "proj_1", "content": "wrong run"},
    )
    assert resp_wrong_run.status_code == 403

    # 3) Token minted for stale attempt #1 is refused when step_b is on attempt #2.
    tok_stale_attempt = step_output_auth.mint_step_output_token(
        TEST_SECRET, run_id="wfr_1", step_id="step_b", attempt=1, principal="agent:b"
    )
    resp_stale_tok = client.post(
        "/v1/workflow-runs/wfr_1/steps/step_b/output",
        headers={step_output_auth.STEP_RUN_TOKEN_HEADER: tok_stale_attempt},
        json={"project_id": "proj_1", "content": "stale attempt"},
    )
    assert resp_stale_tok.status_code == 403

    # 4) Valid attempt #2 token with stale explicit body attempt=1 is refused (409).
    tok_valid_attempt_2 = step_output_auth.mint_step_output_token(
        TEST_SECRET, run_id="wfr_1", step_id="step_b", attempt=2, principal="agent:b"
    )
    resp_stale_body = client.post(
        "/v1/workflow-runs/wfr_1/steps/step_b/output",
        headers={step_output_auth.STEP_RUN_TOKEN_HEADER: tok_valid_attempt_2},
        json={"project_id": "proj_1", "content": "stale body", "attempt": 1},
    )
    assert resp_stale_body.status_code == 409


@pytest.mark.parametrize(
    "terminal_status",
    ["succeeded", "completed", "failed", "cancelled", "skipped", "deadlettered"],
)
def test_writes_to_finished_steps_are_refused_even_with_valid_token(monkeypatch, terminal_status):
    engine = _make_sqlite_engine()
    _seed_step(
        engine,
        id=f"wsr_{terminal_status}",
        run_id="wfr_done",
        step_id="build",
        status=terminal_status,
        attempt=1,
    )
    client = _client_for(engine, monkeypatch)

    tok = step_output_auth.mint_step_output_token(
        TEST_SECRET, run_id="wfr_done", step_id="build", attempt=1, principal="agent:coder"
    )
    resp = client.post(
        "/v1/workflow-runs/wfr_done/steps/build/output",
        headers={step_output_auth.STEP_RUN_TOKEN_HEADER: tok},
        json={"project_id": "proj_1", "content": "late write"},
    )
    assert resp.status_code == 409


def test_valid_step_run_token_persists_chunks_with_canonical_provenance(monkeypatch):
    engine = _make_sqlite_engine()
    _seed_step(engine, run_id="wfr_live", step_id="test", status="running", attempt=2)
    client = _client_for(engine, monkeypatch)

    tok = step_output_auth.mint_step_output_token(
        TEST_SECRET, run_id="wfr_live", step_id="test", attempt=2, principal="agent:qa"
    )

    r1 = client.post(
        "/v1/workflow-runs/wfr_live/steps/test/output",
        headers={step_output_auth.STEP_RUN_TOKEN_HEADER: tok},
        json={"project_id": "proj_1", "content": "collecting tests...\n", "stream": "stdout"},
    )
    assert r1.status_code == 201
    c1 = r1.json()
    assert c1["seq"] == 1
    assert c1["attempt"] == 2
    assert c1["writer_principal"] == "agent:qa"
    assert c1["writer_provenance"] == "agent:qa:step:test#2"

    r2 = client.post(
        "/v1/workflow-runs/wfr_live/steps/test/output",
        headers={step_output_auth.STEP_RUN_TOKEN_HEADER: tok},
        json={"project_id": "proj_1", "content": "12 passed", "stream": "event", "attempt": 2},
    )
    assert r2.status_code == 201
    c2 = r2.json()
    assert c2["seq"] == 2
    assert c2["writer_provenance"] == "agent:qa:step:test#2"

    # Read back via GET endpoint.
    get_resp = client.get(
        "/v1/workflow-runs/wfr_live/steps/test/output",
        params={"project_id": "proj_1"},
    )
    assert get_resp.status_code == 200
    payload = get_resp.json()
    assert len(payload["chunks"]) == 2
    assert [c["seq"] for c in payload["chunks"]] == [1, 2]
    assert all(c["writer_provenance"] == "agent:qa:step:test#2" for c in payload["chunks"])
    assert all(c["writer_principal"] == "agent:qa" for c in payload["chunks"])

    # Tenant isolation: another project cannot read or write chunks.
    other_get = client.get(
        "/v1/workflow-runs/wfr_live/steps/test/output",
        params={"project_id": "proj_other"},
    )
    assert other_get.status_code == 200
    assert other_get.json()["chunks"] == []

    other_post = client.post(
        "/v1/workflow-runs/wfr_live/steps/test/output",
        headers={step_output_auth.STEP_RUN_TOKEN_HEADER: tok},
        json={"project_id": "proj_other", "content": "cross tenant"},
    )
    assert other_post.status_code == 404


def test_in_process_step_writer_authorizes_matching_step_and_refuses_others():
    engine = _make_sqlite_engine()
    _seed_step(engine, id="wsr_1", run_id="wfr_ip", step_id="plan", status="running", attempt=3)
    _seed_step(engine, id="wsr_2", run_id="wfr_ip", step_id="write", status="running", attempt=1)

    with engine.begin() as conn:
        # Outside context -> refused.
        with pytest.raises(step_output_auth.StepOutputAuthError):
            step_output_auth.append_step_output_chunk(
                conn,
                project_id="proj_1",
                run_id="wfr_ip",
                step_id="plan",
                content="no writer context",
            )

        with step_output_auth.in_process_step_writer(
            "wfr_ip", "plan", 3, "capability:planner"
        ):
            # Matching (run_id, step_id, attempt) succeeds and stamps provenance.
            chunk = step_output_auth.append_step_output_chunk(
                conn,
                project_id="proj_1",
                run_id="wfr_ip",
                step_id="plan",
                content="drafted plan",
                stream="stdout",
            )
            assert chunk["writer_principal"] == "capability:planner"
            assert chunk["writer_provenance"] == "capability:planner:step:plan#3"

            # Different step inside the same context is refused!
            with pytest.raises(step_output_auth.StepOutputAuthError):
                step_output_auth.append_step_output_chunk(
                    conn,
                    project_id="proj_1",
                    run_id="wfr_ip",
                    step_id="write",
                    content="wrong step from planner context",
                )

        # Context cleanly reset on exit.
        assert step_output_auth.current_in_process_step_writer() is None
        with pytest.raises(step_output_auth.StepOutputAuthError):
            step_output_auth.append_step_output_chunk(
                conn,
                project_id="proj_1",
                run_id="wfr_ip",
                step_id="plan",
                content="after exit",
            )


def test_step_output_route_permissions_and_main_app_mounting():
    routes = {
        (tuple(sorted(r.methods)), r.path): r
        for r in step_output_router_mod.router.routes
        if isinstance(r, APIRoute)
    }
    post_route = routes[(("POST",), "/v1/workflow-runs/{run_id}/steps/{step_id}/output")]
    get_route = routes[(("GET",), "/v1/workflow-runs/{run_id}/steps/{step_id}/output")]

    assert access_of(post_route.endpoint).permission == P.WORKFLOW_RUN_CONTROL
    assert access_of(get_route.endpoint).permission == P.WORKFLOW_READ

    # Confirm both BOSSAPP-1515 and BOSSAPP-1541 routes are mounted on the real API app.
    from apps.api.app.main import app as main_app

    mounted = {
        (method, r.path)
        for r in main_app.routes
        if isinstance(r, APIRoute)
        for method in r.methods
    }
    assert ("GET", "/v1/code-tasks/{run_id}/steps") in mounted
    assert ("POST", "/v1/workflow-runs/{run_id}/steps/{step_id}/output") in mounted
    assert ("GET", "/v1/workflow-runs/{run_id}/steps/{step_id}/output") in mounted
