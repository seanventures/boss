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


def items(dir_name: str, only: Optional[set[str]] = None) -> list[dict[str, Any]]:
    """The pack's workflows (copies), or only those whose key is in `only` — the boot sync asks
    for one at a time and copies nothing else."""
    pack = _load(dir_name, str(_root()))
    return [copy.deepcopy(w) for w in pack["workflows"] if only is None or w["key"] in only]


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


def held_grants(connection: Connection, project_id: str) -> set[tuple[str, str]]:
    return {(str(r), str(k)) for r, k in connection.execute(
        text("SELECT role_key, skill_id FROM role_skills WHERE project_id = :p"),
        {"p": project_id}).all()}


def privileged(connection: Connection, project_id: str,
               item: dict[str, Any]) -> dict[str, list[str]]:
    """What adding this workflow would turn on that is an OWNER's act, not a workflow install:
    {skills: [skills not enabled here], grants: ["role:skill" not held]}. Enabling a skill
    project-wide is skill:manage; giving one to an agent is agent_ability:assign. An Add by a
    person without both does neither (`prepare(may_enable=False)`)."""
    enabled = enabled_skills(connection, project_id)
    held = held_grants(connection, project_id)
    return {"skills": [s for s in skills(item) if s not in enabled],
            "grants": [f"{r}:{k}" for r, ks in (item.get("grants") or {}).items()
                       for k in ks if (r, k) not in held]}


def step_keys(connection: Connection, project_id: str, item: dict[str, Any]) -> Optional[dict[str, str]]:
    """The project's step key for each of the workflow's custom steps, by label — READ ONLY (the
    boot sync and publish_waiting). None when one is missing here: nothing is recreated."""
    have = {str(r["label"]): str(r["step_key"]) for r in connection.execute(
        text("SELECT label, step_key FROM workflow_custom_steps WHERE project_id = :p"),
        {"p": project_id}).mappings()}
    keys = {}
    for step in item.get("custom_steps") or []:
        label = str(step["label"])
        if label not in have:
            return None
        keys[label] = have[label]
    return keys


def prepare(connection: Connection, project_id: str, item: dict[str, Any],
            actor: str, *, may_enable: bool = True) -> tuple[dict[str, Any], list[str], list[str]]:
    """What the workflow stands on, made here — ONLY when a person adds the pack: its agents
    installed, its custom steps defined, and, when `may_enable` (the person holds skill:manage
    and agent_ability:assign), its skills enabled and given to its agents.

    Returns (spec with step keys, notes, owner_needs): a note is something that could not be
    done here, in words; `owner_needs` names the skills and grants left for an Owner (the
    workflow is added Waiting on them)."""
    from . import workflow_custom_steps as custom_steps
    from .shipped_cast import install_roles
    from .skill_definitions import SkillDefinitionError, assign_skill_to_role

    notes: list[str] = []
    owner: list[str] = []
    gaps = privileged(connection, project_id, item)
    if may_enable:
        for skill_id in gaps["skills"]:
            try:
                with connection.begin_nested():
                    why = _enable_skill(connection, project_id, skill_id, actor)
            except Exception as error:  # noqa: BLE001 — said, never why the pack fails
                why = f"{skill_id}: {error}"[:200]
            if why:
                notes.append(why)
    else:
        owner += gaps["skills"]
        notes += [f"Ask an Owner to enable {s}" for s in gaps["skills"]]
    if may_enable:
        install_roles(connection, project_id, roles(item), actor=actor)
    else:
        # NO NEW AGENTS EITHER: an agent comes with the skills its spec holds. A step whose
        # agent is not here runs as Auto until an Owner's Add brings it.
        have = {str(k) for k in connection.execute(
            text("SELECT role_key FROM roles WHERE project_id = :p"), {"p": project_id}).scalars()}
        notes += [f"Ask an Owner to add the agent {r}" for r in roles(item) if r not in have]
    if may_enable:
        for grant in gaps["grants"]:
            role, skill_id = grant.split(":", 1)
            try:
                with connection.begin_nested():
                    assign_skill_to_role(connection, project_id=project_id, actor=actor,
                                         role_key=role, skill_id=skill_id)
            except (SkillDefinitionError, Exception) as error:  # noqa: BLE001
                notes.append(f"{role} cannot hold {skill_id} here: {error}"[:240])
    else:
        owner += [g for g in gaps["grants"] if g.split(":", 1)[1] not in owner]
        notes += [f"Ask an Owner to give {g.split(':', 1)[0]} the skill {g.split(':', 1)[1]}"
                  for g in gaps["grants"]]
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
    return resolve(item, keys), notes, owner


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
