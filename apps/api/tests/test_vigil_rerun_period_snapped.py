"""A rerun's period is moved onto the task's step grid OUT LOUD (egress scorecard): the answer
says what was asked and what runs, and a second ask for the same snapped period is the same run."""
from __future__ import annotations

from apps.api.tests.test_vigil_tasks_api import _no_model, _setup, org, store  # noqa: F401


def test_a_rerun_says_the_period_it_snapped_to(client, org, store):
    _ops, src, sset = _setup(client)
    tid = client.post("/v1/vigil/tasks", json={"definition": {
        "name": "Weekly", "signal_set_id": sset["id"], "source_id": src["id"],
        "region_selector": {"all": True}}}).json()["task"]["id"]
    asked = {"start": "2025-12-04T00:02:10Z", "end": "2025-12-11T00:03:00Z"}
    got = client.post(f"/v1/vigil/tasks/{tid}/rerun", json={"period": asked})
    assert got.status_code == 202, got.text
    period = got.json()["run"]["period"]
    assert period["snapped"] is True and period["step_s"] == 300
    assert period["end"] % 300 == 0 and period["start"] % 300 == 0
    assert "5-minute grid" in period["note"] and "2025-12-11 00:03:00 UTC" in period["note"]
    # The same snapped period asked a little differently is the same run.
    again = client.post(f"/v1/vigil/tasks/{tid}/rerun", json={"period": {
        "start": "2025-12-04T00:01:00Z", "end": "2025-12-11T00:04:59Z"}}).json()["run"]
    assert again["duplicate"] and again["workflow_run_id"] == got.json()["run"]["workflow_run_id"]
    aligned = client.post(f"/v1/vigil/tasks/{tid}/rerun", json={"period": {
        "start": "2025-11-27T00:00:00Z", "end": "2025-12-04T00:00:00Z"}}).json()["run"]
    assert aligned["period"]["snapped"] is False and "note" not in aligned["period"]


def test_a_failed_period_gets_one_new_attempt(client, org, store, engine):
    from sqlalchemy import text

    _ops, source, signals = _setup(client)
    created = client.post("/v1/vigil/tasks", json={"definition": {
        "name": "Recovery", "source_id": source["id"], "signal_set_id": signals["id"],
        "region_selector": {"all": True}}})
    tid = created.json()["task"]["id"]
    period = {"start": "2025-12-04T00:00:00Z", "end": "2025-12-11T00:00:00Z"}

    def rerun():
        answer = client.post(f"/v1/vigil/tasks/{tid}/rerun", json={"period": period})
        assert answer.status_code == 202, answer.text
        return answer.json()["run"]

    first = rerun()
    with engine.begin() as db:
        db.execute(text("UPDATE workflow_runs SET status='failed' WHERE id=:id"),
                   {"id": first["workflow_run_id"]})
    second = rerun()
    assert second["workflow_run_id"] != first["workflow_run_id"]
    again = rerun()
    assert again["duplicate"] and again["rerun_key"] == second["rerun_key"]
    assert again["workflow_run_id"] == second["workflow_run_id"]
