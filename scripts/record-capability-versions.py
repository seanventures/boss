#!/usr/bin/env python3
"""Record each workflow capability's code fingerprint next to its handler version (BOSSAPP-1518).

A run is pinned to the handler versions it started on (services/run_code_pins.py), so a change to
what a capability does that keeps its `version` would reach running runs silently. This records,
per capability, a fingerprint of what defines its behaviour — its declared shape (tool, calls,
inputs, outputs, async/gate) and the AST of the tool handler that performs it, comments and
docstrings excluded — next to `Capability.version`. engine/tests/
test_a_capability_change_bumps_its_version.py refuses a fingerprint change without a version
bump.

    python3 scripts/record-capability-versions.py      # after bumping the version(s)
"""
from __future__ import annotations

import ast
import hashlib
import inspect
import json
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "engine" / "tests" / "fixtures" / "capability_versions.json"

#: The declaration fields that are behaviour (what the handler is given, does and returns). Labels,
#: summaries, captains and minutes are words about it and never need a bump.
SHAPE_FIELDS = ("tool", "calls", "required_inputs", "optional_inputs", "produces",
                "templated_inputs", "is_async", "is_gate", "risk_tier", "requires_project")


def _strip_docstrings(tree: ast.AST) -> ast.AST:
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module))
                and body and isinstance(body[0], ast.Expr)
                and isinstance(getattr(body[0], "value", None), ast.Constant)
                and isinstance(body[0].value.value, str)):
            node.body = body[1:] or [ast.Pass()]
    return tree


def _code_of(fn) -> str:
    try:
        source = textwrap.dedent(inspect.getsource(fn))
    except (OSError, TypeError):
        return "unreadable"
    return ast.dump(_strip_docstrings(ast.parse(source)), include_attributes=False)


def fingerprints() -> dict[str, dict]:
    sys.path[:0] = [str(ROOT), str(ROOT / "engine")]
    from boss_engine.services.workflow_capabilities import CAPABILITIES
    from boss_engine.tools.builtin import build_default_registry

    handlers = {spec.name: getattr(spec, "handler", None)
                for spec in build_default_registry().specs()}
    out = {}
    for key, capability in sorted(CAPABILITIES.items()):
        digest = hashlib.sha256()
        digest.update(json.dumps({f: getattr(capability, f) for f in SHAPE_FIELDS},
                                 sort_keys=True, default=list).encode())
        for tool in [capability.tool, *capability.calls]:
            if tool:
                digest.update(tool.encode())
                fn = handlers.get(tool)
                digest.update((_code_of(fn) if fn is not None else "no-handler").encode())
        out[key] = {"version": int(capability.version), "fingerprint": digest.hexdigest()[:16]}
    return out


def rendered() -> str:
    return json.dumps(fingerprints(), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    FIXTURE.write_text(rendered(), encoding="utf-8")
    print(f"wrote {FIXTURE.relative_to(ROOT)}")
