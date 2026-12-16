"""v1.5.3 (merge of #565 into the no-setup access change): the person's standing delegation is
set up by the task's Edit (PUT /v1/vigil/tasks/{id} with expected_version), as by create — and
never by Archive or Restore, which change no authority."""
from __future__ import annotations

from apps.api.tests.test_vigil_edit_archive_discovery import _task
from apps.api.tests.test_vigil_tasks_api import _no_model, _setup, org, store  # noqa: F401


def test_edit_sets_up_the_delegation_and_archive_does_not(client, org, store, monkeypatch):
    from boss_engine.vigil import access

    calls = []
    real = access.ensure

    def spy(connection, project_id, **kw):
        calls.append(project_id)
        return real(connection, project_id, **kw)

    monkeypatch.setattr(access, "ensure", spy)
    ops, src, sset = _setup(client)
    task = _task(client, src, sset)
    assert calls, "create did not set up the delegation"

    calls.clear()
    t = client.get(f"/v1/vigil/tasks/{task['id']}").json()["task"]
    edited = client.put(f"/v1/vigil/tasks/{task['id']}", json={
        "definition": {**t["definition"], "name": "Weekly health (edited)"},
        "expected_version": t["version"]})
    assert edited.status_code == 200, edited.text
    assert calls, "Edit did not set up the delegation"

    calls.clear()
    assert client.post(f"/v1/vigil/tasks/{task['id']}/archive").status_code == 200
    assert client.post(f"/v1/vigil/tasks/{task['id']}/restore").status_code == 200
    assert calls == [], "archive or restore set up a delegation"
