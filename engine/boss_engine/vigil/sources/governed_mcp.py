"""Vigil's read-only MCP transport. Provider packages translate data, never authority."""
from __future__ import annotations

import re
import time
from importlib.metadata import entry_points
from itertools import chain
from uuid import uuid4

from .base import SourceReconnectRequired, SourceAuthError, SourceBadQuery, SourceBusy, SourceUnreachable, as_signal_query

#: The largest answer one governed read may return (bytes of its JSON), and the most points one
#: query may bring back (the source's max_points_per_query). Larger answers are refused, never
#: parsed: a tool that returns a fleet's raw history in one call would exhaust the worker.
MAX_READ_BYTES = 32 * 1024 * 1024
#: How many times one query may be halved to fit the point cap (2^6 = 64 pieces at most).
MAX_SPLITS = 63
#: The connector account policies a Vigil read may use: each person's own (preferred), each
#: person's own with the org's shared sign-in as fallback, or the org's shared read-only one.
READ_POLICIES = ("per_user", "per_user_fallback", "shared")
from .mcp import McpMetricSource, parse_series_payload, unwrap_tool_output
from .grafana import dashboard_uid_from_url


def failed_read(tool_name, outcome, source=""):
    """The error for a governed read that did not succeed, WITH ITS RECEIPT: the invocation id
    and the runtime's own reason (a budget refusal, a policy, the tool's error), so the run log
    and the report's coverage say what happened instead of "inspect the receipt". A refusal
    that clears by itself (``budget.transient``, an admission held by another transaction) is
    ``SourceBusy`` (retried); anything else is ``SourceBadQuery``."""
    outcome = outcome if isinstance(outcome, dict) else {}
    result = outcome.get("result") if isinstance(outcome.get("result"), dict) else {}
    why = str(outcome.get("reason") or result.get("error") or result.get("message")
              or outcome.get("status") or "no reason given").strip()[:240]
    receipt = str(outcome.get("id") or outcome.get("invocation_id") or "").strip()
    budget = outcome.get("budget") if isinstance(outcome.get("budget"), dict) else {}
    transient = bool(budget.get("transient")) or "is busy" in why.lower() \
        or "retry shortly" in why.lower()
    words = (f"{tool_name} {'was refused for now' if transient else 'failed'}: {why}"
             + (f" (invocation {receipt})" if receipt else ""))
    err = (SourceBusy if transient else SourceBadQuery)(words, source=source)
    err.receipt = receipt
    return err


def split_window(args, start_key, end_key, parse, render):
    """Two requests for the two halves of ``args``' window, or None when it cannot be halved."""
    try:
        lo, hi = parse(args[start_key]), parse(args[end_key])
    except (KeyError, TypeError, ValueError):
        return None
    if hi - lo < 2:
        return None
    mid = lo + (hi - lo) // 2
    return [{**args, end_key: render(mid)}, {**args, start_key: render(mid)}]


class StandardProfile:
    def dashboard(self, document):
        return document

    def dashboard_args(self, uid):
        return {"uid": uid}

    def requests(self, signal, start, end, step, dims):
        yield {"query": signal.query, "start": start, "end": end, "step_s": step,
               "dims": dict(dims or {})}

    def split_request(self, args):
        return split_window(args, "start", "end", int, int)

    def series(self, response, arguments):
        return response


#: Profiles BOSS ships (no entry point needed). Others are installed as
#: ``boss.vigil.metric_profiles`` entry points.
BUILT_IN = ("standard", "grafana_mcp")


def _built_in(name):
    if name == "standard":
        return StandardProfile
    if name == "grafana_mcp":
        from .grafana_mcp import GrafanaMcpProfile
        return GrafanaMcpProfile
    return None


def profile_for(name, options=None):
    """The metric profile ``name``, made with the source's ``profile_options``. A built-in
    profile, or one installed entry point; an entry-point profile that takes no options is made
    without them (and refuses options it cannot take)."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name):
        raise ValueError("The metric profile must be an installed profile name.")
    if options is not None and not isinstance(options, dict):
        raise ValueError("profile_options is an object")
    factory = _built_in(name)
    if factory is None:
        registered = list(entry_points(group="boss.vigil.metric_profiles", name=name))
        if len(registered) != 1:
            raise ValueError(f"Install one metric profile named {name!r} on the API and workers.")
        factory = registered[0].load()
    if factory is StandardProfile:
        if options:
            raise ValueError("The standard profile takes no profile options.")
        return StandardProfile()
    import inspect

    # Options go ONLY to a factory that declares a parameter named ``options``, by keyword: a
    # legacy profile's own parameters (``__init__(self, timeout=30)``) never receive them.
    try:
        takes = "options" in inspect.signature(factory).parameters
    except (TypeError, ValueError):
        takes = False
    if takes:
        return factory(options=dict(options or {}))
    if options:
        raise ValueError(f"The {name} profile takes no profile options.")
    return factory()


def installed_profiles():
    """Every profile a source may name: the built-ins, then installed entry points."""
    names = list(BUILT_IN)
    try:
        names += sorted({ep.name for ep in entry_points(group="boss.vigil.metric_profiles")}
                        - set(BUILT_IN))
    except Exception:  # noqa: BLE001 — a broken package never hides the built-ins
        pass
    return names


def access_link(server_id):
    """The console link where a person fixes one MCP server's access for Vigil."""
    from ..access import SKILLS_MCP

    return f"{SKILLS_MCP}&server={server_id}"


class GovernedSource(McpMetricSource):
    def __init__(self, connection, settings, project, server, config, run_id=None):
        super().__init__(connection, settings, project, server, config["query_tool"],
                         tenant_scope=("", project))
        self.profile = profile_for(config.get("profile", "standard"),
                                   config.get("profile_options") or None)
        self.dashboard_tool = config["dashboard_tool"]
        self.workflow_run = run_id
        # A profile that can list label values (Regions › Discover) says so.
        if hasattr(self.profile, "label_values_request"):
            from dataclasses import replace
            self._caps = replace(self._caps, label_values=True)

    def label_values(self, label, match=None):
        """Values of ``label`` through the profile's label tool (``label_values_request`` /
        ``label_values`` hooks), on the governed read path."""
        import time

        hook = getattr(self.profile, "label_values_request", None)
        if hook is None:
            raise SourceBadQuery(f"{self.name}: the {getattr(self.profile, 'name', 'metric')} "
                                 "profile cannot list label values", source=self.name)
        tool, args = hook(label, match, time.time())
        return self.profile.label_values(self._read(tool, args))

    def datasources(self):
        """The datasources the profile can read (the source form's Detect), read-only."""
        hook = getattr(self.profile, "datasources_request", None)
        if hook is None:
            raise SourceBadQuery(f"{self.name}: this profile has no datasource to pick",
                                 source=self.name)
        tool, args = hook()
        return self.profile.datasources(self._read(tool, args))

    def fetch_annotations(self, *, dashboard_uid=None, tags=None, match_any=False, start, end,
                          limit=500):
        """Grafana annotations through the profile's annotation tool (``get_annotations``), on
        the governed read path. A profile without one raises SourceBadQuery; a missing grant
        raises like any read (the run says so once and carries on)."""
        hook = getattr(self.profile, "annotations_request", None)
        if hook is None:
            raise SourceBadQuery(f"{self.name}: the {getattr(self.profile, 'name', 'metric')} "
                                 "profile cannot read annotations", source=self.name)
        tool, args = hook(dashboard_uid, tags, match_any, start, end, limit)
        return self.profile.annotations(self._read(tool, args))

    def fetch_alert_rules(self, dashboard_uid=None):
        """Grafana alert rules through the profile's rules tool (``alerting_rules_read``),
        on the governed read path: the list, then each rule that names ``dashboard_uid`` in
        its annotations, in full (threshold, ``for:``). None when the profile has no rules
        tool; a missing grant raises like any read (the import reports it and carries on)."""
        hook = getattr(self.profile, "alert_rules_list_request", None)
        if hook is None:
            return None
        from .grafana_mcp import ALERT_RULE_GETS, ALERT_RULE_PAGES

        listed, cursor = [], None
        for _ in range(ALERT_RULE_PAGES):
            tool, args = hook(cursor)
            rows, cursor = self.profile.alert_rules_page(self._read(tool, args))
            listed += rows
            if not cursor:
                break
        wanted = [r for r in listed if dashboard_uid is None
                  or (r.get("annotations") or {}).get("__dashboardUid__") == dashboard_uid]
        full = []
        for r in wanted[:ALERT_RULE_GETS]:
            if r.get("data"):
                full.append(dict(r))
                continue
            tool, args = self.profile.alert_rules_get_request(r.get("uid"))
            full.append(self.profile.alert_rule(self._read(tool, args)))
        return {"rules": full, "listed": len(listed), "for_dashboard": len(wanted)}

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
            from .. import access

            # NEVER A BARE REFUSAL (v1.5.3): the agents hold every Operations server by default
            # (vigil/access.py), so this is a person's restriction or a tool not reviewed as a
            # read; say where it is fixed.
            try:
                access.grant_servers(self.connection, self.project_id,
                                     server_ids=[self.server["id"]])
            except Exception:  # noqa: BLE001 — the refusal below still says what to do
                pass
            available, _ = _available(self.connection, self.project_id, role)
            selected = next(((s, t) for s, t in available if s["id"] == self.server["id"]
                             and t["name"] == tool_name), None)
        if selected is None:
            raise SourceAuthError(
                f"Vigil Validator cannot use {tool_name} on this MCP server: it is not reviewed "
                "as a read, is turned off, or the server was taken off the agent. Check it in "
                f"Skills & MCP › {self.server.get('name') or 'the server'} › Tools and Agents "
                f"({access_link(self.server['id'])}).")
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
                raise SourceAuthError(
                    "This run acts for nobody: open the task and press Renew authority (scheduled "
                    "runs act under the task owner's standing delegation, made when they create, "
                    "edit or run the task), or press Run now yourself.")
            aid = runs.agent_for_role(self.connection, self.project_id, role)
            grant = grants.load(acting.grant_id, db=self.connection)
            principal = credentials.CredentialPrincipal(acting.principal_id, role, aid, acting.grant_id)
            # The grant must let the run invoke a skill (the MCP read is one), not merely exist.
            # Lending a PERSON'S credential also needs their delegation (may_lend); a shared
            # connection lends nobody's, so it needs no extra grant.
            policy = str(server.get("credential_policy") or "shared")
            # A PERSON'S OWN credential is lent only with their delegation (may_lend): always
            # under per_user, and under per_user_fallback whenever the call would carry theirs.
            # Only a read that resolves to the org's shared connection lends no one's.
            lends_personal = policy == "per_user" or (
                policy == "per_user_fallback" and not self._via(server, principal, policy))
            if not (aid and grant and grants.covers(grant, agent_ids=[aid],
                                            permissions=frozenset({"skill:invoke"}),
                                            project_id=self.project_id, repos=(), run_id=acting.run_id,
                                            db=self.connection) and (
                    not lends_personal or credentials.may_lend(
                        self.connection, principal, target=server["id"]))):
                from .. import access

                try:
                    said = access.missing_words(self.connection, self.project_id,
                                                acting.principal_id,
                                                server["id"] if lends_personal else "")
                except Exception:  # noqa: BLE001 — never a crash instead of the refusal
                    said = ("The delegation this run acts under does not cover Vigil Validator, "
                            "the Operations project and this MCP server: check My account › "
                            f"Agents for me ({access.AGENTS_FOR_ME}).")
                raise SourceAuthError(said)
        else:
            ctx = lineage.current_context()
            if ctx is None or not ctx.is_human_session:
                raise SourceAuthError("Sign in to import the dashboard with your account.")
            principal = credentials.CredentialPrincipal(person_id=ctx.principal.id)
        policy = str(server.get("credential_policy") or "shared")
        if policy not in READ_POLICIES:
            raise SourceAuthError("Set the connector account policy to Each person or Shared.")
        from ...services.mcp_registry import _declared_tier, _personal_read_timeout, tool_policy, tool_tier
        # ONLY REVIEWED READ-ONLY TOOLS: tier 0 and set to run without asking, whichever account
        # carries the call. A per-person read gets the personal-read timeout (explicit, capped);
        # a write tool is refused on every policy.
        if tool_tier(server, tool_name, _declared_tier(server, tool_name)) != 0 or tool_policy(
                server, tool_name, _declared_tier(server, tool_name)) != "allow":
            raise SourceAuthError(f"{tool_name} must be a reviewed read-only tool for Vigil to call it.")
        if policy == "per_user" and _personal_read_timeout(self.settings, server, tool_name) is None:
            raise SourceAuthError(f"{tool_name} must be a read-only tool for Vigil to call it.")
        via = self._via(server, principal, policy)
        said = "failed"
        try:
            outcome = _invoke_mcp_skill(self.connection, self.settings, self.project_id, server,
                                        tool, arguments,
                                        run_id=self.workflow_run or f"import_{uuid4().hex}",
                                        step=0, actor=principal.person_id, caller=role, agent=role,
                                        credential_principal=principal, transient_read=True)
            said = str(outcome.get("status") or "unknown")
        except (ConnectionError, OSError) as exc:      # incl. timeouts: the source is unreachable
            said = "unreachable"
            raise SourceUnreachable(f"{self.name}: {str(exc)[:200]}", source=self.name) from None
        finally:
            # EVERY SHARED READ IS AUDITED, the failed and timed-out ones too, with its outcome.
            if via:
                self._audit_shared(server, tool_name, principal, via, said)
        result = outcome.get("result") or {}
        if result.get("status") == "authentication_required":
            raise SourceReconnectRequired("Reconnect your account to this MCP server: Skills & MCP › "
                                  f"{server.get('name') or 'the server'} › Sign in "
                                  f"({access_link(server['id'])}). Vigil reads through your own "
                                  "account.")
        if outcome.get("status") != "succeeded":
            raise failed_read(tool_name, outcome, self.name)
        output = unwrap_tool_output(result.get("output"))
        import json as _json

        size = len(_json.dumps(output, default=str).encode())
        if size > MAX_READ_BYTES:
            raise SourceBadQuery(f"{tool_name} answered {size:,} bytes, over the "
                                 f"{MAX_READ_BYTES:,} a Vigil read may return; narrow the query.",
                                 source=self.name)
        return output

    def _via(self, server, principal, policy):
        """"shared connection <name>" when this read carries the org's shared sign-in (policy
        shared, or per_user_fallback for a person with no connection of their own); "" when it
        carries the person's own. The person stays who the read is for."""
        if policy == "shared":
            return f"shared connection {server.get('name') or server.get('id')}"
        if policy != "per_user_fallback":
            return ""
        from ...services import connection_credentials as credentials

        try:
            found = credentials.resolve(self.connection, self.project_id, policy=policy,
                                        principal=principal, server_id=str(server.get("id") or ""))
        except Exception:  # noqa: BLE001 — the call itself says why it cannot be made
            return ""
        return (f"shared connection {server.get('name') or server.get('id')}"
                if found.subject_kind == "org" else "")

    def _audit_shared(self, server, tool_name, principal, via, outcome="succeeded"):
        """WHO A SHARED READ WAS FOR: the run's acting person (a scheduled run's task owner),
        recorded with the connection it went through and how the read ended. Written in its own
        transaction, so a read that fails the step (and rolls the step back) stays audited."""
        try:
            from ...services.core import emit_event
            from .. import runlog

            data = {"tool": tool_name, "via": via, "for": principal.person_id,
                    "outcome": outcome, "workflow_run_id": self.workflow_run}
            from sqlalchemy.engine import Engine

            engine = getattr(self.connection, "engine", None)
            if isinstance(engine, Engine):
                with engine.begin() as own:
                    emit_event(own, self.project_id, "vigil.mcp.shared_read",
                               str(principal.person_id or "boss"), "mcp_server",
                               str(server.get("id") or ""), data)
            else:
                emit_event(self.connection, self.project_id, "vigil.mcp.shared_read",
                           str(principal.person_id or "boss"), "mcp_server",
                           str(server.get("id") or ""), data)
            runlog.say(f"read {tool_name} for {principal.person_id or 'the task owner'} via "
                       f"{via} · {outcome}", level="info" if outcome == "succeeded" else "warn")
        except Exception:  # noqa: BLE001 — the audit never fails the read
            pass

    def fetch_dashboard(self, url):
        uid = dashboard_uid_from_url(url) if "/" in url else url
        if not uid or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", uid):
            raise SourceBadQuery("Use a Grafana dashboard URL or UID.")
        return self.profile.dashboard(self._read(self.dashboard_tool, self.profile.dashboard_args(uid)))

    def is_positive_event(self, signal):
        check = getattr(self.profile, "is_positive_event", None)
        return bool(check and check(signal))

    #: At most this many reads (tool calls), and this many profile windows, for ONE signal in one
    #: query_range. A profile whose requests or windows never end (a discovery answer that keeps
    #: asking for more, a window plan without bound) stops here; what was read is kept and the
    #: signal is recorded as capped (``capped``: signal id -> "request cap reached").
    MAX_READS_PER_SIGNAL = 256
    MAX_WINDOWS_PER_SIGNAL = 256

    def query_range(self, signal_query, start, end, step_s, dims=None):
        from .base import merge_chunks

        sq = as_signal_query(signal_query)
        from .. import runlog
        import numpy as np

        log = runlog.current()
        next_update = 0.0
        reads = 0
        self.capped = getattr(self, "capped", None) or {}
        self.capped.pop(sq.id, None)
        budget = {"reads": 0}
        self._budget = budget

        def progress(batch, lo, hi):
            nonlocal next_update, reads
            reads += 1
            now = time.monotonic()
            if log is not None and now >= next_update:
                observed = sum(int(np.isfinite(s.v).sum()) for s in batch)
                unit = "sample" if observed == 1 else "samples"
                log.line(f"{sq.id} · read {reads} · {len(batch)} series · "
                         f"{observed:,} {unit} in this response", window_start=lo, window_end=hi)
                log.flush()
                next_update = now + 30

        windows = getattr(self.profile, "query_windows", None)
        if windows is None:
            return self._query_window(sq, start, end, step_s, dims, progress)
        # Keep each returned grid at its native cadence, including hourly panels.
        parts = {}
        for n, (lo, hi) in enumerate(windows(sq, start, end, step_s), 1):
            if n > self.MAX_WINDOWS_PER_SIGNAL or sq.id in self.capped:
                self.capped[sq.id] = "request cap reached"
                break
            if not start <= lo <= hi <= end:
                raise SourceBadQuery(f"{sq.id}: metric profile returned an invalid query window")
            chunk = self._query_window(sq, lo, hi, step_s, dims, progress)
            for series in chunk:
                parts.setdefault(series.step_s, []).append([series])
        return [s for cadence, chunks in parts.items()
                for s in merge_chunks(chunks, start, end, cadence)]

    def _query_window(self, sq, start, end, step_s, dims, progress):
        from .base import merge_chunks

        parts = []
        cap = int(self.capabilities().max_points_per_query)
        # AN ANSWER OVER THE CAP IS SPLIT, NOT REFUSED (v1.5.3): a panel with many series (10
        # operations x a week at 1 minute = 100,800 points) is read again in halves of its
        # window, as often as needed, while the profile can halve the request.
        # A discovery response can determine which request the profile yields next.
        todo = iter(self.profile.requests(sq, start, end, step_s, dims))
        splits = 0
        budget = getattr(self, "_budget", None) or {"reads": 0}
        while (args := next(todo, None)) is not None:
            if budget["reads"] >= self.MAX_READS_PER_SIGNAL:
                # Past the cap: stop, keep what was read, and say so in coverage.
                self.capped = getattr(self, "capped", None) or {}
                self.capped[sq.id] = "request cap reached"
                break
            budget["reads"] += 1
            output = self._read(self.query_tool, args)
            payload = self.profile.series(output, args)
            items = payload.get("series") if isinstance(payload, dict) else payload
            points = sum(len(s.get("points") or s.get("t") or []) for s in items or []
                         if isinstance(s, dict))
            if points > cap:
                halves = getattr(self.profile, "split_request", lambda a: None)(args)
                if halves and splits < MAX_SPLITS:
                    splits += 1
                    todo = chain(halves, todo)
                    continue
                raise SourceBadQuery(f"{sq.id}: {points:,} points in one answer, over the "
                                     f"{cap:,} a query may return; narrow it or raise the step.",
                                     source=self.name)
            got = parse_series_payload(sq, payload, start, end, step_s,
                                              preserve_native=self.is_positive_event(sq))
            progress(got, start, end)
            parts.append(got)
        # A long range read in chunks is one series per key again.
        if not parts:
            return []
        if len(parts) == 1:
            return parts[0]
        by_cadence = {}
        for batch in parts:
            for item in batch:
                by_cadence.setdefault(item.step_s, []).append([item])
        return [s for cadence, chunks in by_cadence.items()
                for s in merge_chunks(chunks, start, end, cadence)]
