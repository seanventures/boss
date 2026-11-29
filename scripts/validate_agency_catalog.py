#!/usr/bin/env python3
"""Validate rebuilt Agency Agents templates and SKILL.md playbooks against BOSS contracts.

Usage:
    PYTHONPATH=.:engine python scripts/validate_agency_catalog.py --all
    PYTHONPATH=.:engine python scripts/validate_agency_catalog.py --batch engineering-1 \
        --manifest /path/to/agency_batches.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
SPECPACK = ROOT / "packages" / "specpack"
AGENCY_AGENTS_DIR = SPECPACK / "agents" / "agency"
AGENCY_SKILLS_DIR = SPECPACK / "skills" / "agency"

ALLOWED_OWNERS = {"cao", "ceo", "cfo", "coo", "cto", "pm", "vp_agents"}
FORBIDDEN_HARNESS_RE = re.compile(
    r"(\.claude/|\.codex/|ai/memory-bank/|~/.claude|~/.codex|~/.cursor)",
    re.IGNORECASE,
)
HARDCODED_MODEL_RE = re.compile(
    r"\b(claude-[0-9a-z.\-]+|gpt-4[0-9a-z.\-]*|gpt-3\.5[0-9a-z.\-]*|gemini-[0-9a-z.\-]+|o[134]-mini)\b",
    re.IGNORECASE,
)


def _valid_role_keys() -> set[str]:
    return {p.stem for p in (SPECPACK / "roles").glob("*.yaml")}


def _valid_core_agent_ids() -> set[str]:
    return {p.stem for p in (SPECPACK / "agents").glob("*.yaml")}


def _valid_builtin_skills() -> set[str]:
    ids: set[str] = set()
    for p in (SPECPACK / "skills").glob("*.yaml"):
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for entry in data.get("skills") or []:
                if isinstance(entry, dict) and entry.get("id"):
                    ids.add(str(entry["id"]))
    return ids


def validate_agent_yaml(
    path: Path,
    *,
    expected_id: str | None = None,
    expected_division: str | None = None,
    valid_roles: set[str],
    valid_skills: set[str],
    core_ids: set[str],
) -> list[str]:
    from boss_engine.agents import migration as M
    from boss_engine.agents import spec as S

    errors: list[str] = []
    if not path.is_file():
        return [f"{path}: missing file"]

    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return [f"{path}: invalid YAML: {exc}"]

    if not isinstance(payload, dict):
        return [f"{path}: top-level YAML must be a mapping"]

    agent_id = str(payload.get("id") or "")
    if agent_id != path.stem:
        errors.append(f"{path}: id {agent_id!r} != filename stem {path.stem!r}")
    if expected_id and agent_id != expected_id:
        errors.append(f"{path}: id {agent_id!r} != expected {expected_id!r}")
    if agent_id in core_ids:
        errors.append(f"{path}: id {agent_id!r} collides with core starter template")

    if not str(payload.get("name") or "").strip():
        errors.append(f"{path}: missing name")
    if not str(payload.get("description") or "").strip():
        errors.append(f"{path}: missing description")

    owner = str(payload.get("owner") or "")
    if owner not in ALLOWED_OWNERS:
        errors.append(f"{path}: owner {owner!r} not in {sorted(ALLOWED_OWNERS)}")

    template = payload.get("template")
    if not isinstance(template, dict):
        errors.append(f"{path}: missing template metadata block")
        template = {}
    else:
        if template.get("source") != "agency-agents":
            errors.append(f"{path}: template.source must be 'agency-agents'")
        if expected_division and template.get("division") != expected_division:
            errors.append(f"{path}: template.division {template.get('division')!r} != {expected_division!r}")
        if not template.get("division_label"):
            errors.append(f"{path}: missing template.division_label")
        if template.get("readiness") != "definition_only":
            errors.append(f"{path}: template.readiness must be 'definition_only'")
        if template.get("license") != "MIT":
            errors.append(f"{path}: template.license must be 'MIT'")
        if not template.get("upstream_path"):
            errors.append(f"{path}: missing template.upstream_path")
        if not template.get("playbook_skill"):
            errors.append(f"{path}: missing template.playbook_skill")

    version = payload.get("version")
    if not isinstance(version, dict):
        errors.append(f"{path}: missing version block")
        return errors

    role_key = str(version.get("role_key") or "")
    if role_key not in valid_roles:
        errors.append(f"{path}: role_key {role_key!r} is not a shipped BOSS role")

    prompts = version.get("prompts") or {}
    if not str(prompts.get("system") or "").strip():
        errors.append(f"{path}: missing version.prompts.system")
    if not str(prompts.get("job") or "").strip():
        errors.append(f"{path}: missing version.prompts.job")

    rules = version.get("rules") or []
    if not isinstance(rules, list) or len(rules) < 2:
        errors.append(f"{path}: version.rules must contain at least 2 governed rules")

    req_skills = version.get("requested_skills") or []
    if not isinstance(req_skills, list) or not req_skills:
        errors.append(f"{path}: version.requested_skills must be non-empty")
    else:
        bad_skills = [s for s in req_skills if s not in valid_skills]
        if bad_skills:
            errors.append(f"{path}: unknown requested_skills {bad_skills}")

    oc = version.get("output_contract") or {}
    if not oc.get("artifact_type") or not oc.get("sections"):
        errors.append(f"{path}: version.output_contract needs artifact_type and sections")

    # Canonical boss.agent/v1 conversion & compile check
    try:
        doc = M.studio_to_doc(
            agent_id,
            str(payload.get("name") or ""),
            str(payload.get("description") or ""),
            owner,
            version,
            template,
        )
        spec = S.load_spec(doc)
        S.compile_spec(spec)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"{path}: boss.agent/v1 compile failed: {exc}")

    raw_text = path.read_text(encoding="utf-8")
    if m := FORBIDDEN_HARNESS_RE.search(raw_text):
        errors.append(f"{path}: contains foreign harness path {m.group(0)!r}")
    if m := HARDCODED_MODEL_RE.search(raw_text):
        errors.append(f"{path}: contains hardcoded model name {m.group(0)!r}")

    return errors


def validate_skill_md(path: Path, *, expected_slug: str | None = None) -> list[str]:
    from boss_engine.services import agent_instructions

    errors: list[str] = []
    if not path.is_file():
        return [f"{path}: missing SKILL.md"]
    text = path.read_text(encoding="utf-8")
    if not agent_instructions.looks_like_skill(text):
        errors.append(f"{path}: failed agent_instructions.looks_like_skill frontmatter check")
    else:
        try:
            agent_instructions.parse_skill_md("SKILL.md", text)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{path}: failed agent_instructions.parse_skill_md: {exc}")
    if len(text.strip()) < 250:
        errors.append(f"{path}: SKILL.md body too short ({len(text.strip())} chars); must preserve real playbook substance")
    if expected_slug and path.parent.name != expected_slug:
        errors.append(f"{path}: directory {path.parent.name!r} != expected {expected_slug!r}")
    if m := FORBIDDEN_HARNESS_RE.search(text):
        errors.append(f"{path}: contains foreign harness path {m.group(0)!r}")
    if m := HARDCODED_MODEL_RE.search(text):
        errors.append(f"{path}: contains hardcoded model name {m.group(0)!r}")
    return errors


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--batch", type=str, default=None)
    ap.add_argument("--manifest", type=str, default=None)
    args = ap.parse_args()

    valid_roles = _valid_role_keys()
    valid_skills = _valid_builtin_skills()
    core_ids = _valid_core_agent_ids()
    all_errors: list[str] = []
    checked_agents = 0
    checked_skills = 0

    if args.batch:
        if not args.manifest:
            print("--manifest is required with --batch", file=sys.stderr)
            return 2
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        batch = next((b for b in manifest["batches"] if b["name"] == args.batch), None)
        if batch is None:
            print(f"Unknown batch {args.batch!r}", file=sys.stderr)
            return 2
        for item in batch["agents"]:
            checked_agents += 1
            all_errors.extend(
                validate_agent_yaml(
                    ROOT / item["yaml_path"],
                    expected_id=item["agent_id"],
                    expected_division=item["division"],
                    valid_roles=valid_roles,
                    valid_skills=valid_skills,
                    core_ids=core_ids,
                )
            )
            checked_skills += 1
            all_errors.extend(
                validate_skill_md(
                    ROOT / item["skill_path"],
                    expected_slug=item["skill_slug"],
                )
            )
        for strat in batch.get("strategies") or []:
            checked_skills += 1
            all_errors.extend(
                validate_skill_md(
                    ROOT / strat["skill_path"],
                    expected_slug=strat["skill_slug"],
                )
            )
    else:
        for path in sorted(AGENCY_AGENTS_DIR.rglob("*.yaml")):
            checked_agents += 1
            div = path.parent.name
            all_errors.extend(
                validate_agent_yaml(
                    path,
                    expected_division=div,
                    valid_roles=valid_roles,
                    valid_skills=valid_skills,
                    core_ids=core_ids,
                )
            )
            payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            slug = (payload.get("template") or {}).get("playbook_skill")
            if slug:
                skill_file = AGENCY_SKILLS_DIR / slug / "SKILL.md"
                if not skill_file.is_file():
                    all_errors.append(f"{path}: referenced playbook_skill {slug!r} missing at {skill_file}")
        for skill_path in sorted(AGENCY_SKILLS_DIR.rglob("SKILL.md")):
            checked_skills += 1
            all_errors.extend(validate_skill_md(skill_path))

    if all_errors:
        print(f"FAIL: {len(all_errors)} error(s) across {checked_agents} agents and {checked_skills} skills:")
        for err in all_errors[:80]:
            print(f"  - {err}")
        if len(all_errors) > 80:
            print(f"  ... and {len(all_errors) - 80} more")
        return 1

    print(f"OK: validated {checked_agents} agency agent templates and {checked_skills} SKILL.md playbooks (0 errors).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
