"""/v1/solution-packs: the Solution Pack (G1) install surface (docs/packs/FORMAT.md).

    GET  /v1/solution-packs?project_id=                 the project's installed packs
    POST /v1/solution-packs/inspect                     {project_id, manifest_yaml}: validate +
                                                        integrity-check a pack without installing
                                                        (a dry run; it writes nothing)
    POST /v1/solution-packs/install                     {project_id, manifest_yaml, overlay?}
    POST /v1/solution-packs/{pack_id}/upgrade           {project_id, manifest_yaml, overlay?}:
                                                        3-way overlay merge; conflicts REPORTED
    POST /v1/solution-packs/{pack_id}/uninstall         {project_id, retention: keep|purge}
    GET  /v1/solution-packs/{pack_id}/status?project_id=

`/v1/packs` is the role/spec-pack surface (services/specpack.py); Solution Packs are the whole
installable bundle, so they mount beside it, not under it. Writes are declared pack:install
(owner/admin only, IDENTITY_PERMISSIONS: critical, step-up); reads pack:read. Every operation,
refusals included, is audited through the event log (boss_engine.packs.service).

A pack signature is verified when the install configures BOSS_PACK_VERIFY_KEY; the key is only
compared, never logged, never echoed.
"""
from __future__ import annotations

import os
from typing import Any, Literal, Optional

import yaml
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from boss_engine.identity import P, Scope, permit

router = APIRouter(tags=["solution-packs"])


class InspectBody(BaseModel):
    project_id: str
    manifest_yaml: str


class InstallBody(BaseModel):
    project_id: str
    manifest_yaml: str
    overlay: Optional[dict[str, Any]] = None


class UpgradeBody(BaseModel):
    project_id: str
    manifest_yaml: str
    overlay: Optional[dict[str, Any]] = None


class UninstallBody(BaseModel):
    project_id: str
    retention: Literal["keep", "purge"]


def _engine() -> Any:
    from boss_engine.db import get_engine

    return get_engine()


def _refuse(status: int, error: str, detail: Any = None) -> JSONResponse:
    body: dict[str, Any] = {"error": error}
    if detail is not None:
        body["detail"] = detail
    return JSONResponse(body, status_code=status)


def _actor(request: Request) -> str:
    try:
        from apps.api.app import identity_guard

        ctx = identity_guard.request_auth(request)
    except Exception:  # noqa: BLE001 — a bare test app has no identity middleware
        ctx = None
    return ctx.principal.id if ctx is not None else "operator"


def _verify_key() -> Optional[str]:
    return os.environ.get("BOSS_PACK_VERIFY_KEY") or None


def _project_exists(connection: Any, project_id: str) -> bool:
    from sqlalchemy import text

    return connection.execute(text("SELECT 1 FROM projects WHERE id = :p"),
                              {"p": project_id}).first() is not None


def _pack_id_of(manifest_yaml: str) -> str:
    """Best-effort pack id for the refusal audit; never raises."""
    try:
        payload = yaml.safe_load(manifest_yaml)
        return str((payload or {}).get("pack", {}).get("id") or "unknown")
    except Exception:  # noqa: BLE001 — unparseable YAML is exactly a refusal case
        return "unknown"


def _audit_refusal(project_id: str, actor: str, pack_id: str, operation: str,
                   reason: str) -> None:
    """Refusals are audited in their own transaction (the refused operation wrote nothing)."""
    from boss_engine.db import begin
    from boss_engine.packs import service as packs_service

    try:
        with begin(_engine()) as connection:
            if _project_exists(connection, project_id):
                packs_service.audit_refusal(connection, project_id, actor, pack_id,
                                            operation, reason)
    except Exception:  # noqa: BLE001 — the refusal answer must still reach the caller
        pass


def _refused(operation: str, project_id: str, actor: str, pack_id: str,
             error: Exception) -> JSONResponse:
    from boss_engine.packs import (
        OverlayError,
        PackAlreadyInstalledError,
        PackIntegrityError,
        PackNotInstalledError,
        PackValidationError,
    )

    _audit_refusal(project_id, actor, pack_id, operation, str(error))
    if isinstance(error, PackValidationError):
        return _refuse(422, "pack_invalid", error.errors)
    if isinstance(error, OverlayError):
        return _refuse(422, "overlay_invalid", error.errors)
    if isinstance(error, PackIntegrityError):
        return _refuse(422, "pack_integrity_refused", str(error))
    if isinstance(error, PackAlreadyInstalledError):
        return _refuse(409, "pack_already_installed", str(error))
    if isinstance(error, PackNotInstalledError):
        return _refuse(404, "pack_not_installed", str(error))
    return _refuse(422, "pack_refused", str(error))


@router.get("/v1/solution-packs")
@permit(P.PACK_READ, scope=Scope.project(query="project_id"))
def list_solution_packs(project_id: str) -> Any:
    from boss_engine.db import begin
    from boss_engine.packs import list_installs

    with begin(_engine()) as connection:
        if not _project_exists(connection, project_id):
            return _refuse(404, "project_not_found")
        return {"project_id": project_id, "items": list_installs(connection, project_id)}


@router.post("/v1/solution-packs/inspect")
@permit(P.PACK_READ, scope=Scope.project(body="project_id"), readonly_post=True)
def inspect_solution_pack(body: InspectBody) -> Any:
    """Validate a manifest and check its integrity without installing: a dry run."""
    from boss_engine.packs import (
        PackIntegrityError,
        PackValidationError,
        load_manifest_yaml,
        validate_manifest,
        verify,
    )

    try:
        manifest = load_manifest_yaml(body.manifest_yaml)
    except PackValidationError as error:
        return {"valid": False, "errors": error.errors, "integrity": "not_checked"}
    errors = validate_manifest(manifest)
    integrity = "ok"
    try:
        verify(manifest, verify_key=_verify_key())
    except PackIntegrityError as error:
        integrity = str(error)
    summary = {}
    if not errors:
        summary = {
            "pack_id": manifest["pack"]["id"],
            "version": manifest["pack"]["version"],
            "name": manifest["pack"]["name"],
            "workflows": [w["id"] for w in manifest["workflows"]],
            "roles": [r["key"] for r in manifest["agents"]["roles"]],
            "connectors": [c["key"] for c in manifest["integrations"]["connectors"]],
            "overlay_sections": sorted(manifest["overlay_schema"]),
        }
    return {"valid": not errors and integrity == "ok", "errors": errors,
            "integrity": integrity, "summary": summary}


@router.post("/v1/solution-packs/install", status_code=201)
@permit(P.PACK_INSTALL, scope=Scope.project(body="project_id"))
def install_solution_pack(request: Request, body: InstallBody) -> Any:
    from boss_engine.db import begin
    from boss_engine.packs import (
        OverlayError,
        PackAlreadyInstalledError,
        PackIntegrityError,
        PackValidationError,
        install,
        load_manifest_yaml,
    )

    actor = _actor(request)
    pack_id = _pack_id_of(body.manifest_yaml)
    try:
        manifest = load_manifest_yaml(body.manifest_yaml)
        with begin(_engine()) as connection:
            if not _project_exists(connection, body.project_id):
                return _refuse(404, "project_not_found")
            return install(connection, body.project_id, manifest,
                           overlay=body.overlay, actor=actor, verify_key=_verify_key())
    except (PackValidationError, OverlayError, PackIntegrityError,
            PackAlreadyInstalledError) as error:
        return _refused("install", body.project_id, actor, pack_id, error)


@router.post("/v1/solution-packs/{pack_id}/upgrade")
@permit(P.PACK_INSTALL, scope=Scope.project(body="project_id"))
def upgrade_solution_pack(pack_id: str, request: Request, body: UpgradeBody) -> Any:
    from boss_engine.db import begin
    from boss_engine.packs import (
        OverlayError,
        PackIntegrityError,
        PackNotInstalledError,
        load_manifest_yaml,
        upgrade,
    )
    from boss_engine.packs.validator import PackValidationError

    actor = _actor(request)
    try:
        manifest = load_manifest_yaml(body.manifest_yaml)
        with begin(_engine()) as connection:
            if not _project_exists(connection, body.project_id):
                return _refuse(404, "project_not_found")
            return upgrade(connection, body.project_id, pack_id, manifest,
                           overlay=body.overlay, actor=actor, verify_key=_verify_key())
    except (PackValidationError, OverlayError, PackIntegrityError,
            PackNotInstalledError) as error:
        return _refused("upgrade", body.project_id, actor, pack_id, error)


@router.post("/v1/solution-packs/{pack_id}/uninstall")
@permit(P.PACK_INSTALL, scope=Scope.project(body="project_id"))
def uninstall_solution_pack(pack_id: str, request: Request, body: UninstallBody) -> Any:
    from boss_engine.db import begin
    from boss_engine.packs import PackNotInstalledError, uninstall

    actor = _actor(request)
    try:
        with begin(_engine()) as connection:
            if not _project_exists(connection, body.project_id):
                return _refuse(404, "project_not_found")
            return uninstall(connection, body.project_id, pack_id,
                             retention=body.retention, actor=actor)
    except (PackNotInstalledError, ValueError) as error:
        return _refused("uninstall", body.project_id, actor, pack_id, error)


@router.get("/v1/solution-packs/{pack_id}/status")
@permit(P.PACK_READ, scope=Scope.project(query="project_id"))
def solution_pack_status(pack_id: str, project_id: str) -> Any:
    from boss_engine.db import begin
    from boss_engine.packs import PackNotInstalledError, get_status

    try:
        with begin(_engine()) as connection:
            if not _project_exists(connection, project_id):
                return _refuse(404, "project_not_found")
            return get_status(connection, project_id, pack_id)
    except PackNotInstalledError as error:
        return _refuse(404, "pack_not_installed", str(error))
