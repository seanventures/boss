"""An artifact whose content holds timestamps is written, not a TypeError (core smoke 2026-11-29).

Fast Fix's `report` step passes the run report — step start and end times as datetimes — to
create_artifact, whose json.dumps raised "Object of type datetime is not JSON serializable" and
dead-lettered the step on every run."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services.core import create_artifact

DATABASE_URL = os.environ.get("DATABASE_URL")


@pytest.mark.skipif(not DATABASE_URL, reason="no database configured")
def test_an_artifact_with_datetimes_in_its_content_is_written(tmp_path):
    at = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    settings = SimpleNamespace(artifact_root=tmp_path)
    engine = create_engine(DATABASE_URL)
    with engine.begin() as c:
        art = create_artifact(c, settings, "boss-dogfood", None, "workflow_report", "Run report",
                              {"steps": [{"id": "build", "started_at": at}]})
        row = c.execute(text("SELECT content FROM artifacts WHERE id = :i"), {"i": art}).scalar()
        content = row if isinstance(row, dict) else json.loads(row)
        assert content["steps"][0]["started_at"] == at.isoformat()
        on_disk = json.loads((tmp_path / "boss-dogfood" / f"{art}.json").read_text())
        assert on_disk["steps"][0]["started_at"] == at.isoformat()
        c.execute(text("DELETE FROM artifacts WHERE id = :i"), {"i": art})
