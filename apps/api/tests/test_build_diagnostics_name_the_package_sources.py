"""A build's Download diagnostics names where its packages came from (BUILD-03).

The recorded evidence (finalize_ctx.package_sources, enterprise_network.package_sources) is
printed in the bundle the person downloads, so a mirror and CA can be checked from BOSS.
"""
from __future__ import annotations

import json
import uuid

from sqlalchemy import text

from boss_engine.services import enterprise_network, improve_boss


def test_the_bundle_lists_each_package_managers_source(engine, tmp_path):
    rid = f"crun_ps_{uuid.uuid4().hex[:10]}"
    found = enterprise_network.package_sources(
        {"BOSS_PIP_INDEX_URL": "https://pypi.mirror.example/simple"},
        ca_path=str(tmp_path / "none.pem"), trust_env={})
    with engine.begin() as db:
        db.execute(text(
            "INSERT INTO code_task_runs (id, project_id, status, phase, title, spec, state, "
            "finalize_ctx) VALUES (:id, 'boss-dogfood', 'completed', 'done', 'Log Sift', "
            "'{}'::jsonb, '{}'::jsonb, CAST(:f AS jsonb))"),
            {"id": rid, "f": json.dumps({"package_sources": found})})
    with engine.connect() as db:
        bundle = improve_boss.share_bundle(db, "boss-dogfood", "build", rid)["bundle"]
    # The share scrub masks hosts in the bundle; which setting each manager used survives, and
    # the full origins stay on the run (finalize_ctx.package_sources).
    assert "package sources:" in bundle
    assert "pip: " in bundle and "(BOSS_PIP_INDEX_URL)" in bundle
    assert "npm, pnpm, yarn: " in bundle and "(public default)" in bundle
    assert "extra CA: none" in bundle
