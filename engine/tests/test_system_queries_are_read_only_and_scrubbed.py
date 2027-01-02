"""STATEMENT STATISTICS ARE ON EVERYWHERE, AND WHAT THEY SHOW CARRIES NO SECRET (perf-budget-tier).

A console page took 60 s and every gate passed; finding the query meant guessing. So the db
service preloads pg_stat_statements on every deployment shape (compose, the db image's own
postgresql.conf for a fresh data directory, the Helm chart), db/schema.sql creates the extension,
and GET /v1/system/queries (services/query_stats.py) lists the top statements read-only.

What is listed must be safe to show: normalised text only, every literal replaced, role DDL never
listed, and the shared redaction over the rest.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


# ---- on in every deployment shape --------------------------------------------------------------

def _flags(command: list[str]) -> list[str]:
    return [command[i + 1] for i, part in enumerate(command) if part == "-c"]


def test_the_compose_database_preloads_statement_statistics_without_utility_text():
    compose = yaml.safe_load((ROOT / "scripts/install/community-compose.yml").read_text())
    flags = _flags(compose["services"]["db"]["command"])
    preload = next(f for f in flags if f.startswith("shared_preload_libraries="))
    assert set(preload.split("=", 1)[1].split(",")) == {"age", "pg_stat_statements"}
    # Utility statements keep their literal text: an ALTER ROLE … PASSWORD would be counted verbatim.
    assert "pg_stat_statements.track_utility=off" in flags


def test_a_fresh_data_directory_and_the_helm_chart_preload_it_too():
    dockerfile = (ROOT / "scripts/install/db-image/Dockerfile").read_text()
    assert "shared_preload_libraries = 'age,pg_stat_statements'" in dockerfile
    assert "pg_stat_statements.track_utility = off" in dockerfile
    chart = (ROOT / "deploy/helm/boss/charts/postgres/templates/statefulset.yaml").read_text()
    assert "- shared_preload_libraries=age,pg_stat_statements" in chart
    assert "- pg_stat_statements.track_utility=off" in chart


def test_the_schema_step_creates_the_extension_and_never_fails_without_it():
    schema = (ROOT / "db/schema.sql").read_text()
    block = re.search(r"DO \$pgss_ext\$(.*?)\$pgss_ext\$;", schema, re.S)
    assert block, "db/schema.sql has no pg_stat_statements block"
    body = block.group(1)
    assert "CREATE EXTENSION IF NOT EXISTS pg_stat_statements" in body
    assert "pg_available_extensions" in body                  # a server without contrib skips it
    assert "EXCEPTION WHEN insufficient_privilege" in body    # a role that may not: said, not failed


# ---- what is shown ------------------------------------------------------------------------------

def test_literals_are_replaced_and_role_ddl_is_never_listed():
    from boss_engine.services.query_stats import scrub

    shown = scrub("SELECT * FROM users WHERE email = 'someone@example.test' AND id = $1")
    assert "someone@example.test" not in shown and "'?'" in shown and "$1" in shown
    assert scrub("ALTER ROLE boss_app PASSWORD 'SCRAM-SHA-256$4096:abc$def:ghi'") is None
    assert scrub("  create user x with password 'p'") is None
    dollar = scrub("DO $x$ BEGIN PERFORM set_config('app.key', 'hunter2', false); END $x$")
    assert "hunter2" not in dollar
    assert len(scrub("SELECT " + "a, " * 1000 + "b")) <= 601


def test_a_server_without_the_library_answers_a_sentence_not_an_error():
    """On the test database (which may or may not preload it) the answer is well formed either
    way: available with statements, or not available with a reason and nothing listed."""
    url = os.environ.get("BOSS_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    if not url.startswith(("postgresql://", "postgresql+psycopg://")):
        pytest.skip("no test database")
    from sqlalchemy import create_engine

    from boss_engine.services import query_stats

    engine = create_engine(url, future=True)
    try:
        with engine.begin() as c:
            got = query_stats.top_queries(c, limit=3, order="mean")
        assert set(got) >= {"available", "reason", "order", "queries"}
        if got["available"]:
            assert len(got["queries"]) <= 3
            for q in got["queries"]:
                assert {"query", "calls", "total_ms", "mean_ms", "max_ms"} <= set(q)
        else:
            assert got["queries"] == [] and "pg_stat_statements" in got["reason"]
        with pytest.raises(ValueError):
            with engine.begin() as c:
                query_stats.top_queries(c, order="random")
    finally:
        engine.dispose()
