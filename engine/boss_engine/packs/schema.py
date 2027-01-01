"""The JSON Schema for a Solution Pack manifest (boss-pack.yaml) and a customer overlay.

The manifest covers every part of the bundle (docs/packs/FORMAT.md): the app starter, the
domain model plus synthetic seed data, the exportable BOSS workflows, the role agents with
skills and MCP grants, the guardrails, the integrations with their mock providers, the ops
pack, the evidence commitments, docs, acceptance tests — and `overlay_schema`, the pack's own
declaration of exactly which configuration keys a customer overlay may set.

Other streams own the inner shape of a workflow export and a connector contract; this schema
holds a small local interface for each (a versioned `format` string plus an opaque payload) so
packs validate today and tighten when those formats land.
"""
from __future__ import annotations

from typing import Any

#: A lowercase identifier: pack ids, role keys, connector keys, entity names.
ID_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
#: Semantic version: MAJOR.MINOR.PATCH with an optional pre-release/build tail.
SEMVER_PATTERN = r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]+)?$"
#: The local interface to the workflow-export stream: a versioned format marker.
WORKFLOW_EXPORT_FORMAT_PATTERN = r"^boss-workflow-export/v\d+$"

#: The overlay sections a customer may set, and nothing else (they never fork).
OVERLAY_SECTION_NAMES = (
    "roles", "limits", "fields", "forms", "rules", "branding", "integrations",
)

_ID = {"type": "string", "pattern": ID_PATTERN}
_NONEMPTY = {"type": "string", "minLength": 1}
_STRING_LIST = {"type": "array", "items": _NONEMPTY}

#: One declared overlay key: its type, an optional default and description. The overlay
#: validator type-checks a customer's value against `type`.
_OVERLAY_KEY = {
    "type": "object",
    "additionalProperties": False,
    "required": ["type"],
    "properties": {
        "type": {"enum": ["string", "number", "integer", "boolean", "object", "array"]},
        "default": {},
        "description": {"type": "string"},
    },
}

_OVERLAY_SECTION = {
    "type": "object",
    "additionalProperties": False,
    "required": ["keys"],
    "properties": {
        "description": {"type": "string"},
        "keys": {
            "type": "object",
            "minProperties": 1,
            "propertyNames": {"pattern": ID_PATTERN},
            "additionalProperties": _OVERLAY_KEY,
        },
    },
}

MANIFEST_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://boss.dev/schemas/boss-pack.json",
    "title": "BOSS Solution Pack manifest (boss-pack.yaml)",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "pack", "app", "domain", "workflows", "agents", "guardrails",
        "integrations", "ops", "evidence", "docs", "acceptance_tests",
        "overlay_schema",
    ],
    "properties": {
        # ---- identity -------------------------------------------------------------------
        "pack": {
            "type": "object",
            "additionalProperties": False,
            "required": ["id", "name", "version", "description"],
            "properties": {
                "id": _ID,
                "name": _NONEMPTY,
                "version": {"type": "string", "pattern": SEMVER_PATTERN},
                "description": _NONEMPTY,
                "publisher": {"type": "string"},
                "license": {"type": "string"},
                "min_boss_version": {"type": "string", "pattern": SEMVER_PATTERN},
            },
        },
        # ---- app starter (built to the app runtime contract) -----------------------------
        "app": {
            "type": "object",
            "additionalProperties": False,
            "required": ["starter"],
            "properties": {
                "starter": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["path", "runtime_contract"],
                    "properties": {
                        "path": _NONEMPTY,
                        "runtime_contract": _NONEMPTY,
                        "start_command": {"type": "string"},
                        "health_path": {"type": "string"},
                    },
                },
                # The pack's web apps, for the central viewport check (scripts/pack_viewport.py,
                # .github/workflows/pack-viewport.yml). Optional: a `web/` folder is found
                # without it; an entry only adds what the check cannot infer — the mock-mode
                # env, a start command, routes, and values for dynamic route segments.
                "web": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["path"],
                        "properties": {
                            "path": _NONEMPTY,
                            "start_command": _NONEMPTY,
                            "ready_path": {"type": "string", "pattern": "^/"},
                            "env": {"type": "object", "additionalProperties": {"type": "string"}},
                            "routes": {
                                "type": "array",
                                "items": {"type": "string", "pattern": "^/"},
                            },
                            "params": {
                                "type": "object", "additionalProperties": {"type": "string"},
                            },
                        },
                    },
                },
            },
        },
        # ---- domain model plus synthetic seed data ---------------------------------------
        "domain": {
            "type": "object",
            "additionalProperties": False,
            "required": ["entities", "seed_data"],
            "properties": {
                "entities": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["name", "fields"],
                        "properties": {
                            "name": _ID,
                            "description": {"type": "string"},
                            "fields": {
                                "type": "array",
                                "minItems": 1,
                                "items": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["name", "type"],
                                    "properties": {
                                        "name": _ID,
                                        "type": _NONEMPTY,
                                        "required": {"type": "boolean"},
                                        # names an entry of guardrails.data_classes
                                        "data_class": {"type": "string"},
                                    },
                                },
                            },
                        },
                    },
                },
                "seed_data": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["entity", "rows"],
                        "properties": {
                            "entity": _ID,
                            # Synthetic rows only; never real customer, company or person data.
                            "rows": {"type": "array", "items": {"type": "object"}},
                        },
                    },
                },
            },
        },
        # ---- BOSS workflows (exportable; the export stream owns the inner shape) ---------
        "workflows": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "name", "export"],
                "properties": {
                    "id": _ID,
                    "name": _NONEMPTY,
                    "export": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["format"],
                        "properties": {
                            "format": {"type": "string",
                                       "pattern": WORKFLOW_EXPORT_FORMAT_PATTERN},
                            "path": {"type": "string"},
                            "definition": {"type": "object"},
                        },
                        "anyOf": [{"required": ["path"]}, {"required": ["definition"]}],
                    },
                },
            },
        },
        # ---- role agents plus skills and MCP grants ---------------------------------------
        "agents": {
            "type": "object",
            "additionalProperties": False,
            "required": ["roles"],
            "properties": {
                "roles": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["key", "name", "skills", "mcp_grants"],
                        "properties": {
                            "key": _ID,
                            "name": _NONEMPTY,
                            "description": {"type": "string"},
                            "skills": _STRING_LIST,
                            "mcp_grants": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["server"],
                                    "properties": {
                                        "server": _NONEMPTY,
                                        "scopes": _STRING_LIST,
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
        # ---- guardrails -------------------------------------------------------------------
        "guardrails": {
            "type": "object",
            "additionalProperties": False,
            "required": ["risk_policy", "maker_checker", "approval_limits",
                         "data_classes", "retention"],
            "properties": {
                "risk_policy": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"path": {"type": "string"}, "inline": {"type": "object"}},
                    "anyOf": [{"required": ["path"]}, {"required": ["inline"]}],
                },
                "maker_checker": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["enabled"],
                    "properties": {
                        "enabled": {"type": "boolean"},
                        "rules": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["action", "checker_role"],
                                "properties": {"action": _NONEMPTY,
                                               "checker_role": _NONEMPTY},
                            },
                        },
                    },
                },
                "approval_limits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["action", "approver_role"],
                        "properties": {
                            "action": _NONEMPTY,
                            "approver_role": _NONEMPTY,
                            "limit_usd": {"type": "number", "minimum": 0},
                            "threshold": {"type": "number"},
                        },
                    },
                },
                "data_classes": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["name", "handling"],
                        "properties": {"name": _ID, "handling": _NONEMPTY},
                    },
                },
                "retention": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["default_days"],
                    "properties": {
                        "default_days": {"type": "integer", "minimum": 0},
                        "overrides": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["data_class", "days"],
                                "properties": {"data_class": {"type": "string"},
                                               "days": {"type": "integer", "minimum": 0}},
                            },
                        },
                    },
                },
            },
        },
        # ---- integrations (connectors plus mock providers) --------------------------------
        "integrations": {
            "type": "object",
            "additionalProperties": False,
            "required": ["connectors", "mock_providers"],
            "properties": {
                "connectors": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["key", "kind"],
                        "properties": {
                            "key": _ID,
                            # The connector-contract stream owns kinds; local interface: a word.
                            "kind": _NONEMPTY,
                            "config_keys": _STRING_LIST,
                        },
                    },
                },
                "mock_providers": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["key", "for_connector"],
                        "properties": {"key": _ID, "for_connector": _ID},
                    },
                },
            },
        },
        # ---- ops pack ---------------------------------------------------------------------
        "ops": {
            "type": "object",
            "additionalProperties": False,
            "required": ["metrics", "dashboards", "alerts", "runbooks", "vigil_tasks"],
            "properties": {
                "metrics": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["name"],
                        "properties": {"name": _NONEMPTY, "kind": {"type": "string"},
                                       "description": {"type": "string"}},
                    },
                },
                "dashboards": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["title"],
                        "properties": {"title": _NONEMPTY, "path": {"type": "string"}},
                    },
                },
                "alerts": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["name", "condition"],
                        "properties": {"name": _NONEMPTY, "condition": _NONEMPTY,
                                       "severity": {"type": "string"}},
                    },
                },
                "runbooks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["title", "path"],
                        "properties": {"title": _NONEMPTY, "path": _NONEMPTY},
                    },
                },
                "vigil_tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["name"],
                        "properties": {"name": _NONEMPTY, "schedule": {"type": "string"},
                                       "description": {"type": "string"}},
                    },
                },
            },
        },
        # ---- evidence -----------------------------------------------------------------------
        "evidence": {
            "type": "object",
            "additionalProperties": False,
            "required": ["audit_trail", "evidence_pack_export", "control_mapping"],
            "properties": {
                "audit_trail": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["events"],
                    "properties": {"events": _STRING_LIST},
                },
                "evidence_pack_export": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["format"],
                    "properties": {"format": _NONEMPTY},
                },
                "control_mapping": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["control", "maps_to"],
                        "properties": {"control": _NONEMPTY, "maps_to": _NONEMPTY},
                    },
                },
            },
        },
        # ---- docs plus acceptance tests ------------------------------------------------------
        "docs": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title", "path"],
                "properties": {"title": _NONEMPTY, "path": _NONEMPTY},
            },
        },
        "acceptance_tests": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "description"],
                "properties": {"id": _ID, "description": _NONEMPTY,
                               "kind": {"type": "string"}},
            },
        },
        # ---- what a customer overlay may set --------------------------------------------------
        "overlay_schema": {
            "type": "object",
            "additionalProperties": False,
            "minProperties": 1,
            "properties": {name: _OVERLAY_SECTION for name in OVERLAY_SECTION_NAMES},
        },
        # ---- integrity (computed over everything above; see integrity.py) ---------------------
        "integrity": {
            "type": "object",
            "additionalProperties": False,
            "required": ["checksum"],
            "properties": {
                "checksum": {"type": "string", "pattern": r"^sha256:[0-9a-f]{64}$"},
                "signature": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["algorithm", "value"],
                    "properties": {
                        "algorithm": {"const": "hmac-sha256"},
                        "key_id": {"type": "string"},
                        "value": {"type": "string", "pattern": r"^[0-9a-f]{64}$"},
                    },
                },
            },
        },
    },
}

#: A customer overlay document: sections from the closed list, each a flat mapping of
#: key -> value. Which keys exist, and their types, is the installed pack's `overlay_schema`
#: (overlay.validate_overlay checks that part).
OVERLAY_DOCUMENT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://boss.dev/schemas/boss-pack-overlay.json",
    "title": "BOSS Solution Pack configuration overlay",
    "type": "object",
    "additionalProperties": False,
    "properties": {
        name: {"type": "object", "propertyNames": {"pattern": ID_PATTERN}}
        for name in OVERLAY_SECTION_NAMES
    },
}
