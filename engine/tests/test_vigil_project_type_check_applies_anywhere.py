"""The Vigil block that widens projects.project_type to allow 'operations' applies cleanly on any
install (BOSSAPP-1675; #540 gate: "constraint projects_project_type_check of relation projects
does not exist").

pg_constraint names are not unique across schemas: a database that holds several schemas (the
gate's test schemas, a confined test run) had the old constraint in ANOTHER schema, so a lookup by
name alone said "exists" and the DROP failed here. The block is now scoped to this schema's
projects table. Each case runs the block, exactly as db/schema.sql has it, in a scratch schema:
fresh (the old check), missing, differently named, already widened, and a sibling schema holding
the old name. Real Postgres (BOSS_TEST_DATABASE_URL); skipped without one.
"""
from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

ROOT = Path(__file__).resolve().parents[2]
URL = os.environ.get("BOSS_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")


def _block() -> str:
    sql = (ROOT / "db" / "schema.sql").read_text()
    m = re.search(r"DO \$vigil_project_type\$.*?END \$vigil_project_type\$;", sql, re.S)
    assert m, "the Vigil project_type block is gone from db/schema.sql"
    return m.group(0)


@pytest.fixture()
def scratch():
    if not URL:
        pytest.skip("no test database")
    engine = create_engine(URL, future=True)
    names = [f"vigil_pt_{uuid.uuid4().hex[:8]}" for _ in range(2)]
    try:
        with engine.begin() as c:
            for n in names:
                c.execute(text(f'CREATE SCHEMA "{n}"'))
    except Exception as error:  # pragma: no cover
        pytest.skip(f"cannot create a scratch schema: {error}")
    yield engine, names
    with engine.begin() as c:
        for n in names:
            c.execute(text(f'DROP SCHEMA IF EXISTS "{n}" CASCADE'))


def _checks(c) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in c.execute(text(
        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = to_regclass('projects') AND contype = 'c'")).all()]


@pytest.mark.parametrize("setup", [
    "CHECK (project_type IN ('app', 'knowledge_graph'))",                       # fresh / old
    "",                                                                         # missing
    "CONSTRAINT projects_kind_ck CHECK (project_type IN ('app', 'knowledge_graph'))",  # renamed
    "CHECK (project_type IN ('app', 'knowledge_graph', 'operations'))",         # already widened
])
def test_the_block_applies_cleanly_and_leaves_one_widened_check(scratch, setup):
    engine, (here, sibling) = scratch
    with engine.begin() as c:
        # A sibling schema keeps the OLD constraint under the name the block looks for.
        c.execute(text(f'SET LOCAL search_path TO "{sibling}"'))
        c.execute(text("CREATE TABLE projects (id TEXT PRIMARY KEY, project_type TEXT NOT NULL "
                       "DEFAULT 'app', CONSTRAINT projects_project_type_check "
                       "CHECK (project_type IN ('app', 'knowledge_graph')))"))
    with engine.begin() as c:
        c.execute(text(f'SET LOCAL search_path TO "{here}"'))
        extra = f", {setup}" if setup else ""
        c.execute(text("CREATE TABLE projects (id TEXT PRIMARY KEY, project_type TEXT NOT NULL "
                       f"DEFAULT 'app'{extra})"))
        c.execute(text("INSERT INTO projects (id) VALUES ('p1')"))
        for _ in range(2):                                     # a boot re-applies it: idempotent
            c.execute(text(_block()))
        checks = _checks(c)
        assert len(checks) == 1 and "operations" in checks[0][1], checks
        c.execute(text("INSERT INTO projects (id, project_type) VALUES ('p2', 'operations')"))
        with pytest.raises(Exception):
            with c.begin_nested():
                c.execute(text("INSERT INTO projects (id, project_type) VALUES ('p3', 'other')"))
    with engine.begin() as c:                                  # the sibling is untouched
        c.execute(text(f'SET LOCAL search_path TO "{sibling}"'))
        assert [n for n, d in _checks(c)] == ["projects_project_type_check"]
        assert "operations" not in _checks(c)[0][1]
