"""Curated Agency Department Crew Bundles & One-Click Install Service (BOSSAPP-1548).

Builds flagship multi-agent Department Crew Bundles strictly on top of the
rebuilt BOSSAPP-1543 Agency Agent templates (`packages/specpack/agents/agency/`)
and progressive-disclosure `SKILL.md` playbooks (`packages/specpack/skills/agency/`).

Every bundle ships:
- Referentially verified Agency agent templates and `SKILL.md` playbooks.
- A canonical multi-agent handoff workflow validated by
  ``boss_engine.services.workflows.normalise_workflow_spec``.
- Deterministic governance defaults (budget cap, human approval gates,
  non-destructive default).
- 100% idempotent one-click installation guarded by a canonical ``Receipt``
  (`dedupe_key = "crew-install:<project_id>:<bundle_id>:<version>"`) and
  structured audit event (`agency_crew.installed`).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

import yaml
from sqlalchemy import text
from sqlalchemy.engine import Connection

from ..config import Settings, get_settings
from .agent_studio import AgentStudioService
from .core import emit_event
from .receipts import ReceiptService
from . import workflows as workflow_service

CREW_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,80}$")
CREW_INSTALL_EFFECT_KIND = "agency_crew.install"
CREW_INSTALLED_EVENT = "agency_crew.installed"


class CrewBundleNotFoundError(ValueError):
    """Raised when a requested Agency Department Crew Bundle does not exist."""


class CrewBundleValidationError(ValueError):
    """Raised when one or more crew bundle manifests fail integrity validation."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors) if self.errors else "Invalid crew bundle.")


def crews_root(settings: Optional[Settings] = None) -> Path:
    resolved = settings or get_settings()
    return Path(resolved.specpack_root) / "crews"


def _load_raw_bundle(path: Path) -> dict[str, Any]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise CrewBundleValidationError([f"{path.name}: bundle manifest must be a YAML mapping."])
    return raw


def _bundle_paths(settings: Optional[Settings] = None) -> list[Path]:
    root = crews_root(settings)
    if not root.is_dir():
        return []
    return sorted(root.glob("*.yaml"))


def _workflow_steps_summary(handoff_workflow: dict[str, Any]) -> list[dict[str, Any]]:
    spec = handoff_workflow.get("spec") if isinstance(handoff_workflow, dict) else {}
    raw_steps = spec.get("steps") if isinstance(spec, dict) else []
    summary: list[dict[str, Any]] = []
    if not isinstance(raw_steps, list):
        return summary
    for step in raw_steps:
        if not isinstance(step, dict):
            continue
        summary.append(
            {
                "id": str(step.get("id") or ""),
                "title": str(step.get("title") or step.get("id") or ""),
                "kind": str(step.get("kind") or ""),
                "captain": str(step.get("captain") or ""),
                "is_gate": str(step.get("kind") or "").lower() == "decision",
                "next": list(step.get("next") or []),
            }
        )
    return summary


def _collect_skill_slugs(bundle: dict[str, Any]) -> list[str]:
    seen: list[str] = []
    for member in bundle.get("members") or []:
        if not isinstance(member, dict):
            continue
        for slug in member.get("playbook_skills") or []:
            clean = str(slug or "").strip()
            if clean and clean not in seen:
                seen.append(clean)
    for slug in bundle.get("strategy_playbooks") or []:
        clean = str(slug or "").strip()
        if clean and clean not in seen:
            seen.append(clean)
    return seen


def _validate_single_bundle(
    bundle: dict[str, Any],
    *,
    source_name: str,
    expected_stem: Optional[str],
    studio: AgentStudioService,
) -> tuple[list[str], list[str], list[str]]:
    """Validate one crew bundle manifest against real specpack files and workflow rules.

    Returns ``(errors, checked_templates, checked_skills)``.
    """
    errors: list[str] = []
    checked_templates: list[str] = []
    checked_skills: list[str] = []

    bundle_id = str(bundle.get("id") or "").strip()
    if not bundle_id or not CREW_ID_RE.fullmatch(bundle_id):
        errors.append(f"{source_name}: invalid or missing id '{bundle_id}'.")
    elif expected_stem and bundle_id != expected_stem:
        errors.append(f"{source_name}: id '{bundle_id}' does not match filename '{expected_stem}'.")

    for req_field in ("version", "name", "division", "tagline"):
        if not str(bundle.get(req_field) or "").strip():
            errors.append(f"{source_name}: missing required field '{req_field}'.")

    setup_seconds = bundle.get("estimated_setup_seconds")
    if not isinstance(setup_seconds, int) or isinstance(setup_seconds, bool) or setup_seconds <= 0:
        errors.append(f"{source_name}: estimated_setup_seconds must be a positive integer.")

    members = bundle.get("members")
    member_roles: set[str] = set()
    if not isinstance(members, list) or not members:
        errors.append(f"{source_name}: members must be a non-empty list.")
    else:
        seen_templates: set[str] = set()
        for idx, member in enumerate(members):
            if not isinstance(member, dict):
                errors.append(f"{source_name}: member[{idx}] must be a mapping.")
                continue
            template_id = str(member.get("template_id") or "").strip()
            role_key = str(member.get("role_key") or "").strip()
            if not template_id:
                errors.append(f"{source_name}: member[{idx}] missing template_id.")
                continue
            if template_id in seen_templates:
                errors.append(f"{source_name}: duplicate member template_id '{template_id}'.")
            seen_templates.add(template_id)

            template_path = studio._find_template_path(template_id)
            if template_path is None:
                errors.append(
                    f"{source_name}: member template_id '{template_id}' not found in specpack."
                )
            else:
                checked_templates.append(template_id)
                template_payload = yaml.safe_load(template_path.read_text(encoding="utf-8")) or {}
                template_role = str((template_payload.get("version") or {}).get("role_key") or "").strip()
                if role_key and template_role and role_key != template_role:
                    errors.append(
                        f"{source_name}: member '{template_id}' role_key '{role_key}' "
                        f"does not match template role_key '{template_role}'."
                    )
                effective_role = role_key or template_role
                if effective_role:
                    member_roles.add(effective_role)

            playbooks = member.get("playbook_skills")
            if not isinstance(playbooks, list) or not playbooks:
                errors.append(f"{source_name}: member '{template_id}' must declare playbook_skills.")
            else:
                for slug in playbooks:
                    clean_slug = str(slug or "").strip()
                    if not clean_slug or studio.get_agency_skill(clean_slug) is None:
                        errors.append(
                            f"{source_name}: member '{template_id}' references missing skill '{clean_slug}'."
                        )
                    else:
                        checked_skills.append(clean_slug)

            responsibilities = member.get("responsibilities")
            if not isinstance(responsibilities, list) or not responsibilities:
                errors.append(
                    f"{source_name}: member '{template_id}' must declare responsibilities."
                )

    for strategy_slug in bundle.get("strategy_playbooks") or []:
        clean_slug = str(strategy_slug or "").strip()
        if not clean_slug or studio.get_agency_skill(clean_slug) is None:
            errors.append(
                f"{source_name}: strategy_playbooks references missing skill '{clean_slug}'."
            )
        else:
            checked_skills.append(clean_slug)

    handoff = bundle.get("handoff_workflow")
    decision_step_ids: set[str] = set()
    if not isinstance(handoff, dict):
        errors.append(f"{source_name}: handoff_workflow must be a mapping.")
    else:
        for wf_field in ("workflow_key", "name", "description", "derived_from_strategy"):
            if not str(handoff.get(wf_field) or "").strip():
                errors.append(f"{source_name}: handoff_workflow missing '{wf_field}'.")
        derived = str(handoff.get("derived_from_strategy") or "").strip()
        if derived and studio.get_agency_skill(derived) is None:
            errors.append(
                f"{source_name}: handoff_workflow.derived_from_strategy '{derived}' not found."
            )
        elif derived:
            checked_skills.append(derived)

        spec = handoff.get("spec")
        if not isinstance(spec, dict):
            errors.append(f"{source_name}: handoff_workflow.spec must be a mapping.")
        else:
            normalized, problems = workflow_service.normalise_workflow_spec(
                spec,
                roster=sorted(member_roles) if member_roles else None,
                check_agents=bool(member_roles),
                require_gate_question=True,
            )
            for item in problems:
                errors.append(
                    f"{source_name}: handoff_workflow.spec invalid "
                    f"(step={item.get('step_id')}, field={item.get('field')}): {item.get('detail')}"
                )
            for step in normalized.get("steps") or []:
                if isinstance(step, dict) and step.get("kind") == "decision":
                    decision_step_ids.add(str(step.get("id") or ""))

    gov = bundle.get("governance_defaults")
    if not isinstance(gov, dict):
        errors.append(f"{source_name}: governance_defaults must be a mapping.")
    else:
        cap = gov.get("budget_cap_cents")
        if not isinstance(cap, int) or isinstance(cap, bool) or cap <= 0:
            errors.append(f"{source_name}: governance_defaults.budget_cap_cents must be > 0.")
        if gov.get("non_destructive_default") is not True:
            errors.append(f"{source_name}: governance_defaults.non_destructive_default must be true.")
        gates = gov.get("approval_gates")
        if not isinstance(gates, list) or not gates:
            errors.append(f"{source_name}: governance_defaults.approval_gates must list at least one gate.")
        else:
            for gate_id in gates:
                if str(gate_id) not in decision_step_ids:
                    errors.append(
                        f"{source_name}: approval gate '{gate_id}' is not a decision step in handoff_workflow."
                    )

    return errors, checked_templates, checked_skills


def validate_crew_bundles(
    settings: Optional[Settings] = None,
    *,
    raise_on_error: bool = False,
) -> dict[str, Any]:
    """Strictly verify referential integrity and workflow validity of all crew bundles."""
    resolved = settings or get_settings()
    studio = AgentStudioService(resolved)
    paths = _bundle_paths(resolved)

    errors: list[str] = []
    checked_templates: list[str] = []
    checked_skills: list[str] = []
    bundle_ids: list[str] = []
    seen_ids: set[str] = set()

    if not paths:
        errors.append(f"No crew bundle YAML files found under {crews_root(resolved)}.")

    for path in paths:
        try:
            raw = _load_raw_bundle(path)
        except CrewBundleValidationError as exc:
            errors.extend(exc.errors)
            continue
        bundle_id = str(raw.get("id") or path.stem).strip()
        if bundle_id in seen_ids:
            errors.append(f"{path.name}: duplicate bundle id '{bundle_id}'.")
        seen_ids.add(bundle_id)
        bundle_ids.append(bundle_id)

        b_errors, b_templates, b_skills = _validate_single_bundle(
            raw,
            source_name=path.name,
            expected_stem=path.stem,
            studio=studio,
        )
        errors.extend(b_errors)
        checked_templates.extend(b_templates)
        checked_skills.extend(b_skills)

    report = {
        "valid": len(errors) == 0,
        "bundle_count": len(bundle_ids),
        "bundles": bundle_ids,
        "checked_templates": sorted(set(checked_templates)),
        "checked_skills": sorted(set(checked_skills)),
        "errors": errors,
    }
    if raise_on_error and errors:
        raise CrewBundleValidationError(errors)
    return report


def _summarize_bundle(raw: dict[str, Any], studio: AgentStudioService) -> dict[str, Any]:
    handoff = dict(raw.get("handoff_workflow") or {})
    steps = _workflow_steps_summary(handoff)
    skill_slugs = _collect_skill_slugs(raw)
    members_out: list[dict[str, Any]] = []
    for member in raw.get("members") or []:
        if not isinstance(member, dict):
            continue
        template_id = str(member.get("template_id") or "")
        path = studio._find_template_path(template_id)
        template_name = template_id
        template_division = str(raw.get("division") or "")
        if path is not None:
            card = studio._template_card(path, source="agency")
            template_name = str(card.get("name") or template_id)
            template_division = str(card.get("division") or template_division)
        members_out.append(
            {
                "template_id": template_id,
                "name": template_name,
                "role_title": str(member.get("role_title") or template_name),
                "role_key": str(member.get("role_key") or ""),
                "division": template_division,
                "responsibilities": list(member.get("responsibilities") or []),
                "playbook_skills": list(member.get("playbook_skills") or []),
            }
        )

    return {
        "id": str(raw["id"]),
        "version": str(raw["version"]),
        "name": str(raw["name"]),
        "division": str(raw["division"]),
        "tagline": str(raw["tagline"]),
        "estimated_setup_seconds": int(raw["estimated_setup_seconds"]),
        "member_count": len(members_out),
        "members": members_out,
        "skills": skill_slugs,
        "skill_count": len(skill_slugs),
        "strategy_playbooks": list(raw.get("strategy_playbooks") or []),
        "workflow_summary": {
            "workflow_key": str(handoff.get("workflow_key") or ""),
            "name": str(handoff.get("name") or ""),
            "description": str(handoff.get("description") or ""),
            "derived_from_strategy": str(handoff.get("derived_from_strategy") or ""),
            "step_count": len(steps),
            "gate_count": sum(1 for s in steps if s["is_gate"]),
            "steps": steps,
        },
        "governance_defaults": dict(raw.get("governance_defaults") or {}),
    }


def list_crew_bundles(settings: Optional[Settings] = None) -> list[dict[str, Any]]:
    """Return all curated Agency Department Crew Bundles."""
    resolved = settings or get_settings()
    studio = AgentStudioService(resolved)
    bundles: list[dict[str, Any]] = []
    for path in _bundle_paths(resolved):
        raw = _load_raw_bundle(path)
        bundles.append(_summarize_bundle(raw, studio))
    return bundles


def get_crew_bundle(
    bundle_id: str,
    settings: Optional[Settings] = None,
) -> dict[str, Any]:
    """Return full detail for one Department Crew Bundle including workflow spec and playbooks."""
    clean_id = str(bundle_id or "").strip()
    if not clean_id or not CREW_ID_RE.fullmatch(clean_id):
        raise CrewBundleNotFoundError(f"Unknown agency crew bundle '{bundle_id}'.")

    resolved = settings or get_settings()
    path = crews_root(resolved) / f"{clean_id}.yaml"
    if not path.is_file():
        raise CrewBundleNotFoundError(f"Unknown agency crew bundle '{clean_id}'.")

    studio = AgentStudioService(resolved)
    raw = _load_raw_bundle(path)
    summary = _summarize_bundle(raw, studio)

    skill_docs: list[dict[str, Any]] = []
    for slug in summary["skills"]:
        doc = studio.get_agency_skill(slug)
        if doc is not None:
            skill_docs.append(
                {
                    "slug": doc["slug"],
                    "name": doc["name"],
                    "description": doc["description"],
                    "kind": doc["kind"],
                    "path": doc["path"],
                }
            )

    handoff = dict(raw.get("handoff_workflow") or {})
    return {
        **summary,
        "skill_playbooks": skill_docs,
        "handoff_workflow": {
            "workflow_key": str(handoff.get("workflow_key") or ""),
            "name": str(handoff.get("name") or ""),
            "description": str(handoff.get("description") or ""),
            "derived_from_strategy": str(handoff.get("derived_from_strategy") or ""),
            "steps": summary["workflow_summary"]["steps"],
            "spec": dict(handoff.get("spec") or {}),
        },
    }


def _project_scope(connection: Connection, project_id: str) -> dict[str, str]:
    row = connection.execute(
        text(
            """
            SELECT w.org_id, p.workspace_id
            FROM projects p
            JOIN workspaces w ON w.id = p.workspace_id
            WHERE p.id = :project_id
            """
        ),
        {"project_id": project_id},
    ).mappings().first()
    if not row:
        raise ValueError(f"Project '{project_id}' not found.")
    return {"org_id": str(row["org_id"]), "workspace_id": str(row["workspace_id"])}


def _publish_crew_workflow(
    connection: Connection,
    *,
    project_id: str,
    handoff_workflow: dict[str, Any],
    actor: str,
) -> dict[str, Any]:
    workflow_key = str(handoff_workflow["workflow_key"]).strip()
    definition_row = connection.execute(
        text(
            """
            SELECT * FROM workflow_definitions
            WHERE project_id = :project_id AND workflow_key = :workflow_key
            """
        ),
        {"project_id": project_id, "workflow_key": workflow_key},
    ).mappings().first()
    if definition_row:
        definition_id = str(definition_row["id"])
    else:
        definition = workflow_service.create_definition(
            connection,
            project_id=project_id,
            workflow_key=workflow_key,
            name=str(handoff_workflow["name"]),
            description=str(handoff_workflow.get("description") or ""),
            actor=actor,
            made_by_boss=True,
        )
        definition_id = str(definition["id"])

    version = workflow_service.publish_version(
        connection,
        project_id=project_id,
        definition_id=definition_id,
        spec=dict(handoff_workflow["spec"]),
        actor=actor,
        activate=True,
    )
    return {
        "workflow_definition_id": definition_id,
        "workflow_version_id": str(version["id"]),
        "workflow_key": workflow_key,
        "name": str(handoff_workflow["name"]),
        "duplicate": bool(version.get("duplicate")),
    }


def _parse_receipt_result(raw_result: Any) -> dict[str, Any]:
    if isinstance(raw_result, dict):
        return raw_result
    if isinstance(raw_result, str) and raw_result.strip():
        try:
            loaded = json.loads(raw_result)
            if isinstance(loaded, dict):
                return loaded
        except ValueError:
            return {}
    return {}


def install_agency_crew_bundle(
    connection: Connection,
    *,
    project_id: str,
    bundle_id: str,
    actor: str = "vp_agents",
    settings: Optional[Settings] = None,
    studio_service: Optional[AgentStudioService] = None,
    receipt_service: Optional[ReceiptService] = None,
) -> dict[str, Any]:
    """One-click idempotently install a curated Agency Department Crew Bundle.

    Installs every member Agency agent template, attaches their progressive-disclosure
    ``SKILL.md`` playbooks, publishes the pre-wired handoff workflow, writes a canonical
    ``Receipt`` (``dedupe_key = crew-install:<project_id>:<bundle_id>:<version>``), and
    emits a structured ``agency_crew.installed`` audit event.

    Re-installing the same bundle version for the same project returns the existing
    receipt with ``duplicate=True`` and creates zero duplicate agents or workflows.
    """
    resolved = settings or get_settings()
    studio = studio_service or AgentStudioService(resolved)
    receipts = receipt_service or ReceiptService()

    bundle = get_crew_bundle(bundle_id, resolved)
    errors, _, _ = _validate_single_bundle(
        _load_raw_bundle(crews_root(resolved) / f"{bundle['id']}.yaml"),
        source_name=f"{bundle['id']}.yaml",
        expected_stem=bundle["id"],
        studio=studio,
    )
    if errors:
        raise CrewBundleValidationError(errors)

    clean_project = str(project_id or "").strip()
    if not clean_project:
        raise ValueError("project_id is required.")
    clean_actor = str(actor or "").strip() or "vp_agents"

    scope = _project_scope(connection, clean_project)
    dedupe_key = f"crew-install:{clean_project}:{bundle['id']}:{bundle['version']}"
    effect_scope = {
        "project_id": clean_project,
        "bundle_id": bundle["id"],
        "version": bundle["version"],
    }
    payload = {
        "project_id": clean_project,
        "bundle_id": bundle["id"],
        "version": bundle["version"],
        "actor": clean_actor,
        "member_template_ids": [m["template_id"] for m in bundle["members"]],
        "workflow_key": bundle["handoff_workflow"]["workflow_key"],
        "external_effects": 0,
        "model_calls": 0,
        "jobs_enqueued": 0,
    }

    receipt, created = receipts.create_or_reuse(
        connection,
        scope["org_id"],
        scope["workspace_id"],
        clean_project,
        dedupe_key,
        CREW_INSTALL_EFFECT_KIND,
        effect_scope,
        payload,
    )
    if not created and str(receipt.get("status") or "") == "succeeded":
        stored = _parse_receipt_result(receipt.get("result"))
        stored_agents = list(stored.get("agents") or [])
        stored_skills = list(stored.get("skills") or [])
        return {
            "bundle_id": bundle["id"],
            "version": bundle["version"],
            "name": bundle["name"],
            "division": bundle["division"],
            "project_id": clean_project,
            "status": "installed",
            "duplicate": True,
            "receipt_id": str(receipt["id"]),
            "dedupe_key": dedupe_key,
            "agents": stored_agents,
            "skills": stored_skills,
            "workflow": stored.get("workflow"),
            "agent_count": len(stored_agents),
            "skill_count": len(stored_skills),
            "governance_defaults": bundle["governance_defaults"],
            "external_effects": 0,
            "model_calls": 0,
            "jobs_enqueued": 0,
        }

    try:
        installed_agents: list[dict[str, Any]] = []
        installed_skills: list[dict[str, Any]] = []
        seen_skill_grants: set[tuple[str, str]] = set()

        for member in bundle["members"]:
            seeded = studio.seed_template(
                connection,
                clean_project,
                member["template_id"],
                clean_actor,
            )
            installed_agents.append(
                {
                    "template_id": member["template_id"],
                    "agent_key": str(seeded.get("agent_key") or member["template_id"]),
                    "role_key": member["role_key"],
                    "role_title": member["role_title"],
                    "duplicate": bool(seeded.get("duplicate")),
                }
            )
            for slug in member["playbook_skills"]:
                grant_pair = (slug, member["role_key"])
                if grant_pair in seen_skill_grants:
                    continue
                seen_skill_grants.add(grant_pair)
                skill_res = studio.install_agency_skill(
                    connection,
                    clean_project,
                    slug,
                    clean_actor,
                    grant_to=member["role_key"],
                )
                installed_skills.append(
                    {
                        "slug": skill_res["slug"],
                        "skill_key": skill_res["skill_key"],
                        "granted_to": skill_res["granted_to"],
                        "already_installed": bool(skill_res.get("already_installed")),
                    }
                )

        installed_slugs = {item["slug"] for item in installed_skills}
        for slug in bundle.get("strategy_playbooks") or []:
            if slug in installed_slugs:
                continue
            skill_res = studio.install_agency_skill(
                connection,
                clean_project,
                slug,
                clean_actor,
                grant_to=None,
            )
            installed_skills.append(
                {
                    "slug": skill_res["slug"],
                    "skill_key": skill_res["skill_key"],
                    "granted_to": None,
                    "already_installed": bool(skill_res.get("already_installed")),
                }
            )
            installed_slugs.add(slug)

        published_workflow = _publish_crew_workflow(
            connection,
            project_id=clean_project,
            handoff_workflow=bundle["handoff_workflow"],
            actor=clean_actor,
        )

        event_payload = {
            "bundle_id": bundle["id"],
            "version": bundle["version"],
            "name": bundle["name"],
            "division": bundle["division"],
            "receipt_id": str(receipt["id"]),
            "dedupe_key": dedupe_key,
            "agent_keys": [a["agent_key"] for a in installed_agents],
            "skill_slugs": sorted(installed_slugs),
            "workflow_key": published_workflow["workflow_key"],
            "workflow_version_id": published_workflow["workflow_version_id"],
            "governance_defaults": bundle["governance_defaults"],
        }
        emit_event(
            connection,
            clean_project,
            CREW_INSTALLED_EVENT,
            clean_actor,
            "agency_crew_bundle",
            bundle["id"],
            event_payload,
        )

        receipt_result = {
            "status": "installed",
            "bundle_id": bundle["id"],
            "version": bundle["version"],
            "agents": installed_agents,
            "skills": installed_skills,
            "workflow": published_workflow,
            "agent_count": len(installed_agents),
            "skill_count": len(installed_skills),
            "external_effects": 0,
            "model_calls": 0,
            "jobs_enqueued": 0,
        }
        receipts.mark_succeeded(
            connection,
            str(receipt["id"]),
            bundle["id"],
            receipt_result,
        )
    except Exception as exc:
        try:
            receipts.mark_failed(connection, str(receipt["id"]), {"error": str(exc)})
        except Exception:  # noqa: BLE001 — preserve original install error
            pass
        raise

    return {
        "bundle_id": bundle["id"],
        "version": bundle["version"],
        "name": bundle["name"],
        "division": bundle["division"],
        "project_id": clean_project,
        "status": "installed",
        "duplicate": False,
        "receipt_id": str(receipt["id"]),
        "dedupe_key": dedupe_key,
        "agents": installed_agents,
        "skills": installed_skills,
        "workflow": published_workflow,
        "agent_count": len(installed_agents),
        "skill_count": len(installed_skills),
        "governance_defaults": bundle["governance_defaults"],
        "external_effects": 0,
        "model_calls": 0,
        "jobs_enqueued": 0,
    }
