#!/usr/bin/env python3
"""Turn the 15 example setup scripts into the "Everyday team workflows" pack BOSS ships.

    "The 15 examples/ workflows: 15 cards or one pack? One 'Everyday team workflows' pack"
    (sample setup wireframes, G4/A5, approved 2026-12-07)

The examples are API scripts: each enables skills, gives them to agents, defines custom steps
and publishes a workflow through the public API, from a host shell with an API key. The image
never had them. This runs every script against a RECORDING stand-in for the API (nothing is
sent anywhere) and writes what it would have done as data, under
packages/specpack/packs/everyday_team_workflows/, which the image copies. The engine installs
that data in-process (services/workflow_pack_manifests.py) when a project adds the pack.

    python3 scripts/examples_to_pack.py            # write the pack
    python3 scripts/examples_to_pack.py --check    # exit 1 when the pack is stale

The scripts stay the source: change one, run this, commit both. A test runs --check.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
OUT = ROOT / "packages" / "specpack" / "packs" / "everyday_team_workflows"

#: Arguments a script needs to run its main() that have no default. Placeholders only: the
#: values they feed (a recipient) are run inputs in the published workflow, never baked in.
EXTRA_ARGS: dict[str, list[str]] = {}

#: The order the pack lists them in (examples/setup_all.py's order: simplest prerequisites first).
ORDER = [
    "video-workflow", "trend-to-content", "sales-signal", "weekly-newsletter",
    "meeting-to-tickets", "pipeline-digest", "prd-from-interviews", "competitive-teardown",
    "support-ticket-triage", "oncall-handoff", "release-notes", "dependency-upgrade-pr",
    "security-finding-triage", "flaky-test-triage", "incident-postmortem",
]

STEP_REF = "@step:"


class Recorder:
    """Answers the calls an example makes, as an empty project would, and writes them down."""

    def __init__(self) -> None:
        self.project = "recording"
        self.actor = "ceo"
        self.base = "recording"
        self.skills: list[str] = []
        self.grants: dict[str, list[str]] = {}
        self.steps: dict[str, dict[str, Any]] = {}
        self.agent_packs: dict[str, list[str]] = {}
        self.agents_checked: list[str] = []
        self.created: dict[str, Any] = {}
        self.spec: dict[str, Any] | None = None

    def check(self) -> None:
        return None

    def __call__(self, method: str, path: str, body: Any = None):
        body = body or {}
        route = path.split("?")[0]
        if method == "POST" and re.fullmatch(r"/v1/skills/[^/]+/enable", route):
            skill = route.split("/")[3]
            if skill not in self.skills:
                self.skills.append(skill)
            return 200, {"config": {}}
        if method == "POST" and route == "/v1/role-skills":
            held = self.grants.setdefault(body["role_key"], [])
            if body["skill_id"] not in held:
                held.append(body["skill_id"])
            return 201, {}
        if method == "GET" and route == "/v1/delivery-workflows/custom-steps":
            return 200, {"steps": []}
        if method == "POST" and route == "/v1/delivery-workflows/custom-steps":
            label = body["label"]
            self.steps[label] = {k: body.get(k) for k in
                                 ("label", "summary", "binding_kind", "skill_id", "inputs",
                                  "produces", "knowledge", "mcp_server_id", "mcp_tool_name")
                                 if body.get(k) not in (None, "", [])}
            return 201, {"custom_step": {"step_key": STEP_REF + label}}
        if method == "GET" and route.startswith("/v1/roles/"):
            # Missing until a pack is installed, so the example says which pack ships it.
            role = route.split("/")[3]
            if role not in self.agents_checked:
                self.agents_checked.append(role)
            return (200, {}) if self.agent_packs else (404, {})
        if method == "POST" and route == "/v1/packs/install":
            self.agent_packs.setdefault(body["pack_id"], [])
            return 201, {}
        if method == "GET" and route.endswith("/spec"):
            return 404, {}
        if method == "POST" and route == "/v1/delivery-workflows/create":
            self.created = {"name": body["name"], "description": body.get("description") or ""}
            return 201, {"definition": {"id": "recorded"}}
        if method == "POST" and route == "/v1/delivery-workflows/save":
            self.spec = body["spec"]
            return 200, {"version": {"version": 1}}
        if method == "GET" and "/readiness" in route:
            return 200, {"missing": []}
        if "schedules" in route:
            # A schedule is the operator's (a recipient, a zone); the workflow is the pack's.
            return (200, {"schedules": []}) if method == "GET" else (201, {})
        raise RuntimeError(f"the recorder does not know {method} {route}")


def _load(name: str):
    path = EXAMPLES / name / "setup.py"
    spec = importlib.util.spec_from_file_location(f"example_{name.replace('-', '_')}", path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(EXAMPLES))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(EXAMPLES))
    return module


def record(name: str) -> dict[str, Any]:
    module = _load(name)
    recorder = Recorder()
    # Every example reaches the API through `connect`, imported into its own namespace.
    module.connect = lambda args, description: recorder
    argv = sys.argv
    sys.argv = ["setup.py", "--key", "recording", *EXTRA_ARGS.get(name, [])]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            module.main()
    except SystemExit as stop:
        if stop.code not in (0, None):
            raise RuntimeError(f"{name}: setup stopped ({stop.code})") from stop
    finally:
        sys.argv = argv
    if recorder.spec is None:
        raise RuntimeError(f"{name}: published no workflow")
    created_name = recorder.created.get("name") or getattr(module, "NAME", name)
    agents = sorted(set(recorder.agents_checked))
    for pack in recorder.agent_packs:
        recorder.agent_packs[pack] = agents
    return {
        "example": name,
        "key": created_name.lower().replace(" ", "_"),
        "name": created_name,
        "description": recorder.created.get("description") or getattr(module, "DESCRIPTION", ""),
        "skills": recorder.skills,
        "grants": recorder.grants,
        "agent_packs": recorder.agent_packs,
        "custom_steps": list(recorder.steps.values()),
        "spec": recorder.spec,
    }


def build() -> dict[str, str]:
    """{relative path: text} of the whole pack."""
    files: dict[str, str] = {}
    keys = []
    for name in ORDER:
        item = record(name)
        keys.append(item["key"])
        files[f"workflows/{item['key']}.json"] = json.dumps(item, indent=2, sort_keys=True) + "\n"
    manifest = {
        "id": "everyday-team-workflows",
        "name": "Everyday team workflows",
        "version": "1.0",
        "status": "active",
        "description": "Release notes, triage, newsletter and 12 more: fifteen workflows built "
                       "from skills BOSS ships. Generated from examples/ by "
                       "scripts/examples_to_pack.py; do not edit by hand.",
        "workflows": keys,
    }
    files["pack.json"] = json.dumps(manifest, indent=2) + "\n"
    return files


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="exit 1 when the pack is stale")
    args = parser.parse_args()
    files = build()
    stale = [p for p, text in files.items()
             if not (OUT / p).exists() or (OUT / p).read_text() != text]
    if args.check:
        for p in stale:
            print(f"stale: {OUT / p}")
        return 1 if stale else 0
    for p, text in files.items():
        (OUT / p).parent.mkdir(parents=True, exist_ok=True)
        (OUT / p).write_text(text)
    print(f"wrote {len(files)} files under {OUT.relative_to(ROOT)} ({len(stale)} changed)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
