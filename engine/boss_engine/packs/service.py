"""Solution Pack installs: install, upgrade, uninstall, status — one row per (project, pack)
in `solution_pack_installs`, every operation audited through the event log (services/core
emit_event), the same trail every other install flow writes.

Rules:
  install     validates the manifest, verifies its integrity (tampered packs are refused),
              validates the overlay against the pack's overlay_schema, refuses a double
              install, and records the sealed manifest + overlay + checksum
  upgrade     3-way merges (base version's manifest, new version's manifest, the customer's
              overlay); every conflict is kept on the row and in the audit event — reported,
              never silently dropped
  ops         install and upgrade load the pack's ops section (packs/ops.py: SLOs, metrics,
              dashboards, alert rules, Vigil tasks); uninstall removes it, whatever the retention
  uninstall   takes a retention choice: 'keep' keeps the row (status uninstalled) and the
              project's data; 'purge' deletes the install row — the audit event stays either way
"""
from __future__ import annotations

import json
from typing import Any, Optional
from uuid import uuid4

from sqlalchemy import text

from .integrity import verify
from .overlay import require_valid_overlay, three_way_merge
from .validator import require_valid

RETENTION_CHOICES = ("keep", "purge")


class PackAlreadyInstalledError(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class PackNotInstalledError(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _row_to_dict(row: Any) -> dict[str, Any]:
    out = dict(row)
    for key in ("manifest", "overlay", "conflicts"):
        if isinstance(out.get(key), str):
            out[key] = json.loads(out[key])
    for key in ("installed_at", "updated_at"):
        if out.get(key) is not None:
            out[key] = out[key].isoformat()
    return out


def _load(connection: Any, project_id: str, pack_id: str) -> Optional[dict[str, Any]]:
    row = connection.execute(text(
        "SELECT id, project_id, pack_id, pack_version, manifest, overlay, checksum, "
        "       status, conflicts, installed_by, installed_at, updated_at "
        "FROM solution_pack_installs WHERE project_id = :p AND pack_id = :k"),
        {"p": project_id, "k": pack_id}).mappings().first()
    return _row_to_dict(row) if row else None


def _audit(connection: Any, project_id: str, event_type: str, actor: str,
           pack_id: str, data: dict[str, Any]) -> None:
    """Audit through the event log. Callers pass values READ BACK FROM THE DATABASE (the stored
    row), never the request's own strings: the event fan-out reaches log lines and connectors
    across the engine, and audit rows should say what was stored, not what was claimed."""
    from ..services.core import emit_event

    emit_event(connection, project_id, event_type, actor, "solution_pack", pack_id, data)


def _dashboards_dir() -> str:
    try:
        from ..config import get_settings

        return str(getattr(get_settings(), "monitoring_dashboards_dir", "") or "")
    except Exception:  # noqa: BLE001 - no settings (a bare unit test): no files to remove
        return ""


def _load_ops(connection: Any, stored: dict[str, Any], actor: str) -> None:
    """Load the pack's ops section (Phase 5, docs/packs/OPS.md) from the STORED manifest."""
    from . import ops as pack_ops

    pack_ops.load(connection, stored["project_id"], stored["manifest"], actor=actor)


def list_installs(connection: Any, project_id: str) -> list[dict[str, Any]]:
    rows = connection.execute(text(
        "SELECT id, project_id, pack_id, pack_version, checksum, status, conflicts, "
        "       installed_by, installed_at, updated_at "
        "FROM solution_pack_installs WHERE project_id = :p ORDER BY pack_id"),
        {"p": project_id}).mappings().all()
    return [_row_to_dict(row) for row in rows]


def get_status(connection: Any, project_id: str, pack_id: str) -> dict[str, Any]:
    """The install's row plus the configuration the project effectively runs on."""
    from .overlay import effective_config

    row = _load(connection, project_id, pack_id)
    if row is None:
        raise PackNotInstalledError(
            f"Solution Pack '{pack_id}' is not installed in project '{project_id}'")
    row["effective_config"] = effective_config(row["manifest"], row["overlay"])
    return row


def install(connection: Any, project_id: str, manifest: dict[str, Any], *,
            overlay: Optional[dict[str, Any]] = None, actor: str,
            verify_key: Optional[str] = None) -> dict[str, Any]:
    require_valid(manifest)
    verify(manifest, verify_key=verify_key)
    overlay = require_valid_overlay(overlay or {}, manifest)
    pack_id = manifest["pack"]["id"]
    existing = _load(connection, project_id, pack_id)
    if existing is not None and existing["status"] != "uninstalled":
        raise PackAlreadyInstalledError(
            f"Solution Pack '{pack_id}' is already installed in project '{project_id}' "
            f"(version {existing['pack_version']}); upgrade it instead")
    params = {
        "id": existing["id"] if existing else f"spk_{uuid4().hex[:16]}",
        "p": project_id, "k": pack_id, "v": manifest["pack"]["version"],
        "m": json.dumps(manifest), "o": json.dumps(overlay),
        "c": manifest["integrity"]["checksum"], "a": actor,
    }
    if existing:  # a 'keep' uninstall left the row: reinstalling revives it
        connection.execute(text(
            "UPDATE solution_pack_installs SET pack_version = :v, manifest = CAST(:m AS jsonb), "
            "overlay = CAST(:o AS jsonb), checksum = :c, status = 'installed', "
            "conflicts = '[]'::jsonb, installed_by = :a, updated_at = now() "
            "WHERE id = :id"), params)
    else:
        connection.execute(text(
            "INSERT INTO solution_pack_installs (id, project_id, pack_id, pack_version, "
            "manifest, overlay, checksum, status, conflicts, installed_by) VALUES "
            "(:id, :p, :k, :v, CAST(:m AS jsonb), CAST(:o AS jsonb), :c, 'installed', "
            "'[]'::jsonb, :a)"), params)
    stored = _load(connection, project_id, pack_id)  # the audit says what was STORED
    _load_ops(connection, stored, actor)
    _audit(connection, stored["project_id"], "solution_pack.installed", actor,
           stored["pack_id"],
           {"pack_id": stored["pack_id"], "version": stored["pack_version"],
            "checksum": stored["checksum"], "overlay_sections": sorted(stored["overlay"])})
    return get_status(connection, project_id, pack_id)


def upgrade(connection: Any, project_id: str, pack_id: str, new_manifest: dict[str, Any], *,
            overlay: Optional[dict[str, Any]] = None, actor: str,
            verify_key: Optional[str] = None) -> dict[str, Any]:
    """Upgrade to `new_manifest`, 3-way merging the customer's overlay (the one given, or the
    stored one) against the installed base version. Conflicts land on the row, in the audit
    event and in the response — reported, never silently dropped."""
    row = _load(connection, project_id, pack_id)
    if row is None or row["status"] == "uninstalled":
        raise PackNotInstalledError(
            f"Solution Pack '{pack_id}' is not installed in project '{project_id}'; "
            f"install it first")
    require_valid(new_manifest)
    verify(new_manifest, verify_key=verify_key)
    if new_manifest["pack"]["id"] != pack_id:
        raise PackNotInstalledError(
            f"the manifest is for pack '{new_manifest['pack']['id']}', "
            f"not the installed '{pack_id}'")
    customer_overlay = overlay if overlay is not None else row["overlay"]
    merged_overlay, conflicts = three_way_merge(row["manifest"], new_manifest, customer_overlay)
    connection.execute(text(
        "UPDATE solution_pack_installs SET pack_version = :v, manifest = CAST(:m AS jsonb), "
        "overlay = CAST(:o AS jsonb), checksum = :c, conflicts = CAST(:cf AS jsonb), "
        "status = 'installed', updated_at = now() WHERE id = :id"),
        {"id": row["id"], "v": new_manifest["pack"]["version"],
         "m": json.dumps(new_manifest), "o": json.dumps(merged_overlay),
         "c": new_manifest["integrity"]["checksum"], "cf": json.dumps(conflicts)})
    stored = _load(connection, project_id, pack_id)  # the audit says what was STORED
    _load_ops(connection, stored, actor)
    _audit(connection, stored["project_id"], "solution_pack.upgraded", actor,
           stored["pack_id"],
           {"pack_id": stored["pack_id"], "from_version": row["pack_version"],
            "to_version": stored["pack_version"], "checksum": stored["checksum"],
            "conflicts": stored["conflicts"]})
    return get_status(connection, project_id, pack_id)


def uninstall(connection: Any, project_id: str, pack_id: str, *, retention: str,
              actor: str) -> dict[str, Any]:
    if retention not in RETENTION_CHOICES:
        raise ValueError(f"retention must be one of {', '.join(RETENTION_CHOICES)} "
                         f"(got {retention!r})")
    row = _load(connection, project_id, pack_id)
    if row is None or row["status"] == "uninstalled":
        raise PackNotInstalledError(
            f"Solution Pack '{pack_id}' is not installed in project '{project_id}'")
    retention = "purge" if retention == "purge" else "keep"  # one of two constants from here
    # The ops content goes either way: a kept install's DATA stays, but nothing keeps watching
    # or alerting on an app the pack no longer runs (docs/packs/OPS.md).
    from . import ops as pack_ops

    pack_ops.unload(connection, row["project_id"], row["pack_id"], actor=actor,
                    dashboards_dir=_dashboards_dir())
    if retention == "purge":
        connection.execute(text("DELETE FROM solution_pack_installs WHERE id = :id"),
                           {"id": row["id"]})
    else:
        connection.execute(text(
            "UPDATE solution_pack_installs SET status = 'uninstalled', updated_at = now() "
            "WHERE id = :id"), {"id": row["id"]})
    _audit(connection, row["project_id"], "solution_pack.uninstalled", actor, row["pack_id"],
           {"pack_id": row["pack_id"], "version": row["pack_version"],
            "retention": retention})
    return {"pack_id": row["pack_id"], "version": row["pack_version"],
            "retention": retention,
            "status": "purged" if retention == "purge" else "uninstalled"}


def audit_refusal(connection: Any, project_id: str, actor: str, *, operation: str,
                  reason_code: str) -> None:
    """A refused operation is audited too (it wrote nothing, so the caller writes this in a
    fresh transaction). The event carries a stable reason CODE, never the refusal's free text:
    the full human reason goes back to the caller in the HTTP answer, and the event fan-out
    (logs, connectors) never carries text an outsider wrote. The project id is the stored one."""
    stored_project = connection.execute(text("SELECT id FROM projects WHERE id = :p"),
                                        {"p": project_id}).scalar()
    if stored_project is None:
        return
    _audit(connection, stored_project, "solution_pack.refused", actor, "manifest",
           {"operation": operation, "reason_code": reason_code})
