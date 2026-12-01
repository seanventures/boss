"""THE ACCEPTANCE AND FINDINGS-LEDGER TOOLS (BOSSAPP-1226 AA-K; LLD §8).

Thin clients of services/acceptance/console.py, the same functions the console's routes call
(one agent path): read a run's acceptance verdict, list the project's findings ledger, and — for a
person, through an agent that offers the button — waive a finding with a reason or file its ticket.

A waiver is a person's word: the tool is `destroys_work` (never pressed by a model on its own) and
refuses any caller that is not a signed-in person, exactly like PATCH /v1/findings/{id}.
"""
from __future__ import annotations

from typing import Any, Optional

from .registry import Exposure, ToolRegistry

ACCEPTANCE_TOOLS: tuple[str, ...] = ("get_acceptance", "list_findings", "waive_finding",
                                     "file_finding")


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [],
            "additionalProperties": False}


def _safe(value: Any) -> Any:
    import json

    return json.loads(json.dumps(value, default=str))


def _person(actor: Any) -> Optional[str]:
    """The signed-in person making this call, or None (an agent, a service, a run token)."""
    from .registry import CURRENT_TOOL_AUTH

    auth = CURRENT_TOOL_AUTH.get()
    if auth is None:
        a = str(actor or "")
        return a if a.startswith(("usr_", "person:")) else None
    principal = getattr(auth, "principal", None)
    kind = str(getattr(getattr(principal, "kind", None), "value", "") or "")
    if kind != "user" or getattr(auth, "run_token", None) is not None:
        return None
    return str(getattr(principal, "id", "") or "") or None


def register_acceptance_tools(reg: ToolRegistry) -> None:
    exposure = Exposure(surfaces=("chat", "agent_step", "mcp"), tags=("acceptance", "findings"),
                        search_hint="acceptance verdict must-haves findings ledger gaps tickets "
                                    "waive file")

    @reg.tool(
        "get_acceptance",
        "A workflow run's acceptance check, verdict first: met / partial / missing / needs a "
        "person per must-have with its evidence and ticket, the commands the Acceptance Agent ran "
        "(ids E1.. with exit codes), the check's flow (contract → ran → verdict → tickets → "
        "follow-up) and the lineage's open findings. Never says accepted while a gap is open.",
        _obj({"run_id": {"type": "string", "description": "the workflow run (wfr_…)"}},
             ["run_id"]),
        kind="read", permission="workflow_run:read", exposure=exposure)
    def get_acceptance(ctx, *, project_id, actor, args):
        from ..services.acceptance import console

        with ctx.begin() as c:
            try:
                return _safe(console.run_view(c, project_id, str(args["run_id"])))
            except LookupError as exc:
                return {"ok": False, "error": str(exc)}

    @reg.tool(
        "list_findings",
        "The project's findings ledger: every acceptance gap and reviewer finding, deduplicated, "
        "with who found it, how often, its ticket and status. Filter by status (live | open | "
        "in_followup | fixed | waived | merged | all), minimum severity (nit | minor | major | "
        "blocker), pull request URL, kind, finder stage or text (or a key like F-3).",
        _obj({
            "status": {"type": "string", "enum": ["live", "open", "in_followup", "fixed",
                                                  "waived", "merged", "all"]},
            "severity": {"type": "string", "enum": ["nit", "minor", "major", "blocker"]},
            "pr": {"type": "string"}, "kind": {"type": "string"},
            "finder": {"type": "string"}, "q": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        }),
        kind="read", permission="work_item:read", exposure=exposure)
    def list_findings(ctx, *, project_id, actor, args):
        from ..services.acceptance import console

        with ctx.begin() as c:
            return _safe(console.list_findings(
                c, project_id, status=str(args.get("status") or "live"),
                severity=args.get("severity") or "minor", pr=args.get("pr") or None,
                kind=args.get("kind") or None, finder=args.get("finder") or None,
                q=args.get("q") or None, limit=int(args.get("limit") or 50)))

    @reg.tool(
        "waive_finding",
        "Close one finding by a PERSON's decision: waived (accepted as is) or wont_fix, with the "
        "reason recorded on the row, its ticket and the audit log. Only a signed-in person may "
        "waive; offer it as a button, never press it on your own. Takes the id or the key (F-3).",
        _obj({
            "finding_id": {"type": "string", "description": "fnd_… or the key F-3"},
            "reason": {"type": "string", "description": "why — recorded on the finding"},
            "status": {"type": "string", "enum": ["waived", "wont_fix"]},
        }, ["finding_id", "reason"]),
        kind="write", reversibility="destroys_work", permission="work_item:manage",
        exposure=exposure)
    def waive_finding(ctx, *, project_id, actor, args):
        from ..services.acceptance import console

        person = _person(actor)
        if person is None:
            return {"ok": False, "error": "Only a signed-in person waives a finding."}
        if not str(args.get("reason") or "").strip():
            return {"ok": False, "error": "A waiver needs a reason."}
        with ctx.begin() as c:
            try:
                return _safe(console.waive(c, str(args["finding_id"]), actor=person,
                                           reason=str(args["reason"]),
                                           to=str(args.get("status") or "waived"),
                                           project_id=project_id))
            except (LookupError, ValueError, PermissionError) as exc:
                return {"ok": False, "error": str(exc)}

    @reg.tool(
        "file_finding",
        "File one open finding's ticket now in the project's ticket system (the PR, run and "
        "source ticket at the top; the requirement verbatim; how to prove it fixed). With no "
        "ticket system connected it stays a BOSS work item. Takes the id or the key (F-3).",
        _obj({"finding_id": {"type": "string", "description": "fnd_… or the key F-3"}},
             ["finding_id"]),
        kind="write", reversibility="safe", permission="work_tracker:write", exposure=exposure)
    def file_finding(ctx, *, project_id, actor, args):
        from ..services.acceptance import console

        with ctx.begin() as c:
            try:
                return _safe(console.file_one(c, ctx.settings, str(args["finding_id"]),
                                              actor=str(actor or "mcp"), project_id=project_id))
            except (LookupError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}
