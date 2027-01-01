"""PORTABLE WORKFLOW EXPORT / IMPORT AS TOOLS (G2, services/workflow_io.py).

Thin clients of the same service the console's routes call, so an MCP client (the BOSS MCP
server lists every registry tool) and the chat agent move workflows the one governed way:

* ``export_workflow_document`` — one workflow as a boss-workflow.v1 document: roles by role key,
  secrets only as vault ref names, a checksum of the canonical content.
* ``preview_workflow_import`` — what this install is missing for a document (skills, MCP servers
  and grants, role keys, secrets), before anything is written.
* ``import_workflow_document`` — apply a document. Idempotent: the same document twice is one
  workflow, unchanged. A blocked import writes nothing and answers with the preview.
"""
from __future__ import annotations

import json
from typing import Any

from .registry import Exposure, ToolRegistry


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [],
            "additionalProperties": False}


def _safe(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


_DOCUMENT_ARG = {
    "type": "object",
    "description": "the boss-workflow.v1 document, exactly as exported (its checksum must "
                   "still match)",
}


def register_workflow_io_tools(reg: ToolRegistry) -> None:
    exposure = Exposure(surfaces=("chat", "mcp"), tags=("workflows", "portability"),
                        search_hint="export import workflow portable document boss-workflow "
                                    "move install pack preview missing")

    @reg.tool(
        "export_workflow_document",
        "Export ONE workflow as a portable boss-workflow.v1 document: its spec and custom "
        "steps, the roles it names (by role key), the skills, MCP servers and secrets it needs "
        "(secrets only as vault ref names, never values), and a checksum of the content. The "
        "document imports on another BOSS install.",
        _obj({"workflow_key": {"type": "string",
                               "description": "the workflow to export, by its key"}},
             ["workflow_key"]),
        kind="read", permission="workflow:read", exposure=exposure)
    def export_workflow_document(ctx, *, project_id, actor, args):
        from ..services import workflow_io

        with ctx.begin() as c:
            try:
                document = workflow_io.export_workflow(
                    c, project_id=project_id, workflow_key=str(args["workflow_key"]),
                    actor=actor)
            except workflow_io.WorkflowIOError as error:
                return {"ok": False, "error": str(error)}
        return {"ok": True, "document": _safe(document),
                "note": "Secrets travel as vault ref names only; set each named secret up on "
                        "the target install after importing."}

    @reg.tool(
        "preview_workflow_import",
        "What THIS install is missing for a boss-workflow.v1 document — unknown role keys, "
        "missing skills, missing MCP servers and servers no agent is granted, secrets to "
        "provide — and whether the publish would go through. Writes nothing.",
        _obj({"document": _DOCUMENT_ARG}, ["document"]),
        kind="read", permission="workflow:read", exposure=exposure)
    def preview_workflow_import(ctx, *, project_id, actor, args):
        from ..services import workflow_io

        with ctx.begin() as c:
            try:
                report = workflow_io.preview_import(c, project_id=project_id,
                                                    document=args["document"])
            except workflow_io.WorkflowIOError as error:
                return {"ok": False, "error": str(error)}
        return {"ok": True, "preview": _safe(report)}

    @reg.tool(
        "import_workflow_document",
        "Import a boss-workflow.v1 document into this project, through the same publisher a "
        "console save uses. Idempotent: importing the same document twice yields one workflow, "
        "unchanged. Refused — writing nothing — when the document was edited (checksum) or the "
        "install is missing what it needs; run preview_workflow_import first.",
        _obj({"document": _DOCUMENT_ARG}, ["document"]),
        kind="write",
        # Undoable: it creates or re-publishes one product workflow, which the library's own
        # delete / retire takes back; it never touches BOSS's own (system) workflows.
        reversibility="safe", permission="workflow:publish", exposure=exposure)
    def import_workflow_document(ctx, *, project_id, actor, args):
        from ..services import workflow_io

        with ctx.begin() as c:
            try:
                result = workflow_io.import_workflow(c, project_id=project_id,
                                                     document=args["document"], actor=actor)
            except workflow_io.WorkflowIOBlocked as blocked:
                return {"ok": False, "error": str(blocked), "preview": _safe(blocked.preview)}
            except workflow_io.WorkflowIOError as error:
                return {"ok": False, "error": str(error)}
        return {"ok": True, **_safe(result)}
