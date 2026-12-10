"""Re-walk 6, R6-3: a crashed preview's log read "No log yet", so nobody could see why it crashed.

`preview_log_snapshot` now looks everywhere the log can be (the row's path, the archive a
reclaimed workdir's log is kept in, the default path, the container) and, with nothing left,
says why in `log_missing`, with the exit code the recorded error names. Read-only.
"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services import preview_service as ps

ERROR = "the app exited (code 1) before serving HTTP: Error: Cannot find module 'next'"


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr(ps, "PREVIEW_ROOT", tmp_path)
    eng = create_engine("sqlite://")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE app_previews (id TEXT PRIMARY KEY, status TEXT, mode TEXT, log_path TEXT,"
                       " container_id TEXT, failure_kind TEXT, error TEXT)"))
    return eng


def _row(eng, **kw):
    row = {"id": "prev_1", "status": "failed", "mode": "process", "log_path": None, "container_id": None,
           "failure_kind": "crashed_on_boot", "error": ERROR, **kw}
    with eng.begin() as c:
        c.execute(text("INSERT INTO app_previews VALUES (:id,:status,:mode,:log_path,:container_id,:failure_kind,:error)"), row)


def test_a_gone_log_file_says_why_with_the_exit_code(engine, tmp_path):
    _row(engine, log_path=str(tmp_path / "workdir" / "_preview.log"))
    snap = ps.preview_log_snapshot(engine, "prev_1")
    assert snap["log"] == ""
    assert "no longer on this host" in snap["log_missing"]
    assert snap["log_missing"].endswith("exit code 1.")
    assert snap["error"] == ERROR


def test_a_reclaimed_workdirs_archived_log_is_read(engine, tmp_path):
    _row(engine, log_path=str(tmp_path / "workdir" / "_preview.log"))
    archive = ps._preview_log_archive("prev_1")
    archive.parent.mkdir(parents=True, exist_ok=True)
    archive.write_text("npm start\nError: Cannot find module 'next'\n")
    snap = ps.preview_log_snapshot(engine, "prev_1")
    assert "Cannot find module 'next'" in snap["log"]
    assert snap["log_missing"] is None


def test_a_preview_that_never_wrote_a_log_says_so(engine):
    _row(engine)
    snap = ps.preview_log_snapshot(engine, "prev_1")
    assert snap["log_missing"] == "The preview exited before writing a log; exit code 1."
