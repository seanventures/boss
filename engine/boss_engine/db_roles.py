"""THE APPLICATION CONNECTS AS A ROLE THAT CANNOT CHANGE THE SCHEMA (BOSSAPP-1535, threat model R26).

Before this, the api and worker connected as `boss`: the Postgres image's POSTGRES_USER and so a
superuser. Whoever controlled the API process could `ALTER TABLE … DISABLE TRIGGER` on the
append-only ledgers, drop them, or `SET session_replication_role = replica`, and the database
could not say no. Now there are two roles:

* the OWNER (`boss`, unchanged): owns every table. The API container's entrypoint runs the
  schema migration and the grants as it (`python -m boss_engine.db_roles migrate`), as a uid of its
  own, before the API starts, then starts the API without the owner's credentials in its
  environment (scripts/sandbox/entrypoint.sh). The table-rewriting maintenance (the events
  conversion, CONCURRENTLY index builds, compaction) runs once after the start, in the background,
  within a time budget (`… maintain`), never in the start's health window.
* the APP ROLE (`boss_app`): LOGIN, NOSUPERUSER, NOCREATEDB, NOCREATEROLE, NOREPLICATION,
  NOBYPASSRLS; SELECT/INSERT/UPDATE/DELETE on the tables, USAGE/SELECT/UPDATE on the sequences,
  EXECUTE on the owner's named doors (APP_FUNCTIONS), CONNECT/TEMPORARY on the database,
  read-only pg_monitor, and nothing else: no CREATE on any schema, no TRUNCATE, TRIGGER or REFERENCES. Default privileges give it
  the same on every table the owner creates later. It cannot ALTER, DISABLE TRIGGER, DROP or TRUNCATE a table it does not
  own, and it owns none of BOSS's tables.

What used to need the owner at runtime goes through narrow SECURITY DEFINER functions the owner
defines (db/schema.sql, "APP ROLE"): month and day partitions of the three partitioned logs and
dropping a partition past its floor, ANALYZE, and creating or dropping a knowledge graph's AGE
projection (the one thing the app role owns: a derived, rebuildable graph schema per project).

THE GUARD. Many services still carry a lazy `CREATE TABLE IF NOT EXISTS …` / `ADD COLUMN IF NOT
EXISTS` that runs on a request path; the migration has already applied every one of them
(db.SERVICE_SCHEMAS). Sent as the app role, each would fail ("permission denied for schema
public", "must be owner of table"), so `install_guard` (on the Engine class: every engine has it)
reads the catalog first when the session cannot run DDL: a statement whose object exists is
replaced by a no-op, one whose object is missing raises SchemaNotMigrated before it reaches the
server (the transaction stays usable), and everything else is sent as written, for the server to
allow (a temporary table, an object the app owns) or refuse. An owner or superuser session is
never changed.

THE SELF-TEST ROLE (`boss_selftest`). Self-fix runs BOSS's own API suite against a disposable
database on the same server (self_fix_build._api_suite), which creates and drops scratch
databases. That role has CREATEDB and owns `boss_selffix_test`, and has no privilege at all in
the live database (CONNECT on it is granted to the app role only). The app role is a member WITH
INHERIT TRUE, SET FALSE, so the storage cleanup can drop an expired scratch database the
self-test role made, and can never become that role to create one.

THE BACKUP ROLE (`boss_backup`). The scheduled self-backup (services/backup_scheduler.py) runs
`pg_dump` from the API. As the app role it failed on every run from the first table with row-level
security (org_isolation_policies, BOSSAPP-1523): pg_dump turns row security off and refuses a table
whose policy would hide rows, rather than dump part of it, and boss_app is NOBYPASSRLS on purpose.
So the dump connects as its own role: LOGIN, NOSUPERUSER, NOCREATEDB, NOCREATEROLE, NOREPLICATION,
BYPASSRLS, and READ ONLY (pg_read_all_data, CONNECT): it can read every row of every table for the
dump and change none. Its URL is BOSS_BACKUP_DATABASE_URL; the API never connects as it otherwise.

Credentials: BOSS_APP_DB_PASSWORD, BOSS_SELFTEST_DB_PASSWORD and BOSS_BACKUP_DB_PASSWORD (install.sh and
reconcile_api_credentials.py generate them, like BOSS_DB_PASSWORD). The password reaches Postgres
only as a SCRAM verifier computed here, so no statement (or a server log line about one) ever
carries it. Nothing in this module prints a URL or a password.
"""
from __future__ import annotations

import os
import re
import sys
from typing import Any, Optional

APP_ROLE = "boss_app"
SELFTEST_ROLE = "boss_selftest"
SELFTEST_DATABASE = "boss_selffix_test"
BACKUP_ROLE = "boss_backup"

OWNER_URL_ENV = "BOSS_DB_OWNER_URL"
APP_PASSWORD_ENV = "BOSS_APP_DB_PASSWORD"
APP_ROLE_ENV = "BOSS_APP_DB_ROLE"
SELFTEST_PASSWORD_ENV = "BOSS_SELFTEST_DB_PASSWORD"
BACKUP_PASSWORD_ENV = "BOSS_BACKUP_DB_PASSWORD"

_ROLE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")

#: The SECURITY DEFINER doors of db/schema.sql ("THE APP ROLE'S NARROW DOORS") the app role may
#: call; PUBLIC's EXECUTE on them is revoked. Fixed signatures (they are SQL text, not input).
APP_FUNCTIONS = ("boss_month_partition(text,date)", "boss_day_partition(text,date)",
                 "boss_default_partition(text)", "boss_drop_expired_partition(text,text,integer)",
                 "boss_analyze(text)", "boss_kg_create_graph(text)", "boss_kg_drop_graph(text)",
                 "run_events_ensure_partitions(integer)",
                 # The ledger purge doors (BOSSAPP-1544): project deletion, default-partition
                 # retention, expired run_events months, the incident demo's re-timer.
                 "boss_purge_project_ledger(text)",
                 "boss_prune_ledger_default_partition(text,timestamp with time zone,integer)",
                 "boss_drop_expired_run_events_partition(text,date)",
                 "boss_retime_incident_demo_ledger(text,text,jsonb,jsonb)")


class SchemaNotMigrated(RuntimeError):
    """A DDL statement the migration should have applied reached a session that may not run it."""


# ── the guard ─────────────────────────────────────────────────────────────────────────────────

#: The first word of a statement the guard looks at; anything else passes without a lookup.
#: Leading whitespace and comments, line (--) or block (/* */), before a statement's first word.
_LEAD = r"\s*(?:(?:--[^\n]*(?:\n|\Z)|/\*.*?\*/)\s*)*"
_HEAD = re.compile(_LEAD + r"(CREATE|ALTER|LOAD|ANALYZE|SET|RESET)\b", re.I | re.S)
_ROLE_CHANGE = re.compile(_LEAD + r"(?:SET\s+(?:SESSION\s+|LOCAL\s+)?(?:ROLE|SESSION\s+AUTHORIZATION)|"
                          r"RESET\s+(?:ROLE|SESSION\s+AUTHORIZATION|ALL))\b", re.I | re.S)
_IDENT = r'(?:"[^"]+"|[A-Za-z_][A-Za-z0-9_$]*)'
_QNAME = rf"({_IDENT}(?:\.{_IDENT})?)"
_CREATE_TABLE = re.compile(rf"CREATE\s+(?:UNLOGGED\s+)?TABLE\s+IF\s+NOT\s+EXISTS\s+{_QNAME}", re.I)
_CREATE_INDEX = re.compile(
    rf"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?IF\s+NOT\s+EXISTS\s+{_QNAME}", re.I)
_CREATE_SEQUENCE = re.compile(rf"CREATE\s+SEQUENCE\s+IF\s+NOT\s+EXISTS\s+{_QNAME}", re.I)
_CREATE_VIEW = re.compile(rf"CREATE\s+OR\s+REPLACE\s+VIEW\s+{_QNAME}", re.I)
_CREATE_FUNCTION = re.compile(rf"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+{_QNAME}\s*\(", re.I)
#: A function's dollar-quoted body ($$ … $$ or $tag$ … $tag$), as pg_proc.prosrc keeps it.
_DOLLAR_BODY = re.compile(r"\bAS\s+(\$[A-Za-z_]*\$)(.*?)\1", re.I | re.S)
_CREATE_EXTENSION = re.compile(rf"CREATE\s+EXTENSION\s+IF\s+NOT\s+EXISTS\s+{_QNAME}", re.I)
_CREATE_SCHEMA = re.compile(rf"CREATE\s+SCHEMA\s+IF\s+NOT\s+EXISTS\s+{_QNAME}", re.I)
_ALTER_TABLE = re.compile(rf"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?{_QNAME}\s+(.*)\Z", re.I | re.S)
_ADD_COLUMN = re.compile(rf"\s*ADD\s+(?:COLUMN\s+)?IF\s+NOT\s+EXISTS\s+({_IDENT})", re.I)
_LOAD_AGE = re.compile(r"LOAD\s+'age'\s*\Z", re.I)
_ANALYZE = re.compile(rf"ANALYZE\s+{_QNAME}\s*(?:\([^)]*\))?\s*\Z", re.I)
_NOOP = "SELECT 1 WHERE false"
_LEADING = re.compile(_LEAD, re.S)


def _bare(statement: str) -> str:
    """The statement without its leading comments and whitespace."""
    return statement[_LEADING.match(statement).end():].strip()
_CAPABLE = "boss_ddl_capable"


def _unquote(name: str) -> str:
    return ".".join(p[1:-1] if p.startswith('"') else p.lower() for p in re.findall(_IDENT, name))


def _scalar(dbapi_connection: Any, statement: str, params: tuple = ()) -> Any:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(statement, params)
        row = cursor.fetchone()
        return row[0] if row else None
    finally:
        cursor.close()


def session_is_superuser(dbapi_connection: Any) -> bool:
    return bool(_scalar(dbapi_connection, "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"))


def session_can_run_ddl(dbapi_connection: Any) -> bool:
    """A superuser, or a role that may CREATE in its schema (the owner). The app role may not."""
    return bool(_scalar(dbapi_connection,
                        "SELECT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) "
                        "OR COALESCE(has_schema_privilege(current_schema(), 'CREATE'), false)"))


def _applied(dbapi_connection: Any, statement: str) -> Optional[bool]:
    """True: the object this idempotent DDL creates is already there. False: it is missing.
    None: not a statement the guard knows; it is sent as written."""
    text = _bare(statement)
    for pattern, lookup in ((_CREATE_TABLE, "SELECT to_regclass(%s) IS NOT NULL"),
                            (_CREATE_INDEX, "SELECT to_regclass(%s) IS NOT NULL"),
                            (_CREATE_SEQUENCE, "SELECT to_regclass(%s) IS NOT NULL"),
                            (_CREATE_VIEW, "SELECT to_regclass(%s) IS NOT NULL"),
                            (_CREATE_SCHEMA, "SELECT to_regnamespace(%s) IS NOT NULL"),
                            (_CREATE_EXTENSION, "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = %s)")):
        m = pattern.match(text)
        if m:
            name = _unquote(m.group(1))
            if pattern is _CREATE_SCHEMA or pattern is _CREATE_EXTENSION:
                return bool(_scalar(dbapi_connection, lookup, (name,)))
            return bool(_scalar(dbapi_connection, lookup, (_quoted(name),)))
    m = _CREATE_FUNCTION.match(text)
    if m:
        qualified = _unquote(m.group(1))
        name = qualified.split(".")[-1]
        schema = qualified.split(".")[0] if "." in qualified else None
        if not _scalar(dbapi_connection, "SELECT EXISTS (SELECT 1 FROM pg_proc WHERE proname = %s)",
                       (name,)):
            return False
        # Applied only when a function of that name already has THIS definition — body, argument
        # list, SECURITY DEFINER and SET clauses (a lazy create the migration ran). Anything else
        # is a REPLACE, not a create already applied: it goes to the server as written, which lets
        # the owner migrate (an attribute-only change included) and refuses anyone else (an app
        # role swapping the audit log's append-only trigger function, F1 test_13), never a
        # silent no-op that tells the caller it worked.
        return True if _same_function(dbapi_connection, text, m, name, schema) else None
    m = _ALTER_TABLE.match(text)
    if m:
        from .db import _split_top_level_commas

        clauses = _split_top_level_commas(m.group(2))
        columns = [_ADD_COLUMN.match(c) for c in clauses]
        if not clauses or not all(columns):
            return None
        table = _unquote(m.group(1)).split(".")[-1]
        for c in columns:
            column = _unquote(c.group(1))
            if not _scalar(dbapi_connection,
                           "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE "
                           "table_schema = current_schema() AND table_name = %s AND column_name = %s)",
                           (table, column)):
                return False
        return True
    return None


#: Common type spellings, as pg_get_function_arguments() prints them.
_TYPE_ALIASES = ((r"\btimestamptz\b", "timestamp with time zone"), (r"\btimestamp\b(?! with)",
                  "timestamp without time zone"), (r"\bint8\b", "bigint"), (r"\bint4\b", "integer"),
                 (r"\bint2\b", "smallint"), (r"\bint\b", "integer"), (r"\bbool\b", "boolean"),
                 (r"\bvarchar\b", "character varying"), (r"\bfloat8\b", "double precision"),
                 (r"\bdecimal\b", "numeric"))
_SET_CLAUSE = re.compile(r"\bSET\s+([A-Za-z_][A-Za-z0-9_.]*)\s*(?:=|\bTO\b)\s*"
                         r"((?:'[^']*'|[^\s,;]+)(?:\s*,\s*(?:'[^']*'|[^\s,;]+))*)", re.I)


def _norm(value: str) -> str:
    return re.sub(r"\s+", "", value.replace('"', "").replace("'", "").lower())


def _norm_args(value: str) -> str:
    out = " ".join(value.lower().split())
    for pattern, word in _TYPE_ALIASES:
        out = re.sub(pattern, word, out)
    return _norm(out)


def _function_args(text: str, opening: int) -> Optional[str]:
    """The text between the parenthesis that opens at `opening` and the one that closes it."""
    depth = 0
    for i in range(opening, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return text[opening + 1:i]
    return None


def _same_function(dbapi_connection: Any, text: str, m: "re.Match[str]", name: str,
                   schema: Optional[str]) -> bool:
    """Is there already a function `name` with exactly the definition this statement creates?"""
    args = _function_args(text, m.end() - 1)
    body = _DOLLAR_BODY.search(text, m.end())
    if args is None or body is None:
        return False
    attrs = text[m.end() + len(args):body.start()] + " " + text[body.end():]
    secdef = bool(re.search(r"\bSECURITY\s+DEFINER\b", attrs, re.I))
    config = sorted(_norm(f"{k}={v}") for k, v in _SET_CLAUSE.findall(attrs))
    # Every other attribute a REPLACE can change on its own: volatility, STRICT, LEAKPROOF and
    # the language (an owner's attribute-only migration is never mistaken for one applied).
    volatile = next((w[0].lower() for w in re.findall(r"\b(IMMUTABLE|STABLE|VOLATILE)\b", attrs,
                                                        re.I)), "v")
    strict = bool(re.search(r"\bSTRICT\b|\bRETURNS\s+NULL\s+ON\s+NULL\s+INPUT\b", attrs, re.I))
    leakproof = bool(re.search(r"(?<!NOT )\bLEAKPROOF\b", attrs, re.I))
    language = re.search(r"\bLANGUAGE\s+'?([A-Za-z_][A-Za-z0-9_]*)'?", attrs, re.I)
    if language is None:
        return False
    rows = []
    cursor = dbapi_connection.cursor()
    try:
        # Unqualified: the schema the server would create it in (the first on search_path).
        cursor.execute(
            "SELECT p.prosrc, p.prosecdef, p.proconfig, pg_get_function_arguments(p.oid), "
            "p.provolatile, p.proisstrict, p.proleakproof, l.lanname "
            "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "JOIN pg_language l ON l.oid = p.prolang "
            "WHERE p.proname = %s AND n.nspname = COALESCE(%s::text, current_schema())",
            (name, schema))
        rows = cursor.fetchall()
    finally:
        cursor.close()
    # The body as written, or as SQLAlchemy's text() sent it (a literal % doubled for the
    # driver's pyformat; psycopg undoes it on the way to the server).
    bodies = {body.group(2), body.group(2).replace("%%", "%")}
    for prosrc, prosecdef, proconfig, arguments, provolatile, proisstrict, proleakproof, lanname \
            in rows:
        if (prosrc in bodies and bool(prosecdef) == secdef
                and sorted(_norm(c) for c in (proconfig or [])) == config
                and _norm_args(arguments or "") == _norm_args(args)
                and str(provolatile) == volatile and bool(proisstrict) == strict
                and bool(proleakproof) == leakproof
                and str(lanname).lower() == language.group(1).lower()):
            return True
    return False


_INDEX_ON = re.compile(rf"\s+ON\s+(?:ONLY\s+)?{_QNAME}", re.I)


def _quoted(name: str) -> str:
    return '"' + '"."'.join(name.split(".")) + '"'


def _permitted(dbapi_connection: Any, statement: str) -> bool:
    """Whether this session may run a create the catalog says is still to do: CREATE in the
    target schema, or ownership of the table an index or a column goes on."""
    text = _bare(statement)
    owns = ("SELECT pg_has_role(current_user, c.relowner, 'USAGE') FROM pg_class c "
            "WHERE c.oid = to_regclass(%s)")
    m = _CREATE_INDEX.match(text)
    if m:
        on = _INDEX_ON.search(text, m.end())
        return bool(on and _scalar(dbapi_connection, owns, (_quoted(_unquote(on.group(1))),)))
    m = _ALTER_TABLE.match(text)
    if m:
        return bool(_scalar(dbapi_connection, owns, (_quoted(_unquote(m.group(1))),)))
    for pattern in (_CREATE_TABLE, _CREATE_SEQUENCE, _CREATE_VIEW, _CREATE_FUNCTION):
        m = pattern.match(text)
        if m:
            name = _unquote(m.group(1))
            schema = name.split(".")[0] if "." in name else None
            return bool(_scalar(dbapi_connection,
                                "SELECT has_schema_privilege(COALESCE(%s, current_schema()), 'CREATE')",
                                (schema,)))
    return False


def _rewrite(dbapi_connection: Any, statement: str) -> Optional[str]:
    """The statement an app-role session sends instead of ``statement``; None: send it as is."""
    from .db import split_statements

    parts = split_statements(statement)
    if len(parts) == 1:
        one = _bare(parts[0])
        if _LOAD_AGE.match(one):
            # Preloaded by the server (shared_preload_libraries=age); LOAD itself is superuser-only.
            return _NOOP
        m = _ANALYZE.match(one)
        if m:
            name = _unquote(m.group(1))
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?", name):
                return None
            owned = _scalar(dbapi_connection,
                            "SELECT pg_has_role(current_user, c.relowner, 'USAGE') FROM pg_class c "
                            "WHERE c.oid = to_regclass(%s)", (_quoted(name),))
            if owned or owned is None:
                return None
            # Validated identifier: quoted again inside boss_analyze, which ANALYZEs by regclass.
            return f"SELECT boss_analyze('{name}')"
    verdicts = [_applied(dbapi_connection, p) for p in parts]
    if len(parts) > 1 and any(v is not None for v in verdicts) and any(v is None for v in verdicts):
        # A lazy create sent together with other statements: neither half can be judged alone
        # (the server would refuse the create as this role anyway). Refused whole, before it runs.
        raise SchemaNotMigrated(
            "a multi-statement string mixes a lazy create with other statements; BOSS's application "
            "role may not change the schema, and the migration applies the create. Send the "
            f"statements one by one. First statements: {[' '.join(p.split())[:80] for p in parts[:3]]}")
    if not parts or any(v is None for v in verdicts):
        return None
    if all(verdicts):
        return _NOOP
    missing = [p for p, v in zip(parts, verdicts) if not v]
    if all(_permitted(dbapi_connection, p) for p in missing):
        return None  # the role may: an index on a table it owns (a knowledge graph's label table)
    missing = [" ".join(p.split())[:120] for p in missing]
    raise SchemaNotMigrated(
        "the database is missing what this statement creates, and BOSS's application role may not "
        "change the schema: run the migration as the database owner (python -m boss_engine.db_roles "
        f"migrate; the API's entrypoint does at every start). Missing: {missing[:3]}")


def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    if executemany or not isinstance(statement, str) or not _HEAD.match(statement):
        return statement, parameters
    try:
        if conn.dialect.name != "postgresql":
            return statement, parameters
        info = conn.connection.info
        raw = conn.connection.dbapi_connection
    except Exception:  # noqa: BLE001 — not a pooled DBAPI connection we can look at
        return statement, parameters
    if _ROLE_CHANGE.match(statement):
        info.pop(_CAPABLE, None)
        return statement, parameters
    head = _HEAD.match(statement).group(1).upper()
    if head in ("SET", "RESET"):
        return statement, parameters
    try:
        # Only a superuser is never looked at. Any other role, the owner included, goes through
        # the catalog per statement: a create that is already applied is a no-op for everyone;
        # one still to do is sent when THIS role may do it in THAT statement's schema or on that
        # table (_permitted), and refused otherwise. No answer is cached across statements but
        # the role's superuser bit (dropped on SET ROLE / RESET ROLE).
        superuser = info.get(_CAPABLE)
        if superuser is None:
            superuser = info[_CAPABLE] = session_is_superuser(raw)
        if superuser:
            return statement, parameters
        replacement = _rewrite(raw, statement)
    except SchemaNotMigrated:
        raise
    except Exception:  # noqa: BLE001 — cannot tell (an aborted transaction): the server decides
        return statement, parameters
    if replacement is None:
        return statement, parameters
    if parameters and replacement != _NOOP:
        return statement, parameters
    return replacement, (type(parameters)() if isinstance(parameters, (dict, tuple, list)) else parameters)


def install_guard() -> None:
    """On the Engine CLASS, so every engine — the API's, the worker's, one a service builds — has it."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    if not event.contains(Engine, "before_cursor_execute", _before_cursor_execute):
        event.listen(Engine, "before_cursor_execute", _before_cursor_execute, retval=True)


def engine_ddl_capability(engine: Any) -> Optional[bool]:
    """Whether ``engine`` connects as a role that may migrate (owner or superuser); None when the
    database cannot be reached."""
    try:
        with engine.connect() as connection:
            if connection.dialect.name != "postgresql":
                return True
            return session_can_run_ddl(connection.connection.dbapi_connection)
    except Exception:  # noqa: BLE001
        return None


def engine_can_run_ddl(engine: Any) -> bool:
    """False also when the database cannot be reached: the caller then skips owner-only work."""
    return bool(engine_ddl_capability(engine))


def connection_can_run_ddl(connection: Any) -> bool:
    try:
        if connection.dialect.name != "postgresql":
            return True
        return session_can_run_ddl(connection.connection.dbapi_connection)
    except Exception:  # noqa: BLE001
        return False


# ── provisioning (as the owner) ───────────────────────────────────────────────────────────────

def _verifier(dbapi_connection: Any, password: str, role: str) -> str:
    """The SCRAM-SHA-256 verifier Postgres stores, computed client-side: the statement that sets
    it carries no password."""
    raw = dbapi_connection.pgconn.encrypt_password(password.encode("utf-8"), role.encode("utf-8"),
                                                   b"scram-sha-256")
    return raw.decode("ascii")


def _login_role(cursor: Any, dbapi_connection: Any, role: str, password: str, *, createdb: bool,
                bypassrls: bool = False) -> None:
    from psycopg import sql

    attrs = ("LOGIN NOSUPERUSER NOCREATEROLE NOREPLICATION INHERIT "
             + ("BYPASSRLS " if bypassrls else "NOBYPASSRLS ")
             + ("CREATEDB" if createdb else "NOCREATEDB"))
    cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
    verb = "ALTER" if cursor.fetchone() else "CREATE"
    cursor.execute(sql.SQL("{} ROLE {} WITH " + attrs + " PASSWORD {}").format(
        sql.SQL(verb), sql.Identifier(role), sql.Literal(_verifier(dbapi_connection, password, role))))


def provision(owner_engine: Any, *, app_password: str, app_role: str = APP_ROLE,
              selftest_password: str = "", selftest_role: str = SELFTEST_ROLE,
              selftest_database: str = SELFTEST_DATABASE, backup_password: str = "",
              backup_role: str = BACKUP_ROLE) -> dict[str, Any]:
    """Create or update the app role (and the self-test and backup roles when their passwords are given), and
    grant exactly what each may do, in the owner session's schema (`public` on an install; a test
    run's private schema in a test). Idempotent; runs at every migration. Returns what it did,
    with no credential in it."""
    from psycopg import sql

    for name in (app_role, selftest_role, backup_role):
        if not _ROLE_NAME.match(name):
            raise ValueError("a database role name must be a lower-case identifier")
    if not app_password:
        raise ValueError(f"{APP_PASSWORD_ENV} is empty")
    out: dict[str, Any] = {"app_role": app_role, "graphs": 0, "selftest": False, "backup": False}
    with owner_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        raw = connection.connection.dbapi_connection
        with raw.cursor() as cursor:
            cursor.execute("SELECT current_user, current_database(), current_schema()")
            owner, database, schema = cursor.fetchone()
            if owner == app_role:
                raise ValueError("the migration must run as the database owner, not the app role")
            _login_role(cursor, raw, app_role, app_password, createdb=False)
            if not schema:
                raise ValueError("the owner's session has no schema to grant in")
            ident, db_ident, owner_ident, ns = (sql.Identifier(app_role), sql.Identifier(database),
                                                sql.Identifier(owner), sql.Identifier(schema))
            for statement in (
                # Nobody but the owner creates in the schema; only the app role may connect.
                sql.SQL("REVOKE CREATE ON SCHEMA {} FROM PUBLIC").format(ns),
                sql.SQL("REVOKE CONNECT, TEMPORARY ON DATABASE {} FROM PUBLIC").format(db_ident),
                sql.SQL("GRANT CONNECT, TEMPORARY ON DATABASE {} TO {}").format(db_ident, ident),
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(ns, ident),
                sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {} TO {}").format(ns, ident),
                sql.SQL("GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA {} TO {}").format(ns, ident),
                # What the owner creates later — a migration's new table, a partition made by a
                # SECURITY DEFINER function — is the app's to use the same way, never to alter.
                sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} GRANT SELECT, INSERT, "
                        "UPDATE, DELETE ON TABLES TO {}").format(owner_ident, ns, ident),
                sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} GRANT USAGE, SELECT, "
                        "UPDATE ON SEQUENCES TO {}").format(owner_ident, ns, ident),
            ):
                cursor.execute(statement)
            # EXECUTE on the owner's narrow doors by name, never on every function: a later
            # extension's or migration's function stays PUBLIC's default, not a grant of ours.
            for signature in APP_FUNCTIONS:
                cursor.execute("SELECT to_regprocedure(%s) IS NOT NULL", (signature,))
                if cursor.fetchone()[0]:
                    cursor.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {} TO {}").format(
                        sql.SQL(signature), ident))
            # Read-only monitoring (pg_monitor: every session in pg_stat_activity, the server's
            # settings, pg_ls_tmpdir): the system doctor and the storage watch read them. It holds
            # no write and no DDL.
            cursor.execute(sql.SQL("GRANT pg_monitor TO {}").format(ident))
            # The security event log is narrower still: SELECT and INSERT, and its three
            # functions (schema.sql's identity_audit_grant_app, written for exactly this role).
            cursor.execute("SELECT to_regprocedure('identity_audit_grant_app(text)') IS NOT NULL")
            if cursor.fetchone()[0]:
                cursor.execute("SELECT identity_audit_grant_app(%s)", (app_role,))
            # Apache AGE: reading its catalog, and the per-project graphs (derived, rebuilt from
            # kg_nodes/kg_edges) belong to the app role, which writes them through cypher.
            cursor.execute("SELECT to_regnamespace('ag_catalog') IS NOT NULL")
            if cursor.fetchone()[0]:
                cursor.execute(sql.SQL("GRANT USAGE ON SCHEMA ag_catalog TO {}").format(ident))
                cursor.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA ag_catalog TO {}").format(ident))
                cursor.execute("SELECT to_regprocedure('boss_kg_graph_give(text,text)') IS NOT NULL")
                if cursor.fetchone()[0]:
                    cursor.execute("SELECT name::text FROM ag_catalog.ag_graph g WHERE name::text ~ "
                                   "'^kg_[0-9a-f]{24}$' AND pg_get_userbyid((SELECT nspowner FROM "
                                   "pg_namespace WHERE nspname = g.name::text)) <> %s", (app_role,))
                    for (graph,) in cursor.fetchall():
                        cursor.execute("SELECT boss_kg_graph_give(%s, %s)", (graph, app_role))
                        out["graphs"] += 1
            if selftest_password:
                if not _ROLE_NAME.match(selftest_database) or "test" not in selftest_database:
                    raise ValueError("the self-test database must be named like a test database")
                _login_role(cursor, raw, selftest_role, selftest_password, createdb=True)
                cursor.execute("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s",
                               (selftest_database,))
                row = cursor.fetchone()
                st, st_db = sql.Identifier(selftest_role), sql.Identifier(selftest_database)
                if row and row[0] != selftest_role:
                    # Made by the superuser before this role existed: disposable, so made again.
                    cursor.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(st_db))
                    row = None
                if not row:
                    cursor.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(st_db, st))
                cursor.execute(sql.SQL("GRANT {} TO {} WITH INHERIT TRUE, SET FALSE").format(st, ident))
                out["selftest"] = True
            if backup_password:
                # THE BACKUP ROLE: reads every row (BYPASSRLS + pg_read_all_data), writes none, so
                # the scheduled dump is whole and never partial. pg_dump refuses an RLS table it
                # cannot read in full, which is how boss_app failed every hour (module docstring).
                _login_role(cursor, raw, backup_role, backup_password, createdb=False, bypassrls=True)
                bk = sql.Identifier(backup_role)
                cursor.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(db_ident, bk))
                cursor.execute(sql.SQL("GRANT pg_read_all_data TO {}").format(bk))
                cursor.execute(sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(bk))
                # NO SECURITY DEFINER FUNCTION: one runs as its owner, so EXECUTE on it would be a
                # way to write. None is PUBLIC's (the app role keeps its own grants), none is this
                # role's, and functions the owner creates later grant it nothing (schema.sql's
                # last block does the same for boss_backup at every migration).
                cursor.execute("SELECT p.oid::regprocedure::text FROM pg_catalog.pg_proc p "
                               "WHERE p.prosecdef AND p.pronamespace = to_regnamespace(%s)", (schema,))
                for (signature,) in cursor.fetchall():
                    cursor.execute(sql.SQL("REVOKE ALL ON FUNCTION {} FROM PUBLIC").format(sql.SQL(signature)))
                cursor.execute(sql.SQL("REVOKE ALL ON ALL FUNCTIONS IN SCHEMA {} FROM {}").format(ns, bk))
                cursor.execute(sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} REVOKE "
                                       "EXECUTE ON FUNCTIONS FROM {}").format(owner_ident, ns, bk))
                out["backup"] = True
    if selftest_password:
        _selftest_extensions(owner_engine, selftest_database, selftest_role)
    return out


def _selftest_extensions(owner_engine: Any, database: str, role: str) -> None:
    """The extensions schema.sql creates, made in the self-test database by the owner: AGE is not
    a trusted extension, so the self-test role could not create it there itself. Best effort."""
    from psycopg import sql
    from sqlalchemy import create_engine

    target = owner_engine.url.set(database=database)
    engine = create_engine(target, future=True, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as connection:
            raw = connection.connection.dbapi_connection
            with raw.cursor() as cursor:
                for extension in ("vector", "age"):
                    try:
                        cursor.execute(sql.SQL("CREATE EXTENSION IF NOT EXISTS {}").format(
                            sql.Identifier(extension)))
                    except Exception:  # noqa: BLE001 — not on this server: those tests skip
                        continue
                cursor.execute("SELECT to_regnamespace('ag_catalog') IS NOT NULL")
                if cursor.fetchone()[0]:
                    cursor.execute(sql.SQL("GRANT USAGE ON SCHEMA ag_catalog TO {}").format(sql.Identifier(role)))
                    cursor.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA ag_catalog TO {}").format(
                        sql.Identifier(role)))
    except Exception:  # noqa: BLE001 — the self-test suite then skips what needs them
        pass
    finally:
        engine.dispose()


# ── the migration, then the owner's maintenance ───────────────────────────────────────────────

MAINTENANCE_DELAY_ENV = "BOSS_OWNER_MAINTENANCE_DELAY_SECONDS"
MAINTENANCE_BUDGET_ENV = "BOSS_OWNER_MAINTENANCE_BUDGET_SECONDS"
#: After the API's start: the maintenance never competes with the boot or its health window.
MAINTENANCE_DELAY_SECONDS = 120
#: The whole pass, every step included; past it the process exits and the server ends its query.
MAINTENANCE_BUDGET_SECONDS = 900


#: An index build that the budget cut short this many times in a row is no longer tried at a start.
INDEX_ATTEMPTS_BEFORE_GIVING_UP = 2


def _attempts(engine: Any) -> Any:
    """`(item, phase)` → owner_maintenance_attempts: "start" counts an attempt, "done" ends it."""
    from sqlalchemy import text

    def record(item: str, phase: str) -> None:
        with engine.begin() as c:
            if phase == "start":
                c.execute(text(
                    "INSERT INTO owner_maintenance_attempts (item) VALUES (:i) ON CONFLICT (item) DO "
                    "UPDATE SET started_at = now(), finished_at = NULL, attempts = CASE WHEN "
                    "owner_maintenance_attempts.finished_at IS NULL THEN "
                    "owner_maintenance_attempts.attempts + 1 ELSE 1 END"), {"i": item})
            else:
                c.execute(text("UPDATE owner_maintenance_attempts SET finished_at = now(), attempts = 0 "
                               "WHERE item = :i"), {"i": item})
    return record


def _cut_short(engine: Any) -> list[dict[str, Any]]:
    """Index builds a budget alarm ended before they finished, too often to try again."""
    from sqlalchemy import text

    from .services import telemetry_retention as tr

    names = [n for n, _t, _c in tr.TS_INDEXES]
    with engine.connect() as c:
        rows = c.execute(text(
            "SELECT a.item, a.attempts, (SELECT i.indisvalid FROM pg_catalog.pg_index i "
            "WHERE i.indexrelid = to_regclass(a.item)) AS valid FROM owner_maintenance_attempts a "
            "WHERE a.item = ANY(:n) AND a.finished_at IS NULL AND a.attempts >= :k"),
            {"n": names, "k": INDEX_ATTEMPTS_BEFORE_GIVING_UP}).mappings().all()
    return [dict(r) for r in rows if r["valid"] is not True]


def _raise_cut_short(engine: Any, stuck: list[dict[str, Any]]) -> None:
    try:
        from .services import system_doctor
        from .services import telemetry_retention as tr

        tables = {n: t for n, t, _c in tr.TS_INDEXES}
        with engine.begin() as c:
            system_doctor.raise_findings(c, [{
                "kind": "owner_index_build_cut_short", "severity": "warn",
                "title": "An index build does not fit the maintenance time budget",
                "detail": ("BOSS's start-up maintenance stopped building "
                           + ", ".join(f"{r['item']} (on {tables.get(r['item'], '?')})" for r in stuck)
                           + f" {INDEX_ATTEMPTS_BEFORE_GIVING_UP} times at its time budget and no "
                           "longer tries. Raise BOSS_OWNER_MAINTENANCE_BUDGET_SECONDS, or build it "
                           "once by hand as the database owner: DROP INDEX CONCURRENTLY IF EXISTS "
                           "<name>; CREATE INDEX CONCURRENTLY <name> ON <table> (<column>)."),
                "evidence": {"state": sorted(r["item"] for r in stuck)}}])
    except Exception:  # noqa: BLE001 — the finding is a courtesy; the skip is what matters
        pass


def _owner_maintenance(engine: Any) -> dict[str, Any]:
    """The steps that rewrite tables (they need the owner) and used to run on the API's hourly
    thread: the events conversion and its month partitions, the CONCURRENTLY index builds, and
    compaction. Under the telemetry retention's leader lock, as that thread took it, so it never
    runs beside a sweep. Each step takes its locks with a timeout; each reports and none fails
    the others. An index build the time budget cut short INDEX_ATTEMPTS_BEFORE_GIVING_UP times is
    skipped from then on and raised as a system finding, so a huge table cannot make every start
    begin (and lose) the same build."""
    from .services import telemetry_retention as tr

    with tr.leader_lock(engine) as held:
        if not held:
            return {"skipped": "a telemetry sweep holds the lock"}
        try:
            stuck = _cut_short(engine)
        except Exception:  # noqa: BLE001 — no record table yet: nothing is known to be stuck
            stuck = []
        if stuck:
            _raise_cut_short(engine, stuck)
        skip = [r["item"] for r in stuck]
        out: dict[str, Any] = {"index_builds_skipped": skip}
        for name, step in (("events_partitioned", lambda: tr.ensure_partitioned(engine)),
                           ("indexes", lambda: tr.ensure_indexes(engine, skip=skip,
                                                                 on_attempt=_attempts(engine))),
                           ("compacted", lambda: tr.compact(engine))):
            try:
                out[name] = step()
            except Exception as exc:  # noqa: BLE001
                out[name] = f"skipped: {type(exc).__name__}"
        return out


def _owner_engine(owner_url: str) -> Any:
    from sqlalchemy import create_engine, event

    engine = create_engine(owner_url, future=True, pool_pre_ping=True)

    @event.listens_for(engine, "connect")
    def _check_the_client(dbapi_connection, _record):  # noqa: ANN001
        # A maintenance process that exits at its budget leaves no statement running behind it.
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("SET client_connection_check_interval = '10s'")
        finally:
            cursor.close()
        dbapi_connection.commit()

    return engine


def migrate(owner_url: str, *, app_password: str, app_role: str = APP_ROLE,
            selftest_password: str = "", backup_password: str = "") -> dict[str, Any]:
    """BEFORE THE API STARTS: the schema and the roles, nothing that rewrites a table. On a large
    install a conversion or a compaction could outlast the start's health window, so those run in
    `maintain`, after the start (review of BOSSAPP-1535)."""
    from .config import get_settings
    from .db import ensure_schema, wait_for_database

    engine = _owner_engine(owner_url)
    try:
        if not wait_for_database(engine, timeout_s=180.0):
            raise RuntimeError("the database did not answer within 180 s")
        ensure_schema(engine, get_settings())
        return provision(engine, app_password=app_password, app_role=app_role,
                         selftest_password=selftest_password, backup_password=backup_password)
    finally:
        engine.dispose()


def maintain(owner_url: str, *, delay: float, budget: float, sleep=None) -> dict[str, Any]:
    """AFTER THE START, ONCE, WITHIN A BUDGET: the owner's table-rewriting maintenance (the
    entrypoint starts it in the background beside the API). An alarm ends the process at the
    budget; the server then ends any statement it left (client_connection_check_interval)."""
    import signal
    import time as _time

    (sleep or _time.sleep)(max(0.0, delay))
    if budget > 0 and hasattr(signal, "SIGALRM"):
        signal.alarm(int(budget))
    engine = _owner_engine(owner_url)
    try:
        return _owner_maintenance(engine)
    finally:
        if budget > 0 and hasattr(signal, "SIGALRM"):
            signal.alarm(0)
        engine.dispose()


def _seconds(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name) or default))
    except ValueError:
        return default


def _main(argv: list[str]) -> int:
    if argv[:1] not in (["migrate"], ["maintain"]):
        sys.stderr.write("usage: python -m boss_engine.db_roles migrate|maintain\n"
                         f"  reads {OWNER_URL_ENV}, {APP_PASSWORD_ENV} and (optional) "
                         f"{SELFTEST_PASSWORD_ENV} and {BACKUP_PASSWORD_ENV} from the environment\n")
        return 2
    owner_url = (os.environ.get(OWNER_URL_ENV) or "").strip()
    app_password = os.environ.get(APP_PASSWORD_ENV) or ""
    if not owner_url or (argv[0] == "migrate" and not app_password):
        sys.stderr.write(f"db_roles: {OWNER_URL_ENV} and {APP_PASSWORD_ENV} must both be set\n")
        return 2
    # ensure_schema and the services it imports read DATABASE_URL: in this process, the owner's.
    os.environ["DATABASE_URL"] = owner_url
    if argv[0] == "maintain":
        try:
            done = maintain(owner_url, delay=_seconds(MAINTENANCE_DELAY_ENV, MAINTENANCE_DELAY_SECONDS),
                            budget=_seconds(MAINTENANCE_BUDGET_ENV, MAINTENANCE_BUDGET_SECONDS))
        except Exception as exc:  # noqa: BLE001 — one line, never a URL
            sys.stderr.write(f"db_roles: owner maintenance stopped: {type(exc).__name__}\n")
            return 1
        print(f"[db_roles] owner maintenance done: {', '.join(sorted(done))}", flush=True)
        return 0
    role = (os.environ.get(APP_ROLE_ENV) or APP_ROLE).strip()
    try:
        report = migrate(owner_url, app_password=app_password, app_role=role,
                         selftest_password=os.environ.get(SELFTEST_PASSWORD_ENV) or "",
                         backup_password=os.environ.get(BACKUP_PASSWORD_ENV) or "")
    except Exception as exc:  # noqa: BLE001 — one line, never a URL
        sys.stderr.write(f"db_roles: migration failed: {type(exc).__name__}: "
                         f"{str(exc).splitlines()[0][:300] if str(exc) else ''}\n")
        return 1
    graphs = f"; {report['graphs']} graph(s) handed to the app role" if report["graphs"] else ""
    selftest = "; self-test role ready" if report["selftest"] else ""
    selftest += "; backup role ready" if report.get("backup") else ""
    print(f"[db_roles] schema migrated as the owner; app role {report['app_role']} granted DML "
          f"only{selftest}{graphs}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
