"""The metric sources an org's Vigil tasks read (vigil_sources): configuration, never credentials.

    kind            config                                                    credential
    prometheus      base_url, proxy_prefix?, timeout_s, rate_limit_per_s,     secret_ref (bearer),
    mimir/thanos/   scrape_interval_s                                         or bearer_env (an
    victoriametrics                                                           env-var NAME)
    grafana         base_url, datasource_uid, datasource_type, org_id?, ...   the same
    boss_floor      project_id (a project of this org; BOSS's own metric floor, promql_lite)

THE SOURCE ALLOWLIST (BOSSAPP-1676). Sources are user-configurable, so a base URL is accepted only
when its host is on the org's ``settings.sources.allowed_hosts`` or the operator's
BOSS_CREDENTIAL_HOSTS, checked against the addresses it resolves to (``sources.base.
check_source_url``): when it is saved, when a source is built for a run, and again before every
request (``allowed_hosts`` on the source, so a DNS answer that changes mid-run is caught).
"""
from __future__ import annotations

import json
import re
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Mapping, Optional

from sqlalchemy import text

KINDS = ("prometheus", "mimir", "victoriametrics", "thanos", "grafana", "boss_floor", "mcp")
HTTP_KINDS = ("prometheus", "mimir", "victoriametrics", "thanos", "grafana")
_CONFIG_KEYS = {
    "mcp": ("server_id", "query_tool", "dashboard_tool", "profile", "profile_options",
            "grafana_url", "alternate_source_id"),
    "prometheus": ("base_url", "proxy_prefix", "timeout_s", "rate_limit_per_s",
                   "scrape_interval_s", "bearer_env"),
    "grafana": ("base_url", "datasource_uid", "datasource_type", "prometheus_uid", "org_id",
                "timeout_s", "rate_limit_per_s", "scrape_interval_s", "bearer_env"),
    "boss_floor": ("project_id", "scrape_interval_s"),
}


class SourceConfigError(ValueError):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def _keys_for(kind: str) -> tuple[str, ...]:
    return _CONFIG_KEYS["prometheus" if kind in ("mimir", "victoriametrics", "thanos") else kind]


def _row(r: Mapping[str, Any]) -> dict[str, Any]:
    archived = r.get("archived_at")
    return {"id": r["id"], "name": r["name"], "kind": r["kind"], "config": dict(r["config"] or {}),
            "has_secret": bool(r["secret_ref"]),
            "archived": archived is not None,
            "archived_at": archived.isoformat() if archived else None,
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None}


_COLUMNS = "id, name, kind, config, secret_ref, archived_at, created_at, updated_at"


def org_of_project(connection: Any, project_id: str) -> Optional[str]:
    return connection.execute(text(
        "SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE p.id = :p"), {"p": project_id}).scalar()


def allowed_hosts(connection: Any, org_id: str) -> list[str]:
    from . import settings_store

    return list(settings_store.resolved(connection, org_id).sources.allowed_hosts)


def check_config(connection: Any, org_id: str, kind: str, config: Mapping[str, Any],
                 secret_ref: Optional[str] = None, *, resolve: Optional[Callable] = None
                 ) -> dict[str, Any]:
    if kind not in KINDS:
        raise SourceConfigError(f"kind is one of {', '.join(KINDS)}")
    if not isinstance(config, Mapping):
        raise SourceConfigError("config is an object")
    extra = sorted(set(config) - set(_keys_for(kind)))
    if extra:
        raise SourceConfigError(f"unknown config field(s) for {kind}: {', '.join(extra)}")
    out = json.loads(json.dumps(dict(config)))
    if kind == "mcp":
        from .sources.governed_mcp import profile_for
        # A profile that knows its tools (grafana_mcp: query_prometheus, get_dashboard_by_uid)
        # fills them in; its options are checked by the profile itself, never read from the
        # environment.
        if "profile_options" in out and not isinstance(out["profile_options"], dict):
            raise SourceConfigError("profile_options is an object")
        try:
            profile = profile_for(out.get("profile", "standard"), out.get("profile_options") or None)
        except ValueError as error:
            raise SourceConfigError(str(error)) from None
        for k, v in (getattr(profile, "default_tools", None) or {}).items():
            if not (isinstance(out.get(k), str) and out[k].strip()):
                out[k] = v
        legacy_tools = getattr(profile, "validator_tools", ())
        if len(legacy_tools) == 2 and not out.get("dashboard_tool") and not out.get("query_tool"):
            out["dashboard_tool"], out["query_tool"] = legacy_tools
        if getattr(profile, "options", None) is not None:
            out["profile_options"] = dict(profile.options)
        if secret_ref or not all(isinstance(out.get(k), str) and out[k].strip()
                                 for k in ("server_id", "query_tool", "dashboard_tool")):
            raise SourceConfigError("An MCP source needs a server ID and two read tools. It uses the person's account.")
        from .report_links import valid_base
        if "grafana_url" in out and not valid_base(out["grafana_url"]):
            raise SourceConfigError("grafana_url must be a browser base URL without credentials or query parameters")
        if out.get("alternate_source_id") in (None, ""):
            out.pop("alternate_source_id", None)
        else:
            check_alternate(connection, org_id, out["alternate_source_id"])
        return out
    if kind == "boss_floor":
        pid = str(out.get("project_id") or "")
        if not pid or org_of_project(connection, pid) != org_id:
            raise SourceConfigError("a BOSS floor source names a project of this organization",
                                    404)
        if secret_ref:
            raise SourceConfigError("the BOSS floor needs no credential")
        return out
    url = str(out.get("base_url") or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise SourceConfigError("base_url must be an http(s) URL")
    if kind == "grafana" and not (out.get("datasource_uid") or out.get("prometheus_uid")):
        raise SourceConfigError("a Grafana source names its datasource_uid")
    from .sources.base import SourceError, check_source_url

    try:
        check_source_url(url, allowed_hosts(connection, org_id), resolve=resolve)
    except SourceError as error:
        raise SourceConfigError(error.message) from None
    if secret_ref is not None and not str(secret_ref).startswith("sr_"):
        raise SourceConfigError("secret_ref names a stored secret reference (sr_…)")
    return out


#: The kinds an MCP source's ALTERNATE SOURCE may be: a direct Prometheus-compatible API that
#: answers the same PromQL the dashboard's datasource does (v1.5.3).
ALTERNATE_KINDS = ("prometheus", "victoriametrics", "mimir", "thanos")


def check_alternate(connection: Any, org_id: str, source_id: Any) -> str:
    """An MCP source's ``alternate_source_id``: a live direct Prometheus-compatible source of
    this organization. The validator's alternate-source check re-reads a finding's window there
    (``tasks.coverage_for_scope``)."""
    sid = str(source_id or "").strip()
    row = connection.execute(text(
        "SELECT kind, archived_at FROM vigil_sources WHERE org_id = :o AND id = :i"),
        {"o": org_id, "i": sid}).mappings().first()
    if row is None:
        raise SourceConfigError("alternate_source_id names a metric source of this organization",
                                404)
    if row["kind"] not in ALTERNATE_KINDS:
        raise SourceConfigError("the alternate source must be a direct Prometheus or "
                                "VictoriaMetrics source (one that answers PromQL itself)")
    if row["archived_at"] is not None:
        raise SourceConfigError("the alternate source is archived: restore it or pick another")
    return sid


def prepare_validator(connection: Any, org_id: str, config: Mapping[str, Any], *,
                      actor: str = "vigil") -> list[tuple[str, str]]:
    """Before an MCP source's dashboard is imported: its server is given to Vigil's read agents
    (Validator, Root Cause) in the Operations project, so a source registered before the agents
    existed (or before the server was granted) reads at once. Database only: nothing is asked of
    the server, no person's account is lent and no tool is reviewed here (a review stays a
    person's, or the first-add annotation review's). A server a person took off an agent stays
    off (vigil.access.grant_servers). Returns the (role, server) pairs granted now."""
    from . import access, operations

    project = operations.find(connection, org_id)
    server_id = str((config or {}).get("server_id") or "").strip()
    if not project or not server_id:
        return []
    pid = project["project_id"]
    access.ensure_agents(connection, pid, actor=actor)
    return access.grant_servers(connection, pid, actor=actor, server_ids=[server_id])


def create(connection: Any, org_id: str, body: Mapping[str, Any], *, actor: str,
           resolve: Optional[Callable] = None) -> dict[str, Any]:
    name = str(body.get("name") or "").strip()
    if not 1 <= len(name) <= 120:
        raise SourceConfigError("a source needs a name (at most 120 characters)")
    kind = str(body.get("kind") or "")
    secret = body.get("secret_ref") or None
    config = check_config(connection, org_id, kind, body.get("config") or {}, secret,
                          resolve=resolve)
    if kind == "mcp":
        # Connecting an MCP metric source is the connector set-up: the read agents it is
        # granted to exist from here (never written from a read path).
        from . import operations

        operations.prepare_read_agents(connection, org_id, actor=actor)
    sid = f"vs_{uuid.uuid4().hex[:16]}"
    try:
        with connection.begin_nested():
            connection.execute(text(
                "INSERT INTO vigil_sources (org_id, id, name, kind, config, secret_ref, "
                "created_by) VALUES (:o, :i, :n, :k, CAST(:c AS jsonb), :s, :a)"),
                {"o": org_id, "i": sid, "n": name, "k": kind, "c": json.dumps(config),
                 "s": secret, "a": str(actor)[:200]})
    except Exception as error:  # noqa: BLE001 — the unique name
        if "unique" in str(error).lower() or "duplicate" in str(error).lower():
            raise SourceConfigError("a source with that name exists", 409) from None
        raise
    return get(connection, org_id, sid)


def get(connection: Any, org_id: str, source_id: str) -> Optional[dict[str, Any]]:
    r = connection.execute(text(
        f"SELECT {_COLUMNS} FROM vigil_sources WHERE org_id = :o AND id = :i"),
        {"o": org_id, "i": source_id}).mappings().first()
    return _row(r) if r else None


def list_sources(connection: Any, org_id: str) -> list[dict[str, Any]]:
    """Every source, archived ones too (``archived``), each with the live tasks that read it
    (``used_by``: id and name), so a picker can leave archived ones out and a row can say who
    would be affected."""
    rows = connection.execute(text(
        f"SELECT {_COLUMNS} FROM vigil_sources WHERE org_id = :o ORDER BY name"),
        {"o": org_id}).mappings().all()
    users = _users(connection, org_id)
    return [{**_row(r), "used_by": users.get(r["id"], [])} for r in rows]


def _users(connection: Any, org_id: str, source_id: Optional[str] = None
           ) -> dict[str, list[dict[str, str]]]:
    """The live (not archived) tasks whose current version reads each source."""
    rows = connection.execute(text(
        "SELECT v.definition->>'source_id' AS sid, t.id, t.name FROM vigil_task_versions v "
        "JOIN vigil_tasks t ON t.id = v.task_id AND t.current_version = v.version "
        "WHERE t.org_id = :o AND t.status <> 'archived'"
        + (" AND v.definition->>'source_id' = :i" if source_id else "") + " ORDER BY t.name"),
        {"o": org_id, "i": source_id}).mappings().all()
    out: dict[str, list[dict[str, str]]] = {}
    for r in rows:
        out.setdefault(str(r["sid"]), []).append({"id": r["id"], "name": r["name"]})
    return out


def update(connection: Any, org_id: str, source_id: str, body: Mapping[str, Any], *,
           actor: str, resolve: Optional[Callable] = None) -> dict[str, Any]:
    """Edit a source in place (PATCH): its name, its config (checked by ``check_config`` exactly
    as on create, the profile and its ``profile_options`` included) and its secret reference.
    The kind never changes: a different kind is a different source."""
    cur = connection.execute(text(
        "SELECT kind, name, config, secret_ref FROM vigil_sources WHERE org_id = :o AND id = :i"),
        {"o": org_id, "i": source_id}).mappings().first()
    if cur is None:
        raise SourceConfigError("no such source", 404)
    kind = str(cur["kind"])
    if "kind" in body and body["kind"] not in (None, kind):
        raise SourceConfigError("a source's kind cannot change: add a new source of that kind")
    name = str(body["name"]).strip() if body.get("name") is not None else str(cur["name"])
    if not 1 <= len(name) <= 120:
        raise SourceConfigError("a source needs a name (at most 120 characters)")
    secret = (body.get("secret_ref") or None) if "secret_ref" in body else cur["secret_ref"]
    config = body["config"] if body.get("config") is not None else dict(cur["config"] or {})
    config = check_config(connection, org_id, kind, config, secret, resolve=resolve)
    try:
        with connection.begin_nested():
            connection.execute(text(
                "UPDATE vigil_sources SET name = :n, config = CAST(:c AS jsonb), "
                "secret_ref = :s, updated_at = now() WHERE org_id = :o AND id = :i"),
                {"o": org_id, "i": source_id, "n": name, "c": json.dumps(config), "s": secret})
    except Exception as error:  # noqa: BLE001 — the unique name
        if "unique" in str(error).lower() or "duplicate" in str(error).lower():
            raise SourceConfigError("a source with that name exists", 409) from None
        raise
    return {**get(connection, org_id, source_id), "used_by": _users(connection, org_id,
                                                                    source_id).get(source_id, [])}


def set_archived(connection: Any, org_id: str, source_id: str, archived: bool, *,
                 actor: str) -> dict[str, Any]:
    """Archive (or restore) a source. An archived source is kept, and the tasks that read it
    keep it, but a new task (or a task changed to another source and back) cannot pick it."""
    done = connection.execute(text(
        "UPDATE vigil_sources SET archived_at = CASE WHEN :a THEN COALESCE(archived_at, now()) "
        "ELSE NULL END, archived_by = CASE WHEN :a THEN :who ELSE NULL END, updated_at = now() "
        "WHERE org_id = :o AND id = :i"),
        {"o": org_id, "i": source_id, "a": bool(archived), "who": str(actor)[:200]}).rowcount
    if not done:
        raise SourceConfigError("no such source", 404)
    return {**get(connection, org_id, source_id), "used_by": _users(connection, org_id,
                                                                    source_id).get(source_id, [])}


def delete(connection: Any, org_id: str, source_id: str) -> bool:
    """Delete a source no live task reads; refused (409, naming them) while one does."""
    users = _users(connection, org_id, source_id).get(source_id, [])
    if users:
        names = ", ".join(u["name"] for u in users[:3]) + (f" and {len(users) - 3} more"
                                                           if len(users) > 3 else "")
        raise SourceConfigError(
            f"{len(users)} live task{'s' if len(users) != 1 else ''} read this source ({names}): "
            "archive it instead, or move those tasks to another source first", 409)
    return connection.execute(text("DELETE FROM vigil_sources WHERE org_id = :o AND id = :i"),
                              {"o": org_id, "i": source_id}).rowcount > 0


@contextmanager
def _same(connection: Any):
    """The step's own connection as a ``connect()`` context (no new transaction)."""
    yield connection


def build(connection: Any, app_settings: Any, org_id: str, source_id: str, *,
          connect: Optional[Callable[[], Any]] = None, resolve: Optional[Callable] = None,
          operations_project: Optional[str] = None, workflow_run: Optional[str] = None) -> Any:
    """The MetricSource for a configured source, allowlist checked (again) now."""
    r = connection.execute(text(
        "SELECT id, name, kind, config, secret_ref FROM vigil_sources "
        "WHERE org_id = :o AND id = :i"), {"o": org_id, "i": source_id}).mappings().first()
    if r is None:
        raise SourceConfigError("the task's metric source no longer exists", 404)
    kind, config = r["kind"], dict(r["config"] or {})
    connect = connect or (lambda: _same(connection))
    if kind == "mcp":
        from . import operations
        from .sources.governed_mcp import GovernedSource
        from ..services.mcp_registry import get_mcp_server
        project = operations.find(connection, org_id)
        if not project or (operations_project and operations_project != project["project_id"]):
            raise SourceConfigError("The connector belongs in this organization's Operations project.", 403)
        server = get_mcp_server(connection, project["project_id"], config["server_id"])
        if not server:
            raise SourceConfigError("Sync the MCP server into the Operations project.", 404)
        return GovernedSource(connection, app_settings, project["project_id"], server, config, workflow_run)
    if kind == "boss_floor":
        from .sources.floor import BossFloorSource

        pid = str(config.get("project_id") or "")
        if org_of_project(connection, pid) != org_id:
            raise SourceConfigError("the floor source's project is not in this organization", 403)
        return BossFloorSource(connect, pid, name=r["name"],
                               scrape_interval_s=int(config.get("scrape_interval_s") or 60))
    hosts = allowed_hosts(connection, org_id)
    from .sources.base import check_source_url, secret_ref_auth

    check_source_url(str(config["base_url"]), hosts, resolve=resolve)
    auth = None
    if r["secret_ref"]:
        auth = secret_ref_auth(connect, app_settings, operations_project or "", r["secret_ref"],
                               base_url=str(config["base_url"]),
                               connector="grafana" if kind == "grafana" else "prometheus")
    spec = {**config, "kind": kind, "name": r["name"]}
    if kind == "grafana":
        from .sources.grafana import from_spec
    else:
        from .sources.prometheus import from_spec
    src = from_spec(spec, auth=auth)
    src.allowed_hosts = tuple(hosts)
    return src


# ── a source's read-only checks (the console's Test and Detect) ───────────────────────────────

#: The window a Test reads: the last hour, one point a minute.
TEST_WINDOW_S = 3600
TEST_STEP_S = 60
TEST_DEFAULT_QUERY = "count(up)"


def test_query(connection: Any, org_id: str, source_id: str) -> tuple[str, dict[str, Any]]:
    """What Test reads: the first signal of a signal set imported from this source (its
    template variables at their "All" value), else ``count(up)``."""
    r = connection.execute(text(
        "SELECT signals, variables FROM vigil_signal_sets WHERE org_id = :o AND source_id = :s "
        "ORDER BY updated_at DESC LIMIT 1"), {"o": org_id, "s": source_id}).mappings().first()
    for sig in (r["signals"] if r else None) or []:
        q = str((sig or {}).get("query") or "").strip()
        if q:
            names = [v.get("name") for v in (r["variables"] or []) if isinstance(v, Mapping)]
            return all_as_regex(q), {n: "$__all" for n in names if n}
    return TEST_DEFAULT_QUERY, {}


_EQ_VARIABLE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"(\$\{?[A-Za-z_][A-Za-z0-9_]*'
                          r'(?::[A-Za-z]+)?\}?|\[\[[A-Za-z_][A-Za-z0-9_]*\]\])"')


def all_as_regex(query: str) -> str:
    """A template variable at its "All" value is a regex (``.*``), as Grafana itself sends it:
    an equality matcher on it (``region="$region"``) becomes a regex matcher
    (``region=~"$region"``), so the variable expands to every value instead of to none."""
    return _EQ_VARIABLE.sub(r'\1=~"\2"', query or "")


TEST_MAX_WINDOW_S = 24 * 3600
TEST_MAX_POINTS = 1440


def test_window(start: Any = None, end: Any = None, *, now: Optional[float] = None
                ) -> tuple[int, int, int]:
    """(start, end, step) for a source test: the hour before ``end`` (default now), or the
    ``start``-``end`` window asked for, at most 24 h, at a step that keeps it under 1,440
    points. Epoch seconds or ISO 8601 date-times."""
    import math
    import time as _time

    def ts(v: Any, what: str) -> Optional[int]:
        if v is None or v == "":
            return None
        if isinstance(v, bool):
            raise SourceConfigError(f"{what} is epoch seconds or an ISO date-time")
        if isinstance(v, (int, float)):
            return int(v)
        from datetime import datetime, timezone
        try:
            d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except ValueError:
            raise SourceConfigError(f"{what} is epoch seconds or an ISO date-time") from None
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return int(d.timestamp())

    e = ts(end, "end")
    st = ts(start, "start")
    e = int(now if now is not None else _time.time()) if e is None else e
    st = e - TEST_WINDOW_S if st is None else st
    if st >= e:
        raise SourceConfigError("the test window's start must be before its end")
    if e - st > TEST_MAX_WINDOW_S:
        raise SourceConfigError("a source test reads at most 24 hours")
    step = max(TEST_STEP_S, int(math.ceil((e - st) / TEST_MAX_POINTS / TEST_STEP_S))
               * TEST_STEP_S)
    e -= e % step
    st -= st % step
    return st, e, step


def test_source(connection: Any, app_settings: Any, org_id: str, source_id: str, *,
                now: Optional[float] = None, start: Any = None, end: Any = None
                ) -> dict[str, Any]:
    """One read-only range query over the hour before ``end`` (default now), or the window
    ``start``-``end`` (at most 24 h): how many series and points came back. Writes nothing to
    the catalogue (no source, region, signal or run changes)."""
    import time as _time

    from .sources.base import SignalQuery

    start, end, step = test_window(start, end, now=now)
    src = build(connection, app_settings, org_id, source_id)
    query, variables = test_query(connection, org_id, source_id)
    t0 = _time.monotonic()
    fell_back = ""
    try:
        got = src.query_range(SignalQuery(id="test", query=query, variables=variables),
                              start, end, step)
    except Exception as error:
        if query == TEST_DEFAULT_QUERY:
            raise
        # The signal's query could not run here: say why, then read count(up) instead.
        from .redact import line

        fell_back = "fell back to count(up): " + line(
            str(getattr(error, "message", "") or error) or type(error).__name__)[:300]
        query, variables = TEST_DEFAULT_QUERY, {}
        got = src.query_range(SignalQuery(id="test", query=query), start, end, step)
    import numpy as np

    points = int(sum(int(np.count_nonzero(~np.isnan(s.v))) for s in got))
    return {"ok": True, "query": query, "start": start, "end": end, "step_s": step,
            "series": len(got), "points": points, "fell_back": fell_back,
            "seconds": round(_time.monotonic() - t0, 2)}


def detect_datasources(connection: Any, app_settings: Any, org_id: str, *, server_id: str,
                       profile: str) -> dict[str, Any]:
    """The datasources a profile can read through the org's MCP server (``list_datasources``,
    on the governed read path, as the signed-in person). Nothing is saved: the person picks
    one, and it becomes the source's ``profile_options.datasource_uid``."""
    from . import operations
    from ..services.mcp_registry import get_mcp_server
    from .sources.governed_mcp import GovernedSource

    project = operations.find(connection, org_id)
    if not project:
        raise SourceConfigError("Set up the Operations project first.", 409)
    server = get_mcp_server(connection, project["project_id"], str(server_id or ""))
    if not server:
        raise SourceConfigError("Sync the MCP server into the Operations project.", 404)
    if profile != "grafana_mcp":
        raise SourceConfigError(f"the {profile} profile has no datasource to pick")
    from .sources.grafana_mcp import DASHBOARD_TOOL, DATASOURCES_TOOL, GrafanaMcpProfile

    # A placeholder datasource: list_datasources reads none.
    src = GovernedSource(connection, app_settings, project["project_id"], server,
                         {"query_tool": DATASOURCES_TOOL, "dashboard_tool": DASHBOARD_TOOL,
                          "profile": profile, "profile_options": {"datasource_uid": "detect"}})
    found = src.datasources()
    default = next((d["uid"] for d in found if d["default"]), found[0]["uid"] if found else None)
    return {"datasources": found, "default": default}
