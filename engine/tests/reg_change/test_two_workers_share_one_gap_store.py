"""Two API workers share one gap store: the gap list lives in Postgres, never in process memory.

Worker A (its own engine and connection pool) computes and stores the gap list and starts nothing;
worker B (a second engine, as a second process would have) reads the same analysis, the same gap
and the chain. A per-process store answered 404 on the second worker (review of #689)."""
from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services.reg_change import assessor as assessor_mod
from boss_engine.services.reg_change import evidence, gaps, synthetic

from .test_a_rule_change_yields_a_deterministic_gap_list import _Agent, _Governor

pytestmark = pytest.mark.skipif(not os.environ.get("BOSS_TEST_DATABASE_URL"),
                                reason="needs the bench database (BOSS_TEST_DATABASE_URL)")


def _engine():
    url = os.environ["BOSS_TEST_DATABASE_URL"]
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    return create_engine(url, future=True)


@pytest.fixture
def two_workers(monkeypatch):
    monkeypatch.setattr(assessor_mod, "_role_agent", lambda *_a, **_k: (_Agent(), "stand-in"))
    monkeypatch.setattr(assessor_mod, "_governor", lambda *_a, **_k: _Governor())
    a, b = _engine(), _engine()
    tag = uuid.uuid4().hex[:10]
    project = f"p_regw{tag}"
    with a.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, :o)"), {"o": f"org_{project}"})
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES (:w, :o, :w)"),
                  {"w": f"ws_{project}", "o": f"org_{project}"})
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES "
                       "(:p, :w, :p, :p)"), {"p": project, "w": f"ws_{project}"})
    try:
        yield a, b, project
    finally:
        with a.begin() as c:
            c.execute(text("DELETE FROM events WHERE project_id = :p"), {"p": project})
            c.execute(text("DELETE FROM reg_change_analyses WHERE project_id = :p"),
                      {"p": project})
            c.execute(text("DELETE FROM projects WHERE id = :p"), {"p": project})
            c.execute(text("DELETE FROM workspaces WHERE id = :w"), {"w": f"ws_{project}"})
            c.execute(text("DELETE FROM orgs WHERE id = :o"), {"o": f"org_{project}"})
        a.dispose()
        b.dispose()


def test_a_gap_one_worker_stores_is_read_by_another(two_workers):
    a, b, project = two_workers
    with a.begin() as c:
        made = gaps.run_analysis(c, None, project, synthetic.register(),
                                 from_version="2026.1", to_version="2026.2", actor="worker-a")
    gap = next(g for g in made["gaps"] if g["obligation_id"] == "SPR-2.3")
    assert a.pool is not b.pool
    with b.begin() as c:
        assert gaps.stored(c, project, made["id"])["gap_list_digest"] == made["gap_list_digest"]
        assert gaps.get_result(c, project, gap["id"])["outcome"] == "impacted"
        [link] = evidence.chain(c, project, gap_id=gap["id"])["links"]
        again = gaps.run_analysis(c, None, project, synthetic.register(),
                                  from_version="2026.1", to_version="2026.2", actor="worker-b")
    assert link["gap"]["id"] == gap["id"]
    assert again["reused"] is True and again["id"] == made["id"]
