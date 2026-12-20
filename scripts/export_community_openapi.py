"""Write api/openapi.yaml, the Community HTTP contract, from the routes the API mounts.

    PYTHONPATH=.:engine python3 scripts/export_community_openapi.py          # write it
    PYTHONPATH=.:engine python3 scripts/export_community_openapi.py --check  # exit 1 when stale

The app is built with BOSS_EDITION=community and no database (as the Community image mounts it),
and each operation's `operationId` is rewritten to the stable method+path ID the terminal
(the Rust `metatron` client) and the MCP matrix use (boss_engine.services.api_operation_ids), so a FastAPI-generated ID that
collides or changes never reaches the contract. The `info` block (title, version, description) is
kept from the file already there: the version is the release's to bump.

ONE FORM, WHATEVER THE FASTAPI VERSION. A file field is written `{type: string, format: binary}`
(the pinned FastAPI's form; newer ones say `contentMediaType: application/octet-stream`), so the
file does not churn with the laptop's library. `--check` compares only what the terminal and MCP
depend on — each operation's method, path and id, its parameters (with their types), and its
request body's media types and fields with their required flags and binary-ness — never the YAML byte for byte, so a schema detail
another FastAPI renders differently is not a stale contract.
"""
from __future__ import annotations

import os
import sys
import warnings
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "api" / "openapi.yaml"
HTTP_METHODS = {"get", "put", "post", "delete", "patch", "options", "head", "trace"}
BINARY = "application/octet-stream"


def canonical_binary(node: Any) -> Any:
    """Every binary string field in one form: {type: string, format: binary}."""
    if isinstance(node, dict):
        if node.get("type") == "string" and (
                node.get("format") == "binary" or node.get("contentMediaType") == BINARY):
            node.pop("contentMediaType", None)
            node["format"] = "binary"
        for value in node.values():
            canonical_binary(value)
    elif isinstance(node, list):
        for value in node:
            canonical_binary(value)
    return node


def build() -> dict[str, Any]:
    os.environ["BOSS_EDITION"] = "community"
    os.environ.pop("DATABASE_URL", None)
    sys.path[:0] = [str(ROOT), str(ROOT / "engine")]
    warnings.simplefilter("ignore")
    from apps.api.app.main import app
    from boss_engine.services.api_operation_ids import stable_operation_id

    document = app.openapi()
    for path, methods in (document.get("paths") or {}).items():
        for method, spec in methods.items():
            if method in HTTP_METHODS and isinstance(spec, dict):
                spec["operationId"] = stable_operation_id(method, path)
    canonical_binary(document)
    if CONTRACT.exists():
        import yaml

        kept = (yaml.safe_load(CONTRACT.read_text(encoding="utf-8")) or {}).get("info")
        if kept:
            document["info"] = kept
    return document


def _resolve(document: dict[str, Any], schema: Any, seen: frozenset[str] = frozenset()) -> dict:
    if not isinstance(schema, dict):
        return {}
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/components/schemas/") and ref not in seen:
        target = ((document.get("components") or {}).get("schemas") or {}).get(ref.rsplit("/", 1)[-1])
        return _resolve(document, target, seen | {ref})
    return schema


def is_binary_schema(schema: Any) -> bool:
    """Is this a file field? A binary string however the contract spells it (`format: binary`,
    or `contentMediaType: application/octet-stream`), alone, as an array's items, or in an
    anyOf/oneOf with null."""
    if not isinstance(schema, dict):
        return False
    if schema.get("type") == "string" and (
            schema.get("format") == "binary" or schema.get("contentMediaType") == BINARY):
        return True
    if schema.get("type") == "array":
        return is_binary_schema(schema.get("items"))
    return any(is_binary_schema(option) for key in ("anyOf", "oneOf")
               for option in schema.get(key) or [])


def _object_schema(document: dict[str, Any], schema: Any,
                   seen: frozenset[str] = frozenset()) -> dict[str, Any]:
    """A bounded object shape: $ref and allOf resolved; an anyOf/oneOf only when exactly one
    branch is an object (a union of several objects is ambiguous)."""
    if not isinstance(schema, dict):
        return {}
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/components/schemas/") and ref not in seen:
        target = ((document.get("components") or {}).get("schemas") or {}).get(ref.rsplit("/", 1)[-1])
        return _object_schema(document, target, seen | {ref})
    if "allOf" in schema:
        parts = [_object_schema(document, part, seen) for part in schema["allOf"]]
        properties = dict(schema.get("properties") or {})
        required = set(schema.get("required") or [])
        for part in parts:
            properties.update(part.get("properties") or {})
            required.update(part.get("required") or [])
        return {"properties": properties, "required": sorted(required)}
    for variant_key in ("anyOf", "oneOf"):
        if variant_key in schema:
            candidates = [resolved for part in schema[variant_key]
                          if (resolved := _object_schema(document, part, seen)).get("properties")]
            return candidates[0] if len(candidates) == 1 else {}
    return schema


def _field_type(field: dict[str, Any]) -> str:
    if isinstance(field.get("type"), str):
        return str(field["type"])
    if isinstance(field.get("$ref"), str):
        return str(field["$ref"]).rsplit("/", 1)[-1]
    for key in ("anyOf", "oneOf"):
        if isinstance(field.get(key), list):
            variants = sorted({_field_type(part) for part in field[key]
                               if isinstance(part, dict) and part.get("type") != "null"})
            if variants:
                return " | ".join(variants)
    return "composite"


def projection(document: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    """What the terminal and MCP read from the contract, per (METHOD, path), resolved with the
    resolver below (_object_schema: $ref, allOf, an optional body's anyOf with null): each
    parameter's location, name, required flag and type, and each body media type's fields with
    their required flag and binary-ness."""

    out: dict[tuple[str, str], dict[str, Any]] = {}
    for path, methods in (document.get("paths") or {}).items():
        if not isinstance(methods, dict):
            continue
        shared = [p for p in methods.get("parameters") or [] if isinstance(p, dict)]
        for method, spec in methods.items():
            if method not in HTTP_METHODS or not isinstance(spec, dict):
                continue
            params = sorted({(str(p.get("in")), str(p.get("name")), bool(p.get("required")),
                              _field_type(_resolve(document, p.get("schema")) or {}))
                             for p in shared + list(spec.get("parameters") or [])
                             if isinstance(p, dict)})
            body = spec.get("requestBody") or {}
            media = {}
            for kind, content in ((body.get("content") or {}) if isinstance(body, dict) else {}).items():
                schema = _object_schema(document, (content or {}).get("schema") or {})
                required = set(schema.get("required") or [])
                media[kind] = sorted((name, name in required,
                                      is_binary_schema(_resolve(document, field)))
                                     for name, field in (schema.get("properties") or {}).items())
            out[(method.upper(), path)] = {"operation_id": spec.get("operationId"),
                                           "parameters": params, "body": media,
                                           "body_required": bool(isinstance(body, dict)
                                                                 and body.get("required"))}
    return out


def differences(written: dict[str, Any], mounted: dict[str, Any], limit: int = 10) -> list[str]:
    a, b = projection(written), projection(mounted)
    lines = [f"missing from the contract: {k[0]} {k[1]}" for k in sorted(set(b) - set(a))]
    lines += [f"no longer mounted: {k[0]} {k[1]}" for k in sorted(set(a) - set(b))]
    lines += [f"changed: {k[0]} {k[1]}" for k in sorted(set(a) & set(b)) if a[k] != b[k]]
    return lines[:limit] + ([f"… and {len(lines) - limit} more"] if len(lines) > limit else [])


def render(document: dict[str, Any]) -> str:
    import yaml

    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True, width=100)


def main(argv: list[str]) -> int:
    mounted = build()
    if "--check" in argv:
        import yaml

        written = yaml.safe_load(CONTRACT.read_text(encoding="utf-8")) if CONTRACT.exists() else {}
        found = differences(written or {}, mounted)
        if found:
            print("api/openapi.yaml is not the mounted Community contract; run "
                  "PYTHONPATH=.:engine python3 scripts/export_community_openapi.py\n  "
                  + "\n  ".join(found), file=sys.stderr)
            return 1
        return 0
    CONTRACT.write_text(render(mounted), encoding="utf-8")
    print(f"wrote {CONTRACT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
