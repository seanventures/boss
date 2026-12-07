"""WORKFLOW PACKS SHIPPED AS DATA: the "Everyday team workflows" pack (sample wireframes G4/A5).

The fifteen examples were API scripts run from a host shell with an API key; none was in the
image. scripts/examples_to_pack.py records what each script does — the skills it enables, the
agents it needs and the skills it gives them, the custom steps it defines and the workflow it
publishes — as data under packages/specpack/packs/<dir>/ (copied into the image). This module
reads that data and does the same in-process when a project adds the pack, so they install with
one click: no shell, no key.

A workflow's spec names its custom steps by LABEL (`@step:<label>`), resolved here to the
project's step key: an existing step of that label is reused (the scripts did the same), a
missing one is defined.
"""
from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

STEP_REF = "@step:"


def _root() -> Path:
    from ..config import get_settings

    return get_settings().specpack_root / "packs"


@lru_cache(maxsize=8)
def _load(dir_name: str, root: str) -> dict[str, Any]:
    base = Path(root) / dir_name
    manifest = json.loads((base / "pack.json").read_text(encoding="utf-8"))
    workflows = [json.loads((base / "workflows" / f"{key}.json").read_text(encoding="utf-8"))
                 for key in manifest.get("workflows") or []]
    return {**manifest, "workflows": workflows}


def load(dir_name: str) -> dict[str, Any]:
    """The pack as data: {id, name, version, description, workflows: [{key, name, description,
    skills, grants, agent_packs, custom_steps, spec}]}. A deep copy: callers may change it."""
    return copy.deepcopy(_load(dir_name, str(_root())))


def _labels(item: dict[str, Any]) -> dict[str, str]:
    return {str(s["label"]): str(s.get("skill_id") or "") for s in item.get("custom_steps") or []}


def display_spec(item: dict[str, Any]) -> dict[str, Any]:
    """The spec with each custom step titled by its label, for the Library's step line (nothing
    is written)."""
    spec = copy.deepcopy(item["spec"])
    for step in spec.get("steps") or []:
        ref = str((step.get("binding") or {}).get("custom_step") or "")
        if ref.startswith(STEP_REF) and not step.get("title"):
            step["title"] = ref[len(STEP_REF):]
    return spec


def roles(item: dict[str, Any]) -> list[str]:
    """Every agent the workflow's steps name or its grants give skills to."""
    out = [str(k) for k in (item.get("grants") or {})]
    for step in (item.get("spec") or {}).get("steps") or []:
        captain = step.get("captain")
        if captain and captain not in out:
            out.append(str(captain))
    for agents in (item.get("agent_packs") or {}).values():
        out += [a for a in agents if a not in out]
    return out


def skills(item: dict[str, Any]) -> list[str]:
    return [str(s) for s in item.get("skills") or []]


def enabled_skills(connection: Connection, project_id: str) -> set[str]:
    return {str(s) for s in connection.execute(
        text("SELECT skill_id FROM project_skills WHERE project_id = :p AND enabled"),
        {"p": project_id}).scalars()}


def _enable_skill(connection: Connection, project_id: str, skill_id: str,
                  actor: str) -> Optional[str]:
    """Enable a built-in skill as Skills › Enable does (with its declared risk tier). Returns
    why it could not be, or None."""
    from ..config import get_settings
    from .entitlements import EntitlementBrokerService
    from .skill_registry import enable_skill, ensure_skill

    catalog = EntitlementBrokerService(get_settings()).list_skills(
        project_id, connection=connection)
    skill = next((s for s in catalog if s.get("id") == skill_id), None)
    if skill is None:
        return f"the skill {skill_id} is not available on this install"
    if skill.get("source") == "authored":
        return None    # the project's own: its own switch decides
    have = connection.execute(
        text("SELECT 1 FROM project_skills WHERE project_id = :p AND skill_id = :s"),
        {"p": project_id, "s": skill_id}).first()
    if have is None:
        ensure_skill(connection, project_id, skill_id,
                     source="system" if skill.get("system") is True else "tenant",
                     enabled=True, on_demand=skill.get("load") == "on_demand",
                     publisher=skill.get("publisher") or {},
                     provenance=skill.get("provenance") or {},
                     config=({"risk_tier": int(skill["risk_tier"])}
                             if skill.get("risk_tier") is not None else None),
                     actor=actor)
    enable_skill(connection, project_id, skill_id, actor)
    return None


def prepare(connection: Connection, project_id: str, item: dict[str, Any],
            actor: str) -> tuple[dict[str, Any], list[str]]:
    """What the workflow stands on, made here: its skills enabled, its agents installed and given
    their skills, its custom steps defined. Returns (spec with step keys, notes) — a note is
    something that could not be done here, in words (an install without email), never a
    failure: the workflow is still added and its readiness says what is missing at Start."""
    from . import workflow_custom_steps as custom_steps
    from .shipped_cast import install_roles
    from .skill_definitions import SkillDefinitionError, assign_skill_to_role

    notes: list[str] = []
    for skill_id in skills(item):
        try:
            with connection.begin_nested():
                why = _enable_skill(connection, project_id, skill_id, actor)
        except Exception as error:  # noqa: BLE001 — said, never why the pack fails
            why = f"{skill_id}: {error}"[:200]
        if why:
            notes.append(why)
    install_roles(connection, project_id, roles(item), actor=actor)
    for role, held in (item.get("grants") or {}).items():
        for skill_id in held:
            try:
                with connection.begin_nested():
                    assign_skill_to_role(connection, project_id=project_id, actor=actor,
                                         role_key=role, skill_id=skill_id)
            except (SkillDefinitionError, Exception) as error:  # noqa: BLE001
                notes.append(f"{role} cannot hold {skill_id} here: {error}"[:240])
    by_label = {str(s["label"]): s for s in custom_steps.list_steps(connection, project_id)}
    keys: dict[str, str] = {}
    for step in item.get("custom_steps") or []:
        label = str(step["label"])
        found = by_label.get(label)
        if found is None:
            found = custom_steps.create(
                connection, project_id=project_id, label=label,
                summary=str(step.get("summary") or ""),
                binding_kind=str(step.get("binding_kind") or "skill"),
                skill_id=step.get("skill_id"), mcp_server_id=step.get("mcp_server_id"),
                mcp_tool_name=step.get("mcp_tool_name"), inputs=step.get("inputs"),
                produces=step.get("produces"), knowledge=str(step.get("knowledge") or ""),
                actor=actor)
        keys[label] = str(found["step_key"])
    return resolve(item, keys), notes


def resolve(item: dict[str, Any], keys: dict[str, str]) -> dict[str, Any]:
    """The spec with every `@step:<label>` replaced by the project's step key."""
    spec = copy.deepcopy(item["spec"])
    for step in spec.get("steps") or []:
        binding = step.get("binding") or {}
        ref = str(binding.get("custom_step") or "")
        if ref.startswith(STEP_REF):
            label = ref[len(STEP_REF):]
            if label not in keys:
                raise KeyError(f"no custom step '{label}' was prepared")
            binding["custom_step"] = keys[label]
    return spec
