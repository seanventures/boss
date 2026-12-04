"""THE SCHEDULED BACKUP DUMPS EVERY TABLE, WHOLE (2026-12-01..03: 58 hourly dumps failed in a row).

The API connects as boss_app, which is NOBYPASSRLS on purpose (BOSSAPP-1535). The hourly dump ran
`pg_dump` with that same URL, and pg_dump (row security off, its default) refused the first table
with row-level security: "query would be affected by row-level security policy for table
org_isolation_policies". The operator's laptop went two days without a scheduled backup.

Proven here with the REAL pg_dump and pg_restore against a scratch database of
BOSS_TEST_DATABASE_URL's server, migrated by the test's superuser and provisioned with an app role
and a backup role of this test's own names:

* as the backup role (db_roles.BACKUP_ROLE: BYPASSRLS, read-only) the dump is verified and holds
  the rows of every RLS table;
* as the app role it is refused BEFORE pg_dump runs, naming the role and the tables, no file is
  left, and the failure is a person's action item at once (failure_owner: backup_role);
* pg_dump itself never writes part of an RLS table it cannot read (the default we rely on);
* the backup role reads and never writes;
* a listing without an RLS table's data is a failed (partial) dump.
"""
from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from boss_engine import db_roles
from boss_engine.services import backup_scheduler as bs
from boss_engine.services import failure_owner as fo

PG_DUMP = os.environ.get("BOSS_BACKUP_PG_DUMP") or shutil.which("pg_dump") or ""
PG_RESTORE = os.environ.get("BOSS_BACKUP_PG_RESTORE") or shutil.which("pg_restore") or ""


@pytest.fixture(scope="module")
def world():
    from boss_engine.db import ensure_schema
    from boss_engine.dev.test_databases import scratch_database

    if not (PG_DUMP and PG_RESTORE and os.access(PG_DUMP, os.X_OK)):
        pytest.skip("needs pg_dump and pg_restore (PATH, or BOSS_BACKUP_PG_DUMP/_RESTORE)")
    url = os.environ.get("BOSS_TEST_DATABASE_URL", "")
    if not url or "test" not in url.rsplit("/", 1)[-1]:
        pytest.skip("BOSS_TEST_DATABASE_URL must name a disposable boss_test* database")
    scratch = scratch_database(url, "bkrls")
    try:
        scratch_url = scratch.__enter__()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"cannot create the scratch database: {type(exc).__name__}")
    owner = create_engine(scratch_url, future=True)
    suffix = uuid.uuid4().hex[:10]
    app_role, backup_role = f"boss_app_t{suffix}", f"boss_bk_t{suffix}"
    app_pw, backup_pw = secrets.token_hex(24), secrets.token_hex(24)
    app = backup = None
    try:
        ensure_schema(owner)
        org = f"org_rls_{suffix}"
        with owner.begin() as c:
            c.execute(text("INSERT INTO orgs (id, name) VALUES (:o, 'rls') ON CONFLICT DO NOTHING"),
                      {"o": org})
            c.execute(text("INSERT INTO org_isolation_policies (org_id, cmk_key_ref) "
                           "VALUES (:o, 'kms://only-in-the-dump')"), {"o": org})
            c.execute(text("INSERT INTO org_super_admin_audit (id, actor, actor_org_id, "
                           "target_org_id, reason) VALUES (:i, 'a', :o, :o, 'dump me')"),
                      {"i": f"sa_{suffix}", "o": org})
        report = db_roles.provision(owner, app_password=app_pw, app_role=app_role,
                                    backup_password=backup_pw, backup_role=backup_role)
        base = make_url(scratch_url)
        app_url = base.set(username=app_role, password=app_pw)
        backup_url = base.set(username=backup_role, password=backup_pw)
        app = create_engine(app_url, future=True, pool_pre_ping=True)
        backup = create_engine(backup_url, future=True)
        yield {"owner": owner, "app": app, "backup": backup, "org": org, "report": report,
               "app_url": app_url.render_as_string(hide_password=False),
               "backup_url": backup_url.render_as_string(hide_password=False),
               "app_role": app_role, "backup_role": backup_role}
    finally:
        for engine in (app, backup):
            if engine is not None:
                engine.dispose()
        owner.dispose()
        scratch.__exit__(None, None, None)
        admin = create_engine(make_url(scratch_url).set(database="postgres"), future=True,
                              isolation_level="AUTOCOMMIT")
        with admin.connect() as c:
            for name in (app_role, backup_role):
                if c.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": name}).first():
                    c.execute(text(f'DROP ROLE "{name}"'))
        admin.dispose()


def _settings(tmp_path: Path, world, *, backup_url):
    return SimpleNamespace(
        backup_schedule_enabled=True, backup_interval_minutes=60,
        backup_dir=str(tmp_path / "backups"), backup_keep_hourly=3, backup_keep_daily=2,
        backup_keep_weekly=1, backup_keep_monthly=1, backup_s3_upload=False,
        backup_s3_prefix="boss-backups", s3_bucket=None, backup_pg_dump=PG_DUMP,
        backup_pg_restore=PG_RESTORE, database_url=world["app_url"],
        backup_database_url=backup_url)


def test_the_backup_role_reads_every_row_and_writes_none(world):
    assert world["report"]["backup"] is True
    with world["owner"].connect() as c:
        row = c.execute(text("SELECT rolsuper, rolbypassrls, rolcreatedb, rolcreaterole, "
                             "rolreplication FROM pg_roles WHERE rolname = :r"),
                        {"r": world["backup_role"]}).one()
    assert tuple(row) == (False, True, False, False, False)
    with world["backup"].connect() as c:
        got = c.execute(text("SELECT cmk_key_ref FROM org_isolation_policies WHERE org_id = :o"),
                        {"o": world["org"]}).scalar()
        assert got == "kms://only-in-the-dump"
    with world["backup"].connect() as c, pytest.raises(DBAPIError):
        c.execute(text("INSERT INTO orgs (id, name) VALUES ('org_nope', 'nope')"))


def test_pg_dump_refuses_an_rls_table_rather_than_dump_part_of_it(world, tmp_path):
    """The default we rely on: as a role RLS filters, pg_dump fails; it never writes a partial."""
    env = bs._pg_env(world["app_url"])
    done = subprocess.run([PG_DUMP, "-Fc", "--no-password", "-f", str(tmp_path / "x.dump")],
                          env=env, capture_output=True, text=True, timeout=600)
    assert done.returncode != 0
    assert "row-level security" in done.stderr


def test_a_scheduled_dump_as_the_backup_role_holds_every_rls_tables_rows(world, tmp_path):
    settings = _settings(tmp_path, world, backup_url=world["backup_url"])
    row = bs.run_backup(world["app"], settings, runner=subprocess.run)
    assert row["status"] == "verified", row["error"]
    dump = Path(row["path"])
    assert dump.exists() and oct(dump.stat().st_mode & 0o777) == "0o600"
    for table, needle in (("org_isolation_policies", "kms://only-in-the-dump"),
                          ("org_super_admin_audit", "dump me")):
        data = subprocess.run([PG_RESTORE, "--data-only", "-t", table, "-f", "-", str(dump)],
                              capture_output=True, text=True, timeout=600)
        assert data.returncode == 0, data.stderr
        assert needle in data.stdout, table
    with world["app"].connect() as c:
        status = c.execute(text("SELECT status FROM backups WHERE id = :i"), {"i": row["id"]}).scalar()
    assert status == "verified"


def test_as_the_app_role_the_dump_is_refused_by_name_and_owned_by_a_person(world, tmp_path):
    settings = _settings(tmp_path, world, backup_url=None)
    calls: list[list[str]] = []

    def runner(argv, **kw):
        calls.append(list(argv))
        return subprocess.run(argv, **kw)

    row = bs.run_backup(world["app"], settings, runner=runner)
    assert row["status"] == "failed"
    assert world["app_role"] in row["error"] and "row-level security" in row["error"]
    assert "org_isolation_policies" in row["error"] and "BOSS_BACKUP_DATABASE_URL" in row["error"]
    assert not calls, "refused before pg_dump ran"
    assert not list((tmp_path / "backups").glob("*")), "no file, partial or whole, is left"
    # Not a log line only: the failure owner raises a person's action item at once (no blind
    # retries of a dump that fails the same way every hour) …
    cls, code, action = fo.classify(row["error"])
    assert (cls, code) == ("person", "backup_role") and "boss update" in action
    # … and the system doctor's card says the backup failed.
    with world["app"].connect() as c:
        health = bs.health(c, settings)
    assert health["state"] == "failed" and "row-level security" in health["error"]


def test_the_live_pg_dump_error_is_a_persons_item_too():
    live = ('pg_dump failed (1): pg_dump: error: query failed: ERROR: query would be affected by '
            'row-level security policy for table "org_isolation_policies"')
    assert fo.classify(live)[:2] == ("person", "backup_role")


def test_a_listing_without_an_rls_tables_data_is_a_partial_dump():
    tables = [("public", "org_isolation_policies"), ("public", "org_super_admin_audit")]
    whole = ("1; 0 1 TABLE DATA public org_isolation_policies boss\n"
             "2; 0 2 TABLE DATA public org_super_admin_audit boss\n")
    assert bs.missing_from_toc(whole, tables) == []
    assert bs.missing_from_toc(whole.splitlines()[0], tables) == ["public.org_super_admin_audit"]


def test_the_dump_never_turns_row_security_on():
    src = (Path(bs.__file__)).read_text()
    code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
    assert '"--enable-row-security"' not in code


def test_the_install_gives_the_api_the_backup_role():
    root = Path(__file__).resolve().parents[2]
    compose = (root / "scripts/install/community-compose.yml").read_text()
    assert ("BOSS_BACKUP_DATABASE_URL: postgresql+psycopg://boss_backup:${BOSS_BACKUP_DB_PASSWORD:?"
            in compose)
    entry = (root / "scripts/sandbox/entrypoint.sh").read_text()
    assert "BOSS_BACKUP_DB_PASSWORD" in entry.split("OWNER_ENV=", 1)[1].split("\n", 1)[0]
    assert "BOSS_BACKUP_DB_PASSWORD" in (root / "scripts/install/reconcile_api_credentials.py").read_text()
    assert "BOSS_BACKUP_DB_PASSWORD" in (root / "scripts/install/restore_preserved_env.sh").read_text()


def _secdef(engine) -> list[str]:
    with engine.connect() as c:
        return [r[0] for r in c.execute(text(
            "SELECT p.oid::regprocedure::text FROM pg_proc p "
            "WHERE p.prosecdef AND p.pronamespace = to_regnamespace(current_schema())")).all()]


def _can_execute(engine, role: str) -> list[str]:
    with engine.connect() as c:
        return [r[0] for r in c.execute(text(
            "SELECT p.oid::regprocedure::text FROM pg_proc p WHERE p.prosecdef "
            "AND p.pronamespace = to_regnamespace(current_schema()) "
            "AND has_function_privilege(:r, p.oid, 'EXECUTE')"), {"r": role}).all()]


def test_the_backup_role_can_execute_no_security_definer_function(world):
    """One runs as its owner: EXECUTE on it would be a way to write as the owner."""
    assert len(_secdef(world["owner"])) >= 15
    assert _can_execute(world["owner"], world["backup_role"]) == []
    # The app role keeps exactly its own doors.
    assert set(_can_execute(world["owner"], world["app_role"])) >= {"boss_analyze(text)",
                                                                     "boss_month_partition(text,date)"}
    for call in ("SELECT boss_analyze('orgs')", "SELECT boss_purge_project_ledger('p_none')",
                 "SELECT boss_default_partition('run_events')"):
        with world["backup"].connect() as c, pytest.raises(DBAPIError, match="permission denied"):
            c.execute(text(call))


def test_a_security_definer_function_added_later_is_not_the_backup_roles_either(world):
    from boss_engine.db import ensure_schema

    with world["owner"].begin() as c:
        c.execute(text("CREATE OR REPLACE FUNCTION boss_t_later_door() RETURNS int LANGUAGE sql "
                       "SECURITY DEFINER SET search_path = pg_catalog AS 'SELECT 1'"))
    try:
        # The next migration (schema.sql's last block, then the roles) closes it.
        ensure_schema(world["owner"])
        db_roles.provision(world["owner"], app_password=secrets.token_hex(8), app_role=world["app_role"],
                           backup_password=secrets.token_hex(8), backup_role=world["backup_role"])
        assert "boss_t_later_door()" not in _can_execute(world["owner"], world["backup_role"])
    finally:
        with world["owner"].begin() as c:
            c.execute(text("DROP FUNCTION IF EXISTS boss_t_later_door()"))


@pytest.mark.parametrize("statement", [
    "INSERT INTO orgs (id, name) VALUES ('org_nope2', 'nope')",
    "UPDATE org_isolation_policies SET cmk_key_ref = 'x'",
    "DELETE FROM backups",
    "CREATE TABLE boss_t_nope (id int)",
    "CREATE TEMP TABLE boss_t_nope (id int)",
])
def test_the_backup_role_cannot_write(world, statement):
    with world["backup"].connect() as c, pytest.raises(DBAPIError):
        c.execute(text(statement))


def test_the_app_role_holds_an_explicit_grant_on_every_function_it_calls(world):
    """PUBLIC executes no SECURITY DEFINER function, so every role that calls one needs its own
    grant. Every service on BOSS's database (api, worker, kg-mcp, egress, model-gateway) logs in
    as the app role (test_the_install_connects_as_the_app_role); the migration runs as the owner.
    The app role's doors are db_roles.APP_FUNCTIONS and the security log's three functions."""
    calls = set(db_roles.APP_FUNCTIONS) | {"identity_audit_checkpoint(jsonb,bytea,bytea)",
                                          "identity_audit_prune(text,bigint,text[])",
                                          "identity_audit_rekey(text,bigint[],bytea[],bytea[])"}
    with world["owner"].connect() as c:
        rows = c.execute(text(
            "SELECT p.oid::regprocedure::text, "
            "  EXISTS (SELECT 1 FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a "
            "          WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE') AS public_exec, "
            "  EXISTS (SELECT 1 FROM aclexplode(p.proacl) a JOIN pg_roles r ON r.oid = a.grantee "
            "          WHERE r.rolname = :r AND a.privilege_type = 'EXECUTE') AS app_grant "
            "FROM pg_proc p WHERE p.prosecdef AND p.pronamespace = to_regnamespace(current_schema())"),
            {"r": world["app_role"]}).all()
    have = {name: (public, granted) for name, public, granted in rows}
    assert set(have) == {f.replace("timestamp with time zone", "timestamp with time zone") for f in calls}, \
        "a SECURITY DEFINER function nobody is granted, or a door the app role lost"
    for name, (public, granted) in have.items():
        assert not public, f"PUBLIC may execute {name}"
        assert granted, f"the app role has no explicit EXECUTE on {name}"
    with world["app"].connect() as c:
        for name in have:
            assert c.execute(text("SELECT has_function_privilege(CAST(:f AS regprocedure), 'EXECUTE')"),
                             {"f": name}).scalar(), name
        # and it really runs one (a bounded, harmless door)
        c.execute(text("SELECT boss_analyze('orgs')"))
