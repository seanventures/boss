"""The shared customer portal's Postgres store, on a real Postgres (p4-portal, #672).

packs/shared/customer-portal/server/store.mjs holds the portal's production store: every
sign-in challenge, session, rate-limit counter, notification and audit row of a pack app. Its
SQL must run on Postgres as written, and the same contract the memory store passes under
vitest must hold here. This test applies the portal's schema.sql to a throwaway schema and
answers the node side's queries over stdio (tests/pg-bridge.mjs), so the real SQL runs without
the node `pg` package. Skips without node or a test Postgres; in CI, missing either fails.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import decimal
import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PORTAL = ROOT / "packs" / "shared" / "customer-portal"
TABLES = ("portal_rate_counters", "portal_sign_in_challenges", "portal_sessions",
          "portal_notifications", "portal_email_log", "portal_audit_events")


def _skip_or_fail(reason: str):
    if os.environ.get("CI"):
        pytest.fail(f"{reason}: CI must run the portal's Postgres store contract")
    pytest.skip(reason)


def _url() -> str:
    raw = (os.environ.get("BOSS_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or "").strip()
    return raw.replace("postgresql+psycopg://", "postgresql://", 1)


def _json(value):
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    raise TypeError(type(value).__name__)


def _named(sql: str) -> str:
    """$1..$n (node-postgres) to psycopg's %(pN)s; a parameter may appear more than once."""
    return re.sub(r"\$(\d+)", lambda m: f"%(p{m.group(1)})s", sql)


def test_the_postgres_store_passes_the_store_contract():
    psycopg = pytest.importorskip("psycopg")
    from psycopg.rows import dict_row

    node = shutil.which("node")
    if not node:
        _skip_or_fail("node is not installed")
    url = _url()
    if not url:
        _skip_or_fail("no test Postgres (BOSS_TEST_DATABASE_URL)")
    try:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=3, row_factory=dict_row)
    except psycopg.OperationalError:
        _skip_or_fail("the test Postgres is not reachable")

    schema = f"portal_contract_{uuid.uuid4().hex[:10]}"
    results: list[dict] = []
    with contextlib.closing(conn):
        conn.execute(f'CREATE SCHEMA "{schema}"')
        try:
            conn.execute(f'SET search_path TO "{schema}"')
            conn.execute("SET TIME ZONE 'UTC'")
            conn.execute((PORTAL / "schema.sql").read_text(encoding="utf-8"))
            proc = subprocess.Popen(
                [node, str(PORTAL / "tests" / "pg-bridge.mjs")], cwd=PORTAL,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                for line in proc.stdout:
                    msg = json.loads(line)
                    if msg.get("done"):
                        break
                    if "case" in msg:
                        results.append(msg)
                        continue
                    try:
                        if msg.get("reset"):
                            conn.execute("TRUNCATE " + ", ".join(TABLES) + " RESTART IDENTITY")
                            answer = {"rows": []}
                        else:
                            params = {f"p{i + 1}": v for i, v in enumerate(msg.get("params") or [])}
                            cur = conn.execute(_named(msg["sql"]), params)
                            answer = {"rows": cur.fetchall() if cur.description else []}
                    except psycopg.Error as exc:
                        answer = {"error": str(exc).splitlines()[0]}
                    proc.stdin.write(json.dumps(answer, default=_json) + "\n")
                    proc.stdin.flush()
                proc.stdin.close()
                proc.wait(timeout=30)
            finally:
                if proc.poll() is None:
                    proc.kill()
            stderr = proc.stderr.read()
        finally:
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')

    failed = [r for r in results if not r["ok"]]
    assert results, f"the bridge ran no case: {stderr[-2000:]}"
    assert not failed, "\n".join(f"{r['case']}: {r.get('error')}" for r in failed)
    assert len(results) >= 7
