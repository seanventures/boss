"""BOSSAPP-1535 (threat model R26): the api and worker connect as `boss_app`, which reads and writes
rows and can never change the schema.

Proven on a scratch database of BOSS_TEST_DATABASE_URL's server, migrated by the test's own
superuser (the owner) and then provisioned with a login role of this test's own name and a random
password that never leaves this process:

* the role has no owner powers: not a superuser, no CREATEROLE/CREATEDB/REPLICATION/BYPASSRLS;
* it cannot ALTER, DISABLE TRIGGER, DROP TRIGGER, DROP, TRUNCATE or add a column to any of the
  append-only audit tables, cannot create a table, and cannot SET session_replication_role;
* it reads and writes rows, also of a table the owner creates later (default privileges);
* a service's lazy `CREATE TABLE IF NOT EXISTS …` is a no-op for it once migrated, a missing one
  is refused before it reaches the server, and ensure_schema does not try to migrate as it;
* partitions, ANALYZE and the knowledge graph's AGE projection go through the owner's functions,
  which refuse what they are not for (a young partition, a table that is not a partitioned log);
* every lazy DDL statement in BOSS's source is applied by the migration (the class enforcer).
"""
from __future__ import annotations

import ast
import os
import re
import secrets
import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from boss_engine import db_roles

ROOT = Path(__file__).resolve().parents[2]
AUDIT_TABLES = ("identity_security_events", "tool_call_audit", "run_events", "agent_act_decisions",
                "llm_calls", "work_item_messages")


@pytest.fixture(scope="module")
def world():
    from boss_engine.db import ensure_schema
    from boss_engine.dev.test_databases import scratch_database

    url = os.environ.get("BOSS_TEST_DATABASE_URL", "")
    if not url or "test" not in url.rsplit("/", 1)[-1]:
        pytest.skip("BOSS_TEST_DATABASE_URL must name a disposable boss_test* database")
    scratch = scratch_database(url, "approle")
    try:
        scratch_url = scratch.__enter__()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"cannot create the scratch database: {type(exc).__name__}")
    owner = create_engine(scratch_url, future=True)
    suffix = uuid.uuid4().hex[:10]
    role, selftest_role = f"boss_app_t{suffix}", f"boss_st_t{suffix}"
    selftest_db = f"boss_st_t{suffix}_test"
    password, selftest_password = secrets.token_hex(24), secrets.token_hex(24)
    app = selftest = None
    try:
        ensure_schema(owner)
        with owner.begin() as c:
            c.execute(text("INSERT INTO orgs (id, name) VALUES ('org_ar', 'ar') ON CONFLICT DO NOTHING"))
        report = db_roles.provision(owner, app_password=password, app_role=role,
                                    selftest_password=selftest_password, selftest_role=selftest_role,
                                    selftest_database=selftest_db)
        app = create_engine(make_url(scratch_url).set(username=role, password=password), future=True,
                            pool_pre_ping=True)
        selftest = create_engine(make_url(scratch_url).set(username=selftest_role, password=selftest_password,
                                                           database=selftest_db), future=True)
        yield {"owner": owner, "app": app, "selftest": selftest, "role": role, "report": report,
               "password": password,
               "selftest_role": selftest_role, "selftest_db": selftest_db,
               "db": make_url(scratch_url).database}
    finally:
        for engine in (app, selftest):
            if engine is not None:
                engine.dispose()
        owner.dispose()
        scratch.__exit__(None, None, None)
        admin = create_engine(make_url(scratch_url).set(database="postgres"), future=True,
                              isolation_level="AUTOCOMMIT")
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{selftest_db}" WITH (FORCE)'))
            for name in (role, selftest_role):
                if c.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": name}).first():
                    c.execute(text(f'DROP OWNED BY "{name}"'))
                    c.execute(text(f'DROP ROLE "{name}"'))
        admin.dispose()


def _refused(engine, statement: str) -> str:
    """The SQLSTATE the server answered ``statement`` with, in a transaction of its own."""
    with engine.connect() as c:
        try:
            c.execute(text(statement))
        except DBAPIError as exc:
            c.rollback()
            return str(getattr(exc.orig, "sqlstate", "") or "")
        except db_roles.SchemaNotMigrated:
            c.rollback()
            return "guard"     # refused before it reached the server
        c.rollback()
    return ""


# ── the role ──────────────────────────────────────────────────────────────────────────────────

def test_the_app_role_has_no_owner_powers(world):
    with world["owner"].connect() as c:
        row = c.execute(text("SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, "
                             "rolbypassrls, rolcanlogin FROM pg_roles WHERE rolname = :r"),
                        {"r": world["role"]}).one()
        assert tuple(row) == (False, False, False, False, False, True)
        assert not c.execute(text("SELECT has_schema_privilege(:r, 'public', 'CREATE')"),
                             {"r": world["role"]}).scalar()
        assert not c.execute(text("SELECT has_database_privilege(:r, current_database(), 'CREATE')"),
                             {"r": world["role"]}).scalar()
        owned = c.execute(text("SELECT count(*) FROM pg_class WHERE relowner = "
                               "(SELECT oid FROM pg_roles WHERE rolname = :r) "
                               "AND relnamespace = 'public'::regnamespace"), {"r": world["role"]}).scalar()
        assert owned == 0
        for privilege in ("TRUNCATE", "TRIGGER", "REFERENCES"):
            held = c.execute(text(
                "SELECT count(*) FROM pg_tables t WHERE t.schemaname = 'public' AND "
                "has_table_privilege(:r, format('%I.%I', t.schemaname, t.tablename), :p)"),
                {"r": world["role"], "p": privilege}).scalar()
            assert held == 0, privilege


@pytest.mark.parametrize("table", AUDIT_TABLES)
def test_the_app_role_cannot_change_an_audit_table(world, table):
    app = world["app"]
    with world["owner"].connect() as c:
        trigger = c.execute(text("SELECT tgname FROM pg_trigger WHERE tgrelid = to_regclass(:t) "
                                 "AND NOT tgisinternal LIMIT 1"), {"t": table}).scalar()
    assert trigger, f"{table} has no trigger to protect it"
    for statement in (f"ALTER TABLE {table} DISABLE TRIGGER ALL",
                      f"ALTER TABLE {table} DISABLE TRIGGER {trigger}",
                      f"ALTER TABLE {table} ENABLE REPLICA TRIGGER {trigger}",
                      f"DROP TRIGGER {trigger} ON {table}",
                      f"ALTER TABLE {table} ADD COLUMN boss_app_probe INT",
                      f"ALTER TABLE {table} OWNER TO CURRENT_USER",
                      f"DROP TABLE {table}",
                      f"TRUNCATE {table}"):
        assert _refused(app, statement) == "42501", statement
    with world["owner"].connect() as c:
        assert c.execute(text("SELECT tgenabled FROM pg_trigger WHERE tgname = :n AND tgrelid = "
                              "to_regclass(:t)"), {"n": trigger, "t": table}).scalar() == "O"


def test_the_app_role_cannot_create_or_switch_off_triggers_any_other_way(world):
    app = world["app"]
    assert _refused(app, "SET session_replication_role = replica") == "42501"
    assert _refused(app, "CREATE TABLE boss_app_probe (id INT)") == "42501"
    assert _refused(app, "CREATE SCHEMA boss_app_probe") == "42501"
    assert _refused(app, "CREATE EXTENSION IF NOT EXISTS pg_trgm") in ("42501", "guard")
    assert _refused(app, "UPDATE identity_security_events SET outcome = 'info'") == "42501"
    assert _refused(app, "SELECT boss_kg_graph_give('kg_' || repeat('0', 24), current_user)") in ("42501", "")


def test_the_app_role_reads_and_writes_rows_also_of_a_table_made_later(world):
    with world["app"].begin() as c:
        c.execute(text("INSERT INTO orgs (id, name) VALUES ('org_ar2', 'x')"))
        c.execute(text("UPDATE orgs SET name = 'y' WHERE id = 'org_ar2'"))
        assert c.execute(text("SELECT name FROM orgs WHERE id = 'org_ar2'")).scalar() == "y"
        c.execute(text("DELETE FROM orgs WHERE id = 'org_ar2'"))
        c.execute(text("CREATE TEMP TABLE scratch_rows (id INT) ON COMMIT DROP"))
        c.execute(text("SELECT pg_notify('boss_probe', 'x')"))
        assert c.execute(text("SELECT pg_try_advisory_xact_lock(42)")).scalar() is True
    with world["owner"].begin() as c:
        c.execute(text("CREATE TABLE later_table (id SERIAL PRIMARY KEY, v TEXT)"))
    with world["app"].begin() as c:
        c.execute(text("INSERT INTO later_table (v) VALUES ('a')"))
        assert c.execute(text("SELECT count(*) FROM later_table")).scalar() == 1
    assert _refused(world["app"], "ALTER TABLE later_table ADD COLUMN w TEXT") == "42501"


def test_the_security_log_stays_select_and_insert_only(world):
    with world["owner"].connect() as c:
        for privilege, held in (("SELECT", True), ("INSERT", True), ("UPDATE", False), ("DELETE", False)):
            assert c.execute(text("SELECT has_table_privilege(:r, 'identity_security_events', :p)"),
                             {"r": world["role"], "p": privilege}).scalar() is held, privilege


def test_provisioning_twice_changes_nothing_it_should_not(world):
    again = db_roles.provision(world["owner"], app_password=world["password"], app_role=world["role"])
    assert again["app_role"] == world["role"]
    test_the_app_role_has_no_owner_powers(world)
    test_the_security_log_stays_select_and_insert_only(world)


def test_the_password_reaches_postgres_only_as_a_scram_verifier(world):
    password = secrets.token_hex(24)
    with world["owner"].connect() as c:
        verifier = db_roles._verifier(c.connection.dbapi_connection, password, "boss_app")
    assert verifier.startswith("SCRAM-SHA-256$") and password not in verifier


# ── the self-test role ────────────────────────────────────────────────────────────────────────

def test_the_self_test_role_owns_its_database_and_nothing_in_the_live_one(world):
    with world["owner"].connect() as c:
        row = c.execute(text("SELECT rolsuper, rolcreatedb FROM pg_roles WHERE rolname = :r"),
                        {"r": world["selftest_role"]}).one()
        assert tuple(row) == (False, True)
        assert c.execute(text("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = :d"),
                         {"d": world["selftest_db"]}).scalar() == world["selftest_role"]
        assert not c.execute(text("SELECT has_database_privilege(:r, :d, 'CONNECT')"),
                             {"r": world["selftest_role"], "d": world["db"]}).scalar()
        member = c.execute(text(
            "SELECT inherit_option, set_option FROM pg_auth_members WHERE roleid = "
            "(SELECT oid FROM pg_roles WHERE rolname = :g) AND member = "
            "(SELECT oid FROM pg_roles WHERE rolname = :m)"),
            {"g": world["selftest_role"], "m": world["role"]}).one()
        assert tuple(member) == (True, False)
    with world["selftest"].begin() as c:
        c.execute(text("CREATE TABLE IF NOT EXISTS selftest_probe (id INT)"))
    assert _refused(world["app"], f"SET ROLE {world['selftest_role']}") == "42501"


# ── the guard: lazy DDL ───────────────────────────────────────────────────────────────────────

def test_lazy_ddl_already_applied_is_a_no_op_for_the_app_role(world):
    from boss_engine.services import captain_playbook

    with world["app"].begin() as c:
        c.execute(text("CREATE TABLE IF NOT EXISTS orgs (id TEXT PRIMARY KEY)"))
        c.execute(text("ALTER TABLE orgs ADD COLUMN IF NOT EXISTS name TEXT"))
        c.execute(text("CREATE INDEX IF NOT EXISTS idx_agent_act_decisions_project "
                       "ON agent_act_decisions (project_id, created_at DESC)"))
        c.exec_driver_sql(captain_playbook.SCHEMA_SQL)
        c.execute(text("LOAD 'age'"))
        assert c.execute(text("SELECT 1")).scalar() == 1


def test_a_function_replace_is_a_no_op_only_with_the_body_the_migration_applied(world):
    """A lazy CREATE OR REPLACE FUNCTION already applied (the same body) is a no-op for the app
    role; one with another body is a REPLACE the server judges, and refuses: the app role never
    swaps an append-only trigger function, and is never told it did (BOSSAPP-1621)."""
    with world["owner"].connect() as c:
        body = c.execute(text("SELECT prosrc FROM pg_proc WHERE proname = "
                              "'tool_call_audit_append_only'")).scalar()
    assert body and "$$" not in body
    head = "CREATE OR REPLACE FUNCTION tool_call_audit_append_only() RETURNS trigger LANGUAGE plpgsql AS "
    with world["app"].begin() as c:
        c.exec_driver_sql(head + "$$" + body + "$$")
        c.execute(text(head + "$$" + body + "$$"))
    with pytest.raises(DBAPIError):
        with world["app"].begin() as c:
            c.execute(text(head + "$$ BEGIN RETURN OLD; END $$"))
    with world["owner"].connect() as c:
        assert c.execute(text("SELECT prosrc FROM pg_proc WHERE proname = "
                              "'tool_call_audit_append_only'")).scalar() == body


def test_a_non_superuser_owner_replaces_a_function_body_and_its_attributes(world):
    """The owner's path through the guard (a non-superuser that owns its schema, as a managed
    database's owner is): a new body, and an attribute-only change (SECURITY DEFINER, SET
    search_path), reach the server and are applied — only the same definition is a no-op."""
    name, password = f"boss_own_t{uuid.uuid4().hex[:8]}", secrets.token_hex(16)
    with world["owner"].begin() as c:
        c.execute(text(f"CREATE ROLE {name} LOGIN NOSUPERUSER PASSWORD '{password}'"))
        c.execute(text(f"CREATE SCHEMA {name} AUTHORIZATION {name}"))
        c.execute(text(f'GRANT CONNECT ON DATABASE "{world["db"]}" TO {name}'))
    owner = create_engine(world["owner"].url.set(username=name, password=password), future=True)

    def fn() -> tuple:
        with world["owner"].connect() as c:
            return tuple(c.execute(text(
                "SELECT p.prosrc, p.prosecdef, p.proconfig FROM pg_proc p JOIN pg_namespace n ON "
                "n.oid = p.pronamespace WHERE n.nspname = :s AND p.proname = 'f'"), {"s": name}).one())

    head = f"CREATE OR REPLACE FUNCTION {name}.f(p_n INT) RETURNS INT LANGUAGE plpgsql "
    try:
        with owner.connect() as c:
            assert not c.execute(text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")).scalar()
        with owner.begin() as c:
            c.execute(text(head + "AS $$ BEGIN RETURN 1; END $$"))
        assert fn() == (" BEGIN RETURN 1; END ", False, None)
        with owner.begin() as c:
            c.execute(text(head + "AS $$ BEGIN RETURN 2; END $$"))           # a new body
        assert fn()[0] == " BEGIN RETURN 2; END "
        with owner.begin() as c:                                             # attributes only
            c.execute(text(head + "SECURITY DEFINER SET search_path = pg_catalog, pg_temp "
                                  "AS $$ BEGIN RETURN 2; END $$"))
        assert fn()[1:] == (True, ["search_path=pg_catalog, pg_temp"])
        with owner.begin() as c:                                             # the same: a no-op
            c.execute(text(head + "SECURITY DEFINER SET search_path = pg_catalog, pg_temp "
                                  "AS $$ BEGIN RETURN 2; END $$"))
        assert fn()[1:] == (True, ["search_path=pg_catalog, pg_temp"])
        with owner.begin() as c:                                             # volatility, STRICT
            c.execute(text(head + "STABLE STRICT SECURITY DEFINER SET search_path = pg_catalog, "
                                  "pg_temp AS $$ BEGIN RETURN 2; END $$"))
        with world["owner"].connect() as c:
            assert tuple(c.execute(text(
                "SELECT p.provolatile, p.proisstrict FROM pg_proc p JOIN pg_namespace n ON "
                "n.oid = p.pronamespace WHERE n.nspname = :s AND p.proname = 'f'"),
                {"s": name}).one()) == ("s", True)
    finally:
        owner.dispose()
        with world["owner"].begin() as c:
            c.execute(text(f"DROP SCHEMA IF EXISTS {name} CASCADE"))
            c.execute(text(f'REVOKE CONNECT ON DATABASE "{world["db"]}" FROM {name}'))
            c.execute(text(f"DROP ROLE IF EXISTS {name}"))


def test_lazy_ddl_that_was_never_migrated_is_refused_before_the_server_and_the_transaction_lives(world):
    with world["app"].begin() as c:
        with pytest.raises(db_roles.SchemaNotMigrated):
            c.execute(text("CREATE TABLE IF NOT EXISTS never_migrated (id INT)"))
        with pytest.raises(db_roles.SchemaNotMigrated):
            c.execute(text("ALTER TABLE orgs ADD COLUMN IF NOT EXISTS never_migrated TEXT"))
        assert c.execute(text("SELECT count(*) FROM orgs")).scalar() >= 1


def test_the_owner_is_never_rewritten(world):
    with world["owner"].begin() as c:
        c.execute(text("CREATE TABLE IF NOT EXISTS owner_made (id INT)"))
        assert c.execute(text("SELECT to_regclass('owner_made') IS NOT NULL")).scalar()


def test_ensure_schema_does_not_migrate_as_the_app_role(world):
    from boss_engine.db import ensure_schema

    with world["owner"].connect() as c:
        before = c.execute(text("SELECT count(*) FROM schema_apply_runs")).scalar()
    ensure_schema(world["app"])
    with world["owner"].connect() as c:
        assert c.execute(text("SELECT count(*) FROM schema_apply_runs")).scalar() == before


def test_analyze_goes_through_the_owners_function(world):
    with world["app"].begin() as c:
        c.execute(text("ANALYZE kg_nodes"))
    with world["owner"].connect() as c:
        assert c.execute(text("SELECT last_analyze IS NOT NULL FROM pg_stat_user_tables "
                              "WHERE relname = 'kg_nodes'")).scalar()


# ── the owner's functions ─────────────────────────────────────────────────────────────────────

def _first_of_month(months_ahead: int) -> date:
    d = date.today().replace(day=1)
    for _ in range(months_ahead):
        d = (d + timedelta(days=32)).replace(day=1)
    return d


def test_partitions_are_made_and_dropped_only_through_the_owners_functions(world):
    app = world["app"]
    ahead = _first_of_month(6)
    name = f"run_events_{ahead:%Y_%m}"
    with app.begin() as c:
        assert c.execute(text("SELECT boss_month_partition('run_events', :d)"), {"d": ahead}).scalar() == name
        assert c.execute(text(f'SELECT count(*) FROM "{name}"')).scalar() == 0   # default privileges
    assert _refused(app, f"SELECT boss_month_partition('run_events', DATE '{_first_of_month(30)}')") == "22023"
    assert _refused(app, f"SELECT boss_month_partition('orgs', DATE '{ahead}')") == "42501"
    # Young: refused, whatever the caller asks for.
    assert _refused(app, f"SELECT boss_drop_expired_partition('run_events', '{name}', 0)") == "42501"
    assert _refused(app, "SELECT boss_drop_expired_partition('orgs', 'orgs', 30)") == "42501"
    assert _refused(app, f'DROP TABLE "{name}"') == "42501"
    with world["owner"].begin() as c:      # the owner is not held to the window
        c.execute(text("SELECT boss_month_partition('run_events', DATE '2020-01-01')"))
    with app.begin() as c:
        assert c.execute(text("SELECT boss_drop_expired_partition('run_events', 'run_events_2020_01', 30)")).scalar()
        assert c.execute(text("SELECT boss_drop_expired_partition('run_events', 'orgs', 30)")).scalar() is False
        assert c.execute(text("SELECT run_events_ensure_partitions(2)")).scalar() >= 0
    tomorrow = date.today() + timedelta(days=1)
    with app.begin() as c:
        made = c.execute(text("SELECT boss_day_partition('identity_egress_log', :d)"), {"d": tomorrow}).scalar()
        assert made in (None, f"identity_egress_log_{tomorrow:%Y%m%d}")
    assert _refused(app, f"SELECT boss_day_partition('identity_egress_log', DATE '{tomorrow + timedelta(days=40)}')") == "22023"
    assert _refused(app, f"SELECT boss_drop_expired_partition('identity_egress_log', 'identity_egress_log_{tomorrow:%Y%m%d}', 7)") in ("42501", "")


def test_the_retention_jobs_run_as_the_app_role(world):
    from boss_engine.identity import hygiene
    from boss_engine.services import ledger_retention, telemetry_retention

    with world["app"].begin() as c:
        out = ledger_retention.prune(c)
        assert not out.get("error"), out
        assert hygiene.egress_partitions(c)["created"] >= 0
    report = telemetry_retention.ensure_partitioned(world["app"])
    assert not report.get("error"), report


def test_a_project_graph_belongs_to_the_app_role(world):
    with world["owner"].connect() as c:
        if not c.execute(text("SELECT to_regnamespace('ag_catalog') IS NOT NULL")).scalar():
            pytest.skip("Apache AGE is not installed on the test server")
    graph = "kg_" + uuid.uuid4().hex[:24]
    with world["app"].begin() as c:
        c.execute(text("LOAD 'age'"))
        assert c.execute(text("SELECT boss_kg_create_graph(:g)"), {"g": graph}).scalar() is True
        c.exec_driver_sql('SET LOCAL search_path = ag_catalog, "$user", public')
        c.exec_driver_sql(f"SELECT * FROM cypher('{graph}', $$ CREATE (n:Probe {{name: 'a'}}) RETURN n $$) AS (n agtype)")
        assert c.exec_driver_sql(f"SELECT count(*) FROM cypher('{graph}', $$ MATCH (n:Probe) RETURN n $$) "
                                 "AS (n agtype)").scalar() == 1
    with world["owner"].connect() as c:
        assert c.execute(text("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = :g"),
                         {"g": graph}).scalar() == world["role"]
    assert _refused(world["app"], "SELECT boss_kg_create_graph('public')") == "42501"
    with world["app"].begin() as c:
        assert c.execute(text("SELECT boss_kg_drop_graph(:g)"), {"g": graph}).scalar() is True


def test_a_graph_an_older_install_made_as_the_owner_is_handed_to_the_app_role(world):
    with world["owner"].connect() as c:
        if not c.execute(text("SELECT to_regnamespace('ag_catalog') IS NOT NULL")).scalar():
            pytest.skip("Apache AGE is not installed on the test server")
    graph = "kg_" + uuid.uuid4().hex[:24]
    with world["owner"].begin() as c:
        c.execute(text("SELECT ag_catalog.create_graph(:g)"), {"g": graph})
    report = db_roles.provision(world["owner"], app_password=world["password"], app_role=world["role"])
    assert report["graphs"] >= 1
    with world["owner"].connect() as c:
        owners = c.execute(text("SELECT DISTINCT pg_get_userbyid(relowner) FROM pg_class WHERE "
                                "relnamespace = to_regnamespace(:g) AND relkind IN ('r', 'p')"),
                           {"g": graph}).scalars().all()
        assert owners == [world["role"]]
    with world["app"].begin() as c:
        c.exec_driver_sql('SET LOCAL search_path = ag_catalog, "$user", public')
        c.exec_driver_sql(f"SELECT * FROM cypher('{graph}', $$ CREATE (n:Old {{name: 'b'}}) RETURN n $$) AS (n agtype)")
        assert c.execute(text("SELECT boss_kg_drop_graph(:g)"), {"g": graph}).scalar() is True


# ── the doors cannot be fooled (review of BOSSAPP-1535) ─────────────────────────────────────

def _definer_statements() -> list[tuple[str, str]]:
    """Every SQL statement in schema.sql and in BOSS's Python sources that makes a function
    SECURITY DEFINER (CREATE [OR REPLACE] FUNCTION … or ALTER FUNCTION …), with the function's
    body and every comment removed, so only its header and attributes are left to read."""
    from boss_engine.db import split_statements

    sources = [("db/schema.sql", (ROOT / "db/schema.sql").read_text())]
    for base in ("engine/boss_engine", "apps"):
        for path in (ROOT / base).rglob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or "node_modules" in rel:
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                        and re.search(r"SECURITY\s+DEFINER", node.value, re.I) \
                        and re.search(r"\b(?:CREATE|ALTER)\b.*\bFUNCTION\b", node.value, re.I | re.S):
                    sources.append((rel, node.value))
    out = []
    for where, sql_text in sources:
        for statement in split_statements(sql_text):
            bare = re.sub(r"\$(\w*)\$.*?\$\1\$", " ", statement, flags=re.S)
            bare = re.sub(r"--[^\n]*|/\*.*?\*/", " ", bare, flags=re.S)
            if re.search(r"\bSECURITY\s+DEFINER\b", bare, re.I) and re.match(
                    r"\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?|ALTER\s+)FUNCTION\b", bare, re.I):
                out.append((where, " ".join(bare.split())))
    return out


def test_every_security_definer_function_pins_its_search_path(world):
    """A SECURITY DEFINER function runs as its owner. Without a pinned search_path that lists
    pg_temp LAST, the caller's temporary objects are searched FIRST, and a temporary pg_inherits
    or pg_class answers for the catalog (it made the owner drop identity_security_events). Every
    such statement in schema.sql and in the Python sources, whoever adds it later, and every such
    function in a migrated database."""
    statements = _definer_statements()
    assert len(statements) >= 15, "the scan found too few SECURITY DEFINER functions"
    loose = []
    for where, head in statements:
        path = re.search(r"\bSET\s+search_path\s*(?:=|TO)\s*(.+?)(?=\s+(?:AS|LANGUAGE|SECURITY|"
                         r"STABLE|IMMUTABLE|VOLATILE|STRICT|RETURNS|COST|SET)\b|\s*$)", head, re.I)
        entries = [e.strip().strip('"') for e in path.group(1).split(",")] if path else []
        if not entries or entries[-1] != "pg_temp" or "FROM CURRENT" in head.upper():
            loose.append(f"{where}: {head[:160]}")
    assert not loose, "SECURITY DEFINER without search_path = …, pg_temp (pg_temp LAST):\n" + "\n".join(loose)
    with world["owner"].connect() as c:
        rows = c.execute(text(
            "SELECT p.oid::regprocedure::text, p.proconfig FROM pg_proc p WHERE p.prosecdef "
            "AND p.pronamespace NOT IN ('pg_catalog'::regnamespace, 'information_schema'::regnamespace)")).all()
    assert len(rows) >= 10, rows
    for name, config in rows:
        paths = [c for c in (config or []) if c.startswith("search_path=")]
        assert paths, f"{name} has no pinned search_path"
        assert [p.strip() for p in paths[0].split("=", 1)[1].split(",")][-1] == "pg_temp", (name, paths)


@pytest.mark.parametrize("victim", ["identity_security_events", "agent_act_decisions"])
def test_a_temporary_catalog_cannot_make_the_owner_drop_an_audit_table(world, victim):
    """The reviewer's exploit: temporary pg_inherits/pg_class claim the audit table is an expired
    partition of run_events. It must answer false (or refuse) and leave the table."""
    with world["owner"].begin() as c:      # a real, long-expired month: its bound is the bait
        c.execute(text("SELECT boss_month_partition('run_events', DATE '2001-01-01')"))
    with world["app"].connect() as c:
        c.execute(text("CREATE TEMP TABLE pg_inherits (inhrelid oid, inhparent oid, inhseqno int)"))
        c.execute(text("INSERT INTO pg_temp.pg_inherits VALUES (CAST(:v AS regclass), 'run_events'::regclass, 1)"),
                  {"v": victim})
        c.execute(text("CREATE TEMP TABLE pg_class AS SELECT c.oid, c.relname, c.relnamespace, c.relkind, "
                       "c.relowner, c.relpersistence, (SELECT b.relpartbound FROM pg_catalog.pg_class b "
                       "WHERE b.relname = 'run_events_2001_01') AS relpartbound FROM pg_catalog.pg_class c "
                       "WHERE c.relname IN (:v, 'run_events')"), {"v": victim})
        try:
            dropped = c.execute(text("SELECT boss_drop_expired_partition('run_events', :v, 30)"),
                                {"v": victim}).scalar()
        except DBAPIError:
            dropped = None
            c.rollback()
        else:
            c.commit()
    assert dropped in (False, None)
    with world["owner"].connect() as c:
        assert c.execute(text("SELECT to_regclass(:v) IS NOT NULL"), {"v": victim}).scalar(), victim


def test_the_app_role_executes_only_the_named_doors(world):
    with world["owner"].connect() as c:
        for signature in db_roles.APP_FUNCTIONS:
            assert c.execute(text("SELECT has_function_privilege(:r, :f, 'EXECUTE')"),
                             {"r": world["role"], "f": signature}).scalar(), signature
        assert not c.execute(text("SELECT has_function_privilege(:r, 'boss_kg_graph_give(text,text)', "
                                  "'EXECUTE')"), {"r": world["role"]}).scalar()


def test_a_ddl_behind_a_block_comment_is_still_guarded(world):
    with world["app"].begin() as c:
        c.execute(text("/* lazy ensure */ CREATE TABLE IF NOT EXISTS orgs (id TEXT PRIMARY KEY)"))
        with pytest.raises(db_roles.SchemaNotMigrated):
            c.execute(text("/* a */\n-- b\nCREATE TABLE IF NOT EXISTS never_migrated_2 (id INT)"))


def test_the_migration_runs_no_table_rewriting_maintenance(world, monkeypatch):
    """Before the start only the schema and the grants: a conversion or a compaction on a large
    install could outlast the health window. Those run in `maintain`, after the start."""
    def _refuse(_engine):
        raise AssertionError("maintenance ran inside the migration")

    monkeypatch.setattr(db_roles, "_owner_maintenance", _refuse)
    url = world["owner"].url.render_as_string(hide_password=False)
    report = db_roles.migrate(url, app_password=world["password"], app_role=world["role"])
    assert report["app_role"] == world["role"]
    monkeypatch.undo()
    done = db_roles.maintain(url, delay=0, budget=300)
    assert {"events_partitioned", "indexes", "compacted"} <= set(done), done


def test_the_maintenance_holds_the_telemetry_lock(world):
    from boss_engine.services import telemetry_retention as tr

    with tr.leader_lock(world["owner"]) as held:
        assert held
        assert db_roles._owner_maintenance(world["owner"]) == {"skipped": "a telemetry sweep holds the lock"}


def test_an_index_build_the_budget_keeps_cutting_short_is_skipped_and_raised(world):
    """The budget alarm ends a CONCURRENTLY build and leaves the index INVALID: the next start
    would begin it again, and lose it again, for ever. After INDEX_ATTEMPTS_BEFORE_GIVING_UP cut
    short attempts it is skipped and a system finding says what to do."""
    from boss_engine.services import telemetry_retention as tr

    name, _table, _column = tr.TS_INDEXES[0]
    with world["owner"].begin() as c:
        c.execute(text(f'DROP INDEX IF EXISTS "{name}"'))
        c.execute(text("INSERT INTO owner_maintenance_attempts (item, attempts) VALUES (:i, :k) ON CONFLICT "
                       "(item) DO UPDATE SET finished_at = NULL, attempts = :k"),
                  {"i": name, "k": db_roles.INDEX_ATTEMPTS_BEFORE_GIVING_UP})
    done = db_roles._owner_maintenance(world["owner"])
    assert name in done["index_builds_skipped"] and name not in (done["indexes"] or [])
    with world["owner"].connect() as c:
        assert c.execute(text("SELECT count(*) FROM system_findings WHERE kind = "
                              "'owner_index_build_cut_short' AND status = 'open'")).scalar() == 1
        assert c.execute(text("SELECT to_regclass(:n)"), {"n": name}).scalar() is None
    # A build that finishes clears its record; the next pass tries again.
    with world["owner"].begin() as c:
        c.execute(text("DELETE FROM owner_maintenance_attempts WHERE item = :i"), {"i": name})
    again = db_roles._owner_maintenance(world["owner"])
    assert name not in again["index_builds_skipped"]
    with world["owner"].connect() as c:
        assert c.execute(text("SELECT finished_at IS NOT NULL FROM owner_maintenance_attempts "
                              "WHERE item = :i"), {"i": name}).scalar()


def test_a_multi_statement_string_mixing_a_lazy_create_is_refused(world):
    with world["app"].begin() as c:
        with pytest.raises(db_roles.SchemaNotMigrated):
            c.exec_driver_sql("CREATE TABLE IF NOT EXISTS orgs (id TEXT PRIMARY KEY); "
                              "UPDATE orgs SET name = name WHERE false")
        assert c.execute(text("SELECT 1")).scalar() == 1


def test_the_ledger_purge_switch_does_not_let_the_app_role_delete_ledger_rows(world):
    """BOSSAPP-1544 held under the app role: `SET LOCAL boss.ledger_purge = 'on'` is the owner's
    switch only. As boss_app, a DELETE of real run_events and agent_act_decisions rows is
    refused and the rows stay; boss_purge_project_ledger, the one door, deletes them."""
    pid = f"p_lp_{uuid.uuid4().hex[:8]}"
    with world["owner"].begin() as c:
        c.execute(text("INSERT INTO workspaces (id, org_id, name) VALUES ('ws_ar', 'org_ar', 'ar') "
                       "ON CONFLICT DO NOTHING"))
        c.execute(text("INSERT INTO projects (id, workspace_id, name, slug) VALUES (:p, 'ws_ar', :p, :p)"),
                  {"p": pid})
        c.execute(text("INSERT INTO run_events (id, project_id, run_id, seq, kind) "
                       "VALUES (:i, :p, 'run_lp', 1, 'step.started')"), {"i": f"evt_{pid}", "p": pid})
        act = f"act_{pid}"
        c.execute(text("INSERT INTO agent_acts (act_id, project_id, kind, root_act_id, handed_by_kind, "
                       "how, accountable, label) VALUES (:a, :p, 'run', :a, 'boss', 'named', "
                       "'person:test', 'ledger purge probe')"), {"a": act, "p": pid})
        c.execute(text("INSERT INTO agent_act_decisions (act_id, project_id, question, decided_by, chosen, "
                       "rationale, reversibility) VALUES (:a, :p, 'q?', 'agent:test', 'a', 'r.', "
                       "'irreversible')"), {"a": act, "p": pid})
    for table in ("run_events", "agent_act_decisions"):
        with world["app"].connect() as c:
            c.execute(text("BEGIN"))
            c.execute(text("SET LOCAL boss.ledger_purge = 'on'"))
            with pytest.raises(DBAPIError):
                c.execute(text(f"DELETE FROM {table} WHERE project_id = :p"), {"p": pid})
            c.rollback()
        with world["owner"].connect() as c:
            assert c.execute(text(f"SELECT count(*) FROM {table} WHERE project_id = :p"),
                             {"p": pid}).scalar() == 1, table
    with world["app"].begin() as c:
        purged = c.execute(text("SELECT boss_purge_project_ledger(:p)"), {"p": pid}).scalar()
    assert purged["run_events"] == 1 and purged["agent_act_decisions"] == 1, purged
    with world["owner"].connect() as c:
        for table in ("run_events", "agent_act_decisions"):
            assert c.execute(text(f"SELECT count(*) FROM {table} WHERE project_id = :p"),
                             {"p": pid}).scalar() == 0, table


def test_the_posture_names_the_database_role(world):
    from boss_engine.identity.posture import database_role_check

    with world["owner"].connect() as c:
        assert database_role_check(db=c)["status"] == "warn"
    with world["app"].connect() as c:
        got = database_role_check(db=c)
        assert got["status"] == "ok" and got["role"] == world["role"]


# ── the class: every lazy DDL in the source is applied by the migration ───────────────────────

#: DDL in these paths is not for BOSS's database: generated apps, an app's own Postgres or SQLite,
#: the per-run build-services server, the runner's local SQLite store, case-study fixtures.
_NOT_BOSS_DATABASE = ("engine/boss_engine/services/scaffold_service.py", "engine/boss_engine/infra_plugins/",
                      "engine/boss_engine/services/build_services.py", "apps/runner/", "scripts/case-study/",
                      "engine/boss_engine/services/telemetry_retention.py")


def _lazy_ddl_statements() -> list[tuple[str, str]]:
    from boss_engine.db import split_statements

    found = []
    for base in ("engine/boss_engine", "apps"):
        for path in (ROOT / base).rglob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or rel.startswith(_NOT_BOSS_DATABASE) or "node_modules" in rel:
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue
            prose = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}   # docstrings
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Constant) and isinstance(node.value, str)) or id(node) in prose:
                    continue
                # A format template ({table}) is filled at runtime: not a statement to look up.
                if "IF NOT EXISTS" not in node.value.upper() or re.search(r"\{[A-Za-z_]\w*\}", node.value):
                    continue
                for statement in split_statements(node.value):
                    head = " ".join(statement.split())
                    if any(p.match(head) for p in (db_roles._CREATE_TABLE, db_roles._CREATE_INDEX,
                                                    db_roles._ALTER_TABLE)) \
                            and not re.search(r"(?<![:\w]):[A-Za-z_]|%s|%\(", head) \
                            and " TEMP " not in head.upper():
                        found.append((rel, head))
    return found


def test_every_lazy_ddl_is_applied_by_the_migration(world):
    statements = _lazy_ddl_statements()
    assert len(statements) > 30, "the scan found too little; it is not reading the source"
    missing = []
    with world["owner"].connect() as c:
        raw = c.connection.dbapi_connection
        for rel, head in statements:
            if db_roles._applied(raw, head) is False:
                missing.append(f"{rel}: {head[:140]}")
    assert not missing, ("lazy DDL the owner's migration does not apply (add the module's SQL to "
                         "db.SERVICE_SCHEMAS or schema.sql; the app role cannot run it):\n"
                         + "\n".join(missing[:40]))
