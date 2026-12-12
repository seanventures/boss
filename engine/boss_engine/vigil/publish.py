"""Publishing a Vigil report to Confluence without its text ever entering Postgres (#542 review).

The existing Confluence flow (services.confluence_publish) parks the page's Markdown and a diff
in ``change_consents`` and the decision. A Vigil report is customer data (THE DATA RULE), so the
consent and the decision hold only a REFERENCE: the Vigil run, the report's path in its folder,
the report version and its sha256 (plus where it goes: space, title, page). Then:

- the approver's diff is rendered at view time (:func:`view`), from the store through the
  permission-checked API, against the page as Confluence has it now;
- the write reads the Markdown from the store when the approved change is applied
  (``confluence_publish._publish_one`` calls :func:`resolve_markdown`), checking its sha256;
- once retention deleted the run, the pending consent shows "report expired" and an approval
  can no longer write anything.

Approving, the versioned update and the claim fence are the existing flow's, unchanged.
"""
from __future__ import annotations

import difflib
import hashlib
from typing import Any, Mapping, Optional

from sqlalchemy import text

EXPIRED = "report_expired"


class PublishError(ValueError):
    pass


def _ref_read(connection: Any, app_settings: Any, ref: Mapping[str, Any]) -> tuple[Optional[str],
                                                                                    Optional[str]]:
    """(markdown, None) or (None, why it cannot be read)."""
    from . import runs
    from .store import NotFound, StoreError, join

    row = runs.row(connection, str(ref.get("vigil_run_id") or ""))
    if row is None or row.get("deleted_at") is not None or row.get("status") == "deleted":
        return None, EXPIRED
    try:
        store, prefix = runs.folder_of(app_settings, row)
        data = store.read(join(prefix, str(ref.get("path") or "")))
    except (runs.RunError, NotFound):
        return None, EXPIRED
    except StoreError as error:
        return None, f"the report could not be read: {error}"
    if hashlib.sha256(data).hexdigest() != ref.get("sha256"):
        return None, "the report changed since it was proposed; propose it again"
    return data.decode("utf-8"), None


def resolve_markdown(engine: Any, app_settings: Any, ref: Mapping[str, Any]
                     ) -> tuple[Optional[str], Optional[str]]:
    """For the apply path (no transaction held across HTTP)."""
    with engine.begin() as c:
        return _ref_read(c, app_settings, ref)


def propose(connection: Any, app_settings: Any, *, project_id: str, folder: Any,
             scope: Mapping[str, Any], conf: Mapping[str, Any], version: int,
             actor: str = "vigil") -> dict[str, Any]:
    from ..connectors.tickets.contract import NotFound
    from ..services import change_consent, docs_connections
    from ..services import confluence_publish as cp
    from .store import join

    path = f"report/v{int(version)}.md"
    data = folder.store.read(join(folder.prefix, path))
    markdown = data.decode("utf-8")
    ref = {"vigil_run_id": folder.manifest.run_id, "path": path, "version": int(version),
           "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    task = scope.get("task") or {}
    space = str(conf.get("space") or "").strip()
    title = str(conf.get("title") or f"{task.get('name') or 'Vigil report'}").strip()
    page_id = str(conf.get("page_id") or "").strip()
    parent_id = str(conf.get("parent_id") or "").strip()
    if not (page_id or (space and title)):
        raise PublishError("the task's Confluence output names no space and title, nor a page")
    _row, client = docs_connections.client_for(connection, app_settings, project_id)
    existing = None
    if page_id:
        existing = client.get_page(page_id)
        space = space or existing.space_key
    else:
        try:
            existing = client.find_page(title, space)
        except NotFound:
            existing = None
        if existing is None:
            client.space_id(space)
            if parent_id:
                client.get_page(parent_id, body=False)
    if existing is not None and getattr(existing, "truncated", False):
        raise PublishError("the page is too long to update safely from BOSS; publish a new page")
    if existing is not None and (existing.body_markdown or "").strip() == markdown.strip() \
            and existing.title == title:
        return {"status": "unchanged", "page_id": existing.id, "url": existing.url}
    op = "update" if existing is not None else "create"
    proposed = {"op": op, "space": space, "title": title,
                "page_id": existing.id if existing is not None else "",
                "parent_id": parent_id, "base_version": existing.version if existing else 0,
                "old_title": existing.title if existing else "", "markdown_ref": ref}
    key = f"{space}:{proposed['page_id'] or title}"
    base = f"v{proposed['base_version']}" if existing is not None else ""
    period = scope.get("period") or {}
    from .report import iso

    what = (f"Vigil report v{int(version)} of {task.get('name') or task.get('id')} "
            f"({(iso(period.get('start')) or '')[:10]} to {(iso(period.get('end')) or '')[:10]})")
    question = (f"{'Update' if existing is not None else 'Create'} Confluence page {title!r} in "
                f"space {space} with {what}? The change is shown from the run's report when you "
                "open it; the report itself is never copied here.")
    opened = change_consent.request(
        connection, project_id=project_id, subject_kind=cp.SUBJECT, subject_key=key,
        base_hash=base, proposed=proposed,
        diff=f"(rendered at view time from {path} of run {ref['vigil_run_id']})",
        requested_by=actor, question=question, action=cp.ACTION,
        recommendation={"space": space, "title": title, "op": op,
                        "page_id": proposed["page_id"], "vigil_run_id": ref["vigil_run_id"],
                        "report_path": path, "report_version": int(version),
                        "report_sha256": ref["sha256"]},
        reason="vigil_confluence_publish", risk_tier=1, meta={"vigil": True})
    return {"status": "pending", "operation": op, "space": space, "title": title,
            "decision_id": opened["decision_id"], "consent_id": opened["consent_id"]}


def view(connection: Any, app_settings: Any, consent_id: str, *,
         run_id: Optional[str] = None) -> Optional[dict[str, Any]]:
    """The approver's view of a pending Vigil publish: the unified diff of the page as
    Confluence has it now against the run's report, read from the store at this moment; or
    ``report_expired`` once retention deleted the run."""
    from ..services import change_consent, docs_connections

    r = connection.execute(text(
        "SELECT * FROM change_consents WHERE id = :i AND subject_kind = 'confluence'"),
        {"i": consent_id}).mappings().first()
    if r is None:
        return None
    consent = change_consent._row(r)  # noqa: SLF001
    proposed = consent["proposed"]
    ref = proposed.get("markdown_ref")
    if not isinstance(ref, Mapping) or (run_id is not None and ref.get("vigil_run_id") != run_id):
        return None
    out = {"consent_id": consent_id, "status": consent["status"], "op": proposed.get("op"),
           "space": proposed.get("space"), "title": proposed.get("title"),
           "vigil_run_id": ref.get("vigil_run_id"), "report_path": ref.get("path"),
           "report_version": ref.get("version")}
    markdown, why = _ref_read(connection, app_settings, ref)
    if markdown is None:
        return {**out, "report": EXPIRED if why == EXPIRED else "unreadable", "detail": why,
                "diff": None}
    before = ""
    if proposed.get("op") == "update" and proposed.get("page_id"):
        try:
            _row, client = docs_connections.client_for(connection, app_settings,
                                                       str(r["project_id"]))
            before = client.get_page(str(proposed["page_id"])).body_markdown or ""
        except Exception as error:  # noqa: BLE001 — the report is still shown, said so
            out["page_unreadable"] = str(error)[:200]
    diff = "\n".join(difflib.unified_diff(before.splitlines(), markdown.splitlines(), "current",
                                          str(proposed.get("title") or ""), lineterm="", n=2))
    return {**out, "report": "available", "diff": diff}
