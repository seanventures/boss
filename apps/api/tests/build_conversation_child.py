"""A second API instance for the build-conversation test: a fresh, spawned interpreter (its own
memory) on the test's own database (it inherits DATABASE_URL, confined to the run's schema by
conftest). It reads one build's conversation through BOSS's API app and hands back what it saw."""
from __future__ import annotations

from typing import Any


def read(run_id: str, out: Any) -> None:
    try:
        from fastapi.testclient import TestClient

        from apps.api.app import main

        said = TestClient(main.app).get(f"/v1/code-tasks/{run_id}/conversation")
        out.put(("ok", (said.status_code, said.json())))
    except BaseException as error:  # noqa: BLE001 — the parent reports it
        out.put(("error", f"{type(error).__name__}: {error}"))
