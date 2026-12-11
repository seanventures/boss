"""POST /v1/code-tasks never carries a caller's engine pin into the run (Vigil S5 review)."""
import json

from sqlalchemy import text

from apps.api.app.config import get_settings


def test_a_caller_cannot_pin_an_engine_through_finalize_ctx(client, engine):
    pid = get_settings().default_project_id
    r = client.post("/v1/code-tasks", json={
        "project_id": pid, "title": "pin probe", "instructions": "noop",
        "owner": "_fixture", "repo": "_fixture", "model_config": {"engine": "scripted"},
        "open_pr": False, "actor": "ceo",
        "finalize_ctx": {"agent_step": {"engine_pin": {"engine": "codex", "model": "o3"},
                                        "role_key": "x"},
                         "engine_pin": {"engine": "codex"}, "probe_marker": "kept"}})
    assert r.status_code == 200, r.text
    with engine.begin() as c:
        fctx = c.execute(text("SELECT finalize_ctx FROM code_task_runs WHERE id = :r"),
                         {"r": r.json()["run_id"]}).scalar()
    blob = json.dumps(fctx or {})
    assert "probe_marker" in blob, blob
    assert "engine_pin" not in blob and "agent_step" not in blob, blob
