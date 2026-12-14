"""Vigil's read-only MCP transport. Provider packages translate data, never authority."""
from __future__ import annotations

import re
from importlib.metadata import entry_points
from uuid import uuid4

from .base import SourceAuthError, SourceBadQuery, SourceUnreachable, as_signal_query

#: The largest answer one governed read may return (bytes of its JSON), and the most points one
#: query may bring back (the source's max_points_per_query). Larger answers are refused, never
#: parsed: a tool that returns a fleet's raw history in one call would exhaust the worker.
MAX_READ_BYTES = 32 * 1024 * 1024
from .mcp import McpMetricSource, parse_series_payload, unwrap_tool_output
from .grafana import dashboard_uid_from_url


class StandardProfile:
    def dashboard(self, document):
        return document

    def dashboard_args(self, uid):
        return {"uid": uid}

    def requests(self, signal, start, end, step, dims):
        yield {"query": signal.query, "start": start, "end": end, "step_s": step,
               "dims": dict(dims or {})}

    def series(self, response, arguments):
        return response


def profile_for(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name):
        raise ValueError("The metric profile must be an installed profile name.")
    if name == "standard":
        return StandardProfile()
    registered = list(entry_points(group="boss.vigil.metric_profiles", name=name))
    if len(registered) != 1:
        raise ValueError(f"Install one metric profile named {name!r} on the API and workers.")
    return registered[0].load()()


class GovernedSource(McpMetricSource):
    def __init__(self, connection, settings, project, server, config, run_id=None):
        super().__init__(connection, settings, project, server, config["query_tool"],
                         tenant_scope=("", project))
        self.profile = profile_for(config.get("profile", "standard"))
        self.dashboard_tool = config["dashboard_tool"]
        self.workflow_run = run_id

    def _read(self, tool_name, arguments):
        from sqlalchemy import text
        from .. import jobs
        from ..agents import AgentError
        from ...identity import grants, lineage, runs
        from ...services import connection_credentials as credentials
        from ...services.agent_loop import _invoke_mcp_skill
        from ...tools.mcp_read_tools import _available

        self._limiter.acquire(self.name)
        role = "vigil_validator"
        available, _ = _available(self.connection, self.project_id, role)
        selected = next(((s, t) for s, t in available if s["id"] == self.server["id"]
                         and t["name"] == tool_name), None)
        if selected is None:
            raise SourceAuthError(f"Vigil Validator needs a reviewed, allowed read grant for {tool_name}.")
        server, tool = selected
        if self.workflow_run:
            run = self.connection.execute(text(
                "SELECT tr.vigil_run_id FROM vigil_task_runs tr JOIN vigil_tasks t ON t.id = tr.task_id AND t.org_id = tr.org_id "
                "WHERE tr.workflow_run_id = :w AND t.project_id = :p"),
                {"w": self.workflow_run, "p": self.project_id}).scalar()
            try:
                acting = jobs.acting_for_run(self.connection, run) if run else None
            except AgentError as error:
                raise SourceAuthError(str(error)) from None
            if acting is None:
                raise SourceAuthError("Renew the workflow's delegated MCP authority.")
            aid = runs.agent_for_role(self.connection, self.project_id, role)
            grant = grants.load(acting.grant_id, db=self.connection)
            principal = credentials.CredentialPrincipal(acting.principal_id, role, aid, acting.grant_id)
            # The grant must let the run invoke a skill (the MCP read is one), not merely exist.
            if not (aid and grant and grants.covers(grant, agent_ids=[aid],
                                            permissions=frozenset({"skill:invoke"}),
                                            project_id=self.project_id, repos=(), run_id=acting.run_id,
                                            db=self.connection) and credentials.may_lend(
                                                self.connection, principal, target=server["id"])):
                raise SourceAuthError("The workflow grant must cover Vigil Validator, its project and this connector.")
        else:
            ctx = lineage.current_context()
            if ctx is None or not ctx.is_human_session:
                raise SourceAuthError("Sign in to import the dashboard with your account.")
            principal = credentials.CredentialPrincipal(person_id=ctx.principal.id)
        if server.get("credential_policy") != "per_user":
            raise SourceAuthError("Set the connector account policy to Each person.")
        from ...services.mcp_registry import _personal_read_timeout
        # AN EXPLICIT CALL TIMEOUT: a per-person read-only (tier 0) tool is called with the
        # personal-read timeout (BOSS_MCP_PERSONAL_READ_TIMEOUT_SECONDS, capped). Any other tool
        # would run on the client's default, so it is refused here.
        if _personal_read_timeout(self.settings, server, tool_name) is None:
            raise SourceAuthError(f"{tool_name} must be a read-only tool for Vigil to call it.")
        try:
            outcome = _invoke_mcp_skill(self.connection, self.settings, self.project_id, server,
                                        tool, arguments,
                                        run_id=self.workflow_run or f"import_{uuid4().hex}",
                                        step=0, actor=principal.person_id, caller=role, agent=role,
                                        credential_principal=principal, transient_read=True)
        except (ConnectionError, OSError) as exc:      # incl. timeouts: the source is unreachable
            raise SourceUnreachable(f"{self.name}: {str(exc)[:200]}", source=self.name) from None
        result = outcome.get("result") or {}
        if result.get("status") == "authentication_required":
            raise SourceAuthError("Reconnect your account for the configured MCP server in Skills & MCP.")
        if outcome.get("status") != "succeeded":
            raise SourceBadQuery(f"{tool_name} failed. Inspect the MCP invocation receipt.")
        output = unwrap_tool_output(result.get("output"))
        import json as _json

        size = len(_json.dumps(output, default=str).encode())
        if size > MAX_READ_BYTES:
            raise SourceBadQuery(f"{tool_name} answered {size:,} bytes, over the "
                                 f"{MAX_READ_BYTES:,} a Vigil read may return; narrow the query.",
                                 source=self.name)
        return output

    def fetch_dashboard(self, url):
        uid = dashboard_uid_from_url(url) if "/" in url else url
        if not uid or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", uid):
            raise SourceBadQuery("Use a Grafana dashboard URL or UID.")
        return self.profile.dashboard(self._read(self.dashboard_tool, self.profile.dashboard_args(uid)))

    def is_positive_event(self, signal):
        check = getattr(self.profile, "is_positive_event", None)
        return bool(check and check(signal))

    def query_range(self, signal_query, start, end, step_s, dims=None):
        sq = as_signal_query(signal_query)
        series = []
        cap = int(self.capabilities().max_points_per_query)
        for args in self.profile.requests(sq, start, end, step_s, dims):
            output = self._read(self.query_tool, args)
            got = parse_series_payload(sq, self.profile.series(output, args), start, end, step_s,
                                       preserve_native=self.is_positive_event(sq))
            points = sum(len(s.t) for s in got)
            if points > cap:
                raise SourceBadQuery(f"{sq.id}: {points:,} points in one answer, over the "
                                     f"{cap:,} a query may return; narrow it or raise the step.",
                                     source=self.name)
            series.extend(got)
        return series
