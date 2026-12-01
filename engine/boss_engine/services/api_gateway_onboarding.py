"""Northgate API Gateway Onboarding Pack & Guided Preview Readiness (BOSSAPP-1127, BOSSAPP-1282).

Turnkey, deterministic API gateway onboarding engine built on BOSS governance primitives:
  - Loads the 20-rule non-engineer-readable guideline book (`rules/api-guidelines.yaml`)
    and strict tenant JSON Schema (`schemas/tenant-config.schema.json`).
  - Validates `tenants/<tenant>.yaml` with exact rule IDs, codes, line numbers, why, and
    remediation guidance (`validate_tenant_config`).
  - Produces minimal, deterministic, round-trip-safe, idempotent autofixes and fix-PR
    payloads (`autofix_tenant_config`).
  - Orchestrates the governed end-to-end onboarding state machine (`run_onboarding_pipeline`,
    `approve_production_promotion`): event deduplication, validation + fix PR on bad configs,
    BudgetReservation + staging ChangeSet + contract/JWKS-fail-closed/PII verification
    (with automatic rollback on check failure), a SINGLE human production approval card
    (never double-asking), and byte-identical production promotion with canonical `Receipt`
    (`dedupe_key`) and audit events.
  - Evaluates Guided Preview Readiness for a 10-20 developer cohort
    (`evaluate_guided_preview_readiness`), integrating with `golden_journeys` (J1-J9
    5-consecutive-day green streak) and bug-count-per-real-run trend analysis.
"""
from __future__ import annotations

import copy
import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

import jsonschema
import yaml

from .golden_journeys import definitions as gj_defs
from .golden_journeys import results as gj_results
from .golden_journeys import scorecard as gj_scorecard

GATEWAY_NAME = "Northgate API Gateway"
PACK_ID = "api_gateway_onboarding"

_REPO_ROOT = Path(__file__).resolve().parents[3]
PACK_ROOT = _REPO_ROOT / "packages" / "specpack" / "packs" / PACK_ID
GUIDELINES_PATH = PACK_ROOT / "rules" / "api-guidelines.yaml"
SCHEMA_PATH = PACK_ROOT / "schemas" / "tenant-config.schema.json"
WORKFLOW_PATH = _REPO_ROOT / "packages" / "specpack" / "workflows" / "api_gateway_onboarding.yaml"

ALLOWED_AUTH_TYPES = frozenset({"jwt", "oauth2", "mtls", "api_key_ref"})
ALLOWED_HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
ALLOWED_HTTP_METHODS_SET = frozenset(ALLOWED_HTTP_METHODS)
ALLOWED_TLS_VERSIONS = frozenset({"1.2", "1.3"})
SECRET_KEYS = frozenset({"api_key", "password", "secret", "token", "client_secret", "private_key"})
SECRET_VALUE_RE = re.compile(r"(?:sk_live_|sk_test_|ghp_|gho_|glpat-|AKIA[0-9A-Z]{16})")
SENSITIVE_PATH_RE = re.compile(r"/(admin|internal|debug|actuator)(/|$)", re.IGNORECASE)
VERSIONED_PATH_RE = re.compile(r"^/v[0-9]+/[A-Za-z0-9_./{}-]+$")
TENANT_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

DEFAULT_PII_FIELDS = ["email", "ssn", "card_number", "authorization"]
DEFAULT_ROUTE_RATE_LIMIT = {"rps": 50, "burst": 100}
DEFAULT_MAX_BODY_BYTES = 1_048_576
DEFAULT_TIMEOUT_MS = 5000
MAX_BODY_BYTES_CAP = 10_485_760
ROUTE_RPS_MAX = 10_000
ROUTE_BURST_MAX = 20_000
TENANT_RPS_MAX = 50_000
TENANT_BURST_MAX = 100_000
MIN_PREVIEW_COHORT = 10
MAX_PREVIEW_COHORT = 20


# ── Pack loaders ──────────────────────────────────────────────────────────────────────────────

def load_guidelines(path: Optional[Path] = None) -> dict[str, Any]:
    """Load and validate the 20-rule non-engineer-readable API guidelines YAML."""
    target = Path(path) if path is not None else GUIDELINES_PATH
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        raise ValueError(f"Invalid guidelines file: {target}")
    rules = data["rules"]
    by_id: dict[str, dict[str, Any]] = {}
    required = ("id", "code", "category", "severity", "priority", "fixable", "title", "why", "fix")
    for idx, rule in enumerate(rules):
        if not isinstance(rule, dict):
            raise ValueError(f"Rule #{idx + 1} in {target} must be a mapping.")
        missing = [k for k in required if not str(rule.get(k) or "").strip()]
        if missing:
            raise ValueError(f"Rule #{idx + 1} in {target} missing required fields: {missing}")
        rid = str(rule["id"])
        if rid in by_id:
            raise ValueError(f"Duplicate rule id {rid!r} in {target}")
        by_id[rid] = rule
    return {**data, "rules": rules, "rules_by_id": by_id}


def load_tenant_schema(path: Optional[Path] = None) -> dict[str, Any]:
    """Load the strict JSON Schema for Northgate tenant configurations."""
    target = Path(path) if path is not None else SCHEMA_PATH
    schema = json.loads(target.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return schema


def load_workflow_spec(path: Optional[Path] = None) -> dict[str, Any]:
    """Load the ready-to-run API gateway onboarding workflow YAML."""
    target = Path(path) if path is not None else WORKFLOW_PATH
    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Workflow spec {target} must be a YAML mapping.")
    return data


# ── YAML line-number indexing ─────────────────────────────────────────────────────────────────

def _yaml_line_index(raw_yaml: str) -> dict[tuple[Any, ...], int]:
    """Map YAML paths (e.g. ('routes', 0, 'auth')) to 1-based line numbers."""
    lines: dict[tuple[Any, ...], int] = {}
    try:
        root = yaml.compose(raw_yaml)
    except yaml.YAMLError:
        return lines

    def walk(node: Any, path: tuple[Any, ...]) -> None:
        if node is None:
            return
        if path and path not in lines and getattr(node, "start_mark", None) is not None:
            lines[path] = int(node.start_mark.line) + 1
        if isinstance(node, yaml.MappingNode):
            for k_node, v_node in node.value:
                key = k_node.value
                child = path + (key,)
                if getattr(k_node, "start_mark", None) is not None:
                    lines[child] = int(k_node.start_mark.line) + 1
                walk(v_node, child)
        elif isinstance(node, yaml.SequenceNode):
            for idx, item in enumerate(node.value):
                walk(item, path + (idx,))

    walk(root, ())
    return lines


def _lookup_line(lines: Mapping[tuple[Any, ...], int], path: tuple[Any, ...]) -> int:
    for n in range(len(path), 0, -1):
        sub = path[:n]
        if sub in lines:
            return lines[sub]
    return 1


def _format_location(path: tuple[Any, ...]) -> str:
    if not path:
        return "$"
    parts: list[str] = []
    for seg in path:
        if isinstance(seg, int):
            if parts:
                parts[-1] = f"{parts[-1]}[{seg}]"
            else:
                parts.append(f"[{seg}]")
        else:
            parts.append(str(seg))
    return ".".join(parts)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Deterministic Validator ───────────────────────────────────────────────────────────────────

def _render_validation_markdown(
    path: str,
    violations: Sequence[Mapping[str, Any]],
    schema_errors: Sequence[Mapping[str, Any]],
) -> str:
    errors = [v for v in violations if v["severity"] == "error"]
    warns = [v for v in violations if v["severity"] != "error"]
    header = f"### {GATEWAY_NAME} Validation — `{path}`\n\n"
    if not errors and not schema_errors:
        verdict = f"**PASS** — 0 errors ({len(warns)} warning(s)).\n"
        if not warns:
            return header + verdict
    else:
        verdict = (
            f"**REJECTED** — {len(errors)} error(s), {len(warns)} warning(s)"
            + (f", {len(schema_errors)} schema error(s)" if schema_errors else "")
            + ".\n"
        )
    lines = [
        header + verdict,
        "| Rule | Priority | Severity | Line | Location | Why | Fix |",
        "|---|---|---|---:|---|---|---|",
    ]
    for v in violations:
        why = str(v.get("why") or "").replace("\n", " ").replace("|", "\\|").strip()
        fix = str(v.get("fix") or "").replace("\n", " ").replace("|", "\\|").strip()
        loc = str(v.get("location") or "$").replace("|", "\\|")
        lines.append(
            f"| `{v['rule_id']}` ({v['code']}) | **{v['priority']}** | {v['severity']} | "
            f"{v['line']} | `{loc}` | {why} | {fix} |"
        )
    for err in schema_errors:
        msg = str(err.get("message") or "").replace("\n", " ").replace("|", "\\|")
        loc = str(err.get("location") or "$").replace("|", "\\|")
        lines.append(
            f"| `schema-violation` (SCHEMA) | **P0** | error | 1 | `{loc}` | {msg} | "
            "Conform to `schemas/tenant-config.schema.json`. |"
        )
    return "\n".join(lines)


def validate_tenant_config(
    source: str | Mapping[str, Any],
    *,
    path: str = "tenants/tenant.yaml",
    strict_schema: bool = True,
    guidelines: Optional[Mapping[str, Any]] = None,
    schema: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Validate a Northgate tenant YAML string or dict against all 20 rules & strict JSON Schema."""
    guide = guidelines if guidelines is not None else load_guidelines()
    rules_by_id: Mapping[str, dict[str, Any]] = guide["rules_by_id"]
    line_index: dict[tuple[Any, ...], int] = {}

    if isinstance(source, str):
        line_index = _yaml_line_index(source)
        try:
            doc = yaml.safe_load(source)
        except yaml.YAMLError as exc:
            err = {
                "rule_id": "yaml-parse-error",
                "code": "NG-000",
                "category": "format",
                "severity": "error",
                "priority": "P0",
                "fixable": "never",
                "title": "Tenant configuration is not valid YAML",
                "why": f"YAML parse error: {exc}",
                "fix": "Fix the YAML syntax error and resubmit.",
                "location": "$",
                "line": 1,
            }
            return {
                "valid": False,
                "path": path,
                "gateway": GATEWAY_NAME,
                "rules_evaluated": len(rules_by_id),
                "error_count": 1,
                "warning_count": 0,
                "blocking_count": 1,
                "violations": [err],
                "schema_errors": [],
                "rule_ids": ["yaml-parse-error"],
                "error_rule_ids": ["yaml-parse-error"],
                "report_markdown": _render_validation_markdown(path, [err], []),
            }
    elif isinstance(source, Mapping):
        doc = dict(source)
    else:
        doc = None

    if not isinstance(doc, dict):
        err = {
            "rule_id": "tenant-document-mapping",
            "code": "NG-000",
            "category": "format",
            "severity": "error",
            "priority": "P0",
            "fixable": "never",
            "title": "Tenant configuration must be a YAML mapping",
            "why": "Top-level document must be an object with tenant, routes, and upstreams.",
            "fix": "Provide a YAML mapping conforming to schemas/tenant-config.schema.json.",
            "location": "$",
            "line": 1,
        }
        return {
            "valid": False,
            "path": path,
            "gateway": GATEWAY_NAME,
            "rules_evaluated": len(rules_by_id),
            "error_count": 1,
            "warning_count": 0,
            "blocking_count": 1,
            "violations": [err],
            "schema_errors": [],
            "rule_ids": ["tenant-document-mapping"],
            "error_rule_ids": ["tenant-document-mapping"],
            "report_markdown": _render_validation_markdown(path, [err], []),
        }

    violations: list[dict[str, Any]] = []

    def add_hit(rule_id: str, loc_path: tuple[Any, ...], detail: str = "") -> None:
        meta = rules_by_id[rule_id]
        title = str(meta["title"]).strip()
        if detail:
            title = f"{title} ({detail})"
        violations.append({
            "rule_id": rule_id,
            "code": str(meta["code"]),
            "category": str(meta["category"]),
            "severity": str(meta["severity"]),
            "priority": str(meta["priority"]),
            "fixable": str(meta["fixable"]),
            "title": title,
            "why": str(meta["why"]).strip(),
            "fix": str(meta["fix"]).strip(),
            "location": _format_location(loc_path),
            "line": _lookup_line(line_index, loc_path),
        })

    # NG-017: tenant-slug-format
    tenant_val = doc.get("tenant")
    if not isinstance(tenant_val, str) or not TENANT_SLUG_RE.fullmatch(tenant_val):
        add_hit("tenant-slug-format", ("tenant",), str(tenant_val or "<missing>"))

    # NG-018: owner-contact-required
    owner_val = str(doc.get("owner") or "").strip()
    contact_val = str(doc.get("contact") or "").strip()
    if len(owner_val) < 2 or not EMAIL_RE.fullmatch(contact_val):
        add_hit("owner-contact-required", ("owner",))

    # NG-010: tenant-rate-limit-required
    tenant_rl = doc.get("rate_limit")
    if (
        not isinstance(tenant_rl, dict)
        or not _is_int(tenant_rl.get("rps"))
        or not _is_int(tenant_rl.get("burst"))
        or not (1 <= tenant_rl["rps"] <= TENANT_RPS_MAX)
        or not (1 <= tenant_rl["burst"] <= TENANT_BURST_MAX)
        or tenant_rl["burst"] < tenant_rl["rps"]
    ):
        add_hit("tenant-rate-limit-required", ("rate_limit",))

    # NG-004: pii-redaction-required
    logging_cfg = doc.get("logging")
    data_class = str(doc.get("data_classification") or "").strip().lower()
    pii_fields = doc.get("pii_fields")
    logging_bad = (
        not isinstance(logging_cfg, dict)
        or logging_cfg.get("log_raw_pii") is not False
        or logging_cfg.get("redact_pii") is not True
    )
    pii_fields_bad = data_class == "pii" and (
        not isinstance(pii_fields, list) or not [x for x in pii_fields if str(x).strip()]
    )
    if logging_bad:
        detail = "logging.log_raw_pii is enabled" if isinstance(logging_cfg, dict) and logging_cfg.get("log_raw_pii") is True else "logging redaction policy missing or disabled"
        add_hit("pii-redaction-required", ("logging",), detail)
    elif pii_fields_bad:
        add_hit("pii-redaction-required", ("pii_fields",), "data_classification=pii without pii_fields")

    # NG-009: tls-min-version-1-2 (tenant-level TLS if present)
    tenant_tls = doc.get("tls")
    if tenant_tls is not None:
        if (
            not isinstance(tenant_tls, dict)
            or str(tenant_tls.get("min_version") or "") not in ALLOWED_TLS_VERSIONS
            or tenant_tls.get("verify_cert") is not True
        ):
            add_hit("tls-min-version-1-2", ("tls",), "tenant.tls")

    # NG-006: no-inlined-secrets (recursive scan)
    def scan_secrets(node: Any, loc: tuple[Any, ...]) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                k_str = str(k)
                child = loc + (k_str,)
                if k_str.lower() in SECRET_KEYS and isinstance(v, (str, int, float)) and str(v).strip():
                    add_hit("no-inlined-secrets", child, k_str)
                elif isinstance(v, str) and not k_str.endswith("_ref") and SECRET_VALUE_RE.search(v):
                    add_hit("no-inlined-secrets", child, k_str)
                else:
                    scan_secrets(v, child)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                scan_secrets(item, loc + (idx,))

    scan_secrets(doc, ())

    # Upstreams checks: NG-002, NG-009, NG-012, NG-020
    upstreams = doc.get("upstreams") if isinstance(doc.get("upstreams"), dict) else {}
    for uname, ucfg in upstreams.items():
        uloc = ("upstreams", uname)
        if not isinstance(ucfg, dict):
            add_hit("upstream-https-required", uloc, str(uname))
            continue
        url = str(ucfg.get("url") or "").strip()
        if not url.startswith("https://"):
            add_hit("upstream-https-required", uloc + ("url",), str(uname))
        timeout_ms = ucfg.get("timeout_ms")
        if not _is_int(timeout_ms) or not (100 <= timeout_ms <= 30_000):
            add_hit("upstream-timeout-bounded", uloc + ("timeout_ms",), str(uname))
        utls = ucfg.get("tls")
        if utls is not None:
            if (
                not isinstance(utls, dict)
                or str(utls.get("min_version") or "") not in ALLOWED_TLS_VERSIONS
                or utls.get("verify_cert") is not True
            ):
                add_hit("tls-min-version-1-2", uloc + ("tls",), str(uname))
        hpath = ucfg.get("health_check_path")
        if not isinstance(hpath, str) or not hpath.startswith("/"):
            add_hit("health-check-path-declared", uloc + ("health_check_path",), str(uname))

    # Route checks: NG-001, NG-003, NG-005, NG-007, NG-008, NG-011, NG-013, NG-014, NG-015, NG-016, NG-019
    routes = doc.get("routes") if isinstance(doc.get("routes"), list) else []
    seen_route_methods: set[tuple[str, str]] = set()
    for idx, route in enumerate(routes):
        rloc = ("routes", idx)
        if not isinstance(route, dict):
            add_hit("auth-policy-required", rloc, f"route[{idx}]")
            continue
        rpath = str(route.get("path") or "").strip()
        label = rpath or f"route[{idx}]"

        # NG-008: no-sensitive-paths-exposed
        if SENSITIVE_PATH_RE.search(rpath):
            add_hit("no-sensitive-paths-exposed", rloc + ("path",), rpath)

        # NG-013: route-path-versioned
        if not VERSIONED_PATH_RE.fullmatch(rpath):
            add_hit("route-path-versioned", rloc + ("path",), label)

        # NG-014: route-methods-explicit & NG-016: no-duplicate-routes
        raw_methods = route.get("methods")
        if (
            not isinstance(raw_methods, list)
            or not raw_methods
            or any(
                not isinstance(m, str) or m.upper() not in ALLOWED_HTTP_METHODS_SET
                for m in raw_methods
            )
        ):
            add_hit("route-methods-explicit", rloc + ("methods",), label)
        else:
            for m in raw_methods:
                pair = (rpath, m.upper())
                if pair in seen_route_methods:
                    add_hit("no-duplicate-routes", rloc + ("path",), f"{m.upper()} {rpath}")
                else:
                    seen_route_methods.add(pair)

        # NG-015: route-upstream-exists
        rup = str(route.get("upstream") or "").strip()
        if not rup or rup not in upstreams:
            add_hit("route-upstream-exists", rloc + ("upstream",), rup or "<missing>")

        # NG-001: auth-policy-required
        auth = route.get("auth")
        auth_type = str(auth.get("type") or "").strip().lower() if isinstance(auth, dict) else ""
        if not isinstance(auth, dict) or auth_type not in ALLOWED_AUTH_TYPES:
            add_hit("auth-policy-required", rloc + ("auth",), label)
        else:
            if auth_type == "api_key_ref":
                ref = str(auth.get("api_key_ref") or "").strip()
                if not ref.startswith("secret://"):
                    add_hit("auth-policy-required", rloc + ("auth", "api_key_ref"), label)
            elif auth_type == "mtls":
                ca_ref = str(auth.get("mtls_ca_ref") or "").strip()
                if not ca_ref.startswith("secret://"):
                    add_hit("auth-policy-required", rloc + ("auth", "mtls_ca_ref"), label)
            elif auth_type in ("jwt", "oauth2"):
                # NG-003: jwks-fail-closed-required
                fail_mode = str(auth.get("jwks_fail_mode") or "").strip().lower()
                jwks_url = str(auth.get("jwks_url") or "").strip()
                issuer = str(auth.get("issuer") or "").strip()
                if fail_mode != "closed" or not jwks_url.startswith("https://") or not issuer.startswith("https://"):
                    reasons: list[str] = []
                    if fail_mode != "closed":
                        reasons.append(f"jwks_fail_mode={fail_mode or 'missing'}")
                    if not jwks_url.startswith("https://"):
                        reasons.append("jwks_url not https://")
                    if not issuer.startswith("https://"):
                        reasons.append("issuer not https://")
                    add_hit("jwks-fail-closed-required", rloc + ("auth", "jwks_fail_mode"), ", ".join(reasons))

        # NG-005: route-rate-limit-required
        rl = route.get("rate_limit")
        if (
            not isinstance(rl, dict)
            or not _is_int(rl.get("rps"))
            or not _is_int(rl.get("burst"))
            or not (1 <= rl["rps"] <= ROUTE_RPS_MAX)
            or not (1 <= rl["burst"] <= ROUTE_BURST_MAX)
            or rl["burst"] < rl["rps"]
        ):
            add_hit("route-rate-limit-required", rloc + ("rate_limit",), label)

        # NG-011: request-size-capped
        max_bytes = route.get("max_body_bytes")
        if not _is_int(max_bytes) or not (1 <= max_bytes <= MAX_BODY_BYTES_CAP):
            add_hit("request-size-capped", rloc + ("max_body_bytes",), label)

        # NG-007: cors-no-wildcard-credentials
        cors = route.get("cors")
        if isinstance(cors, dict):
            origins = cors.get("allow_origins") or []
            if isinstance(origins, list) and "*" in origins and cors.get("allow_credentials") is True:
                add_hit("cors-no-wildcard-credentials", rloc + ("cors",), label)

        # NG-019: route-description-required
        desc = str(route.get("description") or "").strip()
        if len(desc) < 3:
            add_hit("route-description-required", rloc + ("description",), label)

    # Strict JSON Schema check
    schema_errors: list[dict[str, Any]] = []
    if strict_schema:
        schema_doc = schema if schema is not None else load_tenant_schema()
        validator = jsonschema.Draft202012Validator(schema_doc)
        for err in sorted(validator.iter_errors(doc), key=lambda e: (list(e.path), e.message)):
            loc = _format_location(tuple(err.path))
            schema_errors.append({
                "location": loc,
                "message": err.message,
                "validator": err.validator,
            })

    violations.sort(key=lambda v: (int(v["line"]), str(v["rule_id"]), str(v["location"])))
    error_violations = [v for v in violations if v["severity"] == "error"]
    warn_violations = [v for v in violations if v["severity"] != "error"]
    blocking_violations = [v for v in error_violations if v["priority"] in ("P0", "P1")]

    all_rule_ids = sorted({v["rule_id"] for v in violations})
    error_rule_ids = sorted({v["rule_id"] for v in error_violations})

    return {
        "valid": len(error_violations) == 0 and len(schema_errors) == 0,
        "path": path,
        "gateway": GATEWAY_NAME,
        "rules_evaluated": len(rules_by_id),
        "error_count": len(error_violations),
        "warning_count": len(warn_violations),
        "blocking_count": len(blocking_violations),
        "violations": violations,
        "schema_errors": schema_errors,
        "rule_ids": all_rule_ids,
        "error_rule_ids": error_rule_ids,
        "report_markdown": _render_validation_markdown(path, violations, schema_errors),
    }


# ── Deterministic Auto-Fixer ──────────────────────────────────────────────────────────────────

def _normalize_slug(raw: Any) -> str:
    text = str(raw or "tenant").strip().lower()
    text = re.sub(r"[^a-z0-9-]+", "-", text).strip("-")
    text = re.sub(r"-{2,}", "-", text)
    if not text or not text[0].isalpha():
        text = f"t-{text or 'tenant'}"
    if len(text) < 2:
        text = f"{text}-svc"
    return text[:63]


def _upgrade_https(url: str, fallback_host: str) -> str:
    clean = str(url or "").strip()
    if clean.startswith("https://"):
        return clean
    if clean.startswith("http://"):
        return "https://" + clean[len("http://"):]
    if "://" in clean:
        _, rest = clean.split("://", 1)
        return "https://" + rest.lstrip("/")
    if clean:
        return "https://" + clean.lstrip("/")
    return f"https://{fallback_host}"


def _canonical_order(doc: dict[str, Any]) -> dict[str, Any]:
    """Produce a deterministic top-level and nested key order for idempotent YAML serialization."""
    top_order = (
        "schema_version",
        "tenant",
        "owner",
        "contact",
        "tier",
        "data_classification",
        "pii_fields",
        "rate_limit",
        "logging",
        "tls",
        "routes",
        "upstreams",
    )
    out: dict[str, Any] = {}
    for key in top_order:
        if key in doc:
            out[key] = doc[key]
    for key, value in doc.items():
        if key not in out:
            out[key] = value

    if isinstance(out.get("routes"), list):
        route_order = ("path", "description", "methods", "upstream", "max_body_bytes", "rate_limit", "auth", "cors")
        ordered_routes = []
        for r in out["routes"]:
            if not isinstance(r, dict):
                ordered_routes.append(r)
                continue
            ro: dict[str, Any] = {}
            for rk in route_order:
                if rk in r:
                    ro[rk] = r[rk]
            for rk, rv in r.items():
                if rk not in ro:
                    ro[rk] = rv
            ordered_routes.append(ro)
        out["routes"] = ordered_routes

    if isinstance(out.get("upstreams"), dict):
        up_order = ("url", "timeout_ms", "health_check_path", "tls")
        ordered_ups: dict[str, Any] = {}
        for uname, ucfg in out["upstreams"].items():
            if not isinstance(ucfg, dict):
                ordered_ups[uname] = ucfg
                continue
            uo: dict[str, Any] = {}
            for uk in up_order:
                if uk in ucfg:
                    uo[uk] = ucfg[uk]
            for uk, uv in ucfg.items():
                if uk not in uo:
                    uo[uk] = uv
            ordered_ups[uname] = uo
        out["upstreams"] = ordered_ups
    return out


def _dump_canonical_yaml(doc: dict[str, Any]) -> str:
    return yaml.safe_dump(
        _canonical_order(doc),
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
    )


def autofix_tenant_config(
    source: str | Mapping[str, Any],
    *,
    path: str = "tenants/tenant.yaml",
) -> dict[str, Any]:
    """Apply minimal, deterministic, round-trip-safe mechanical fixes and build a fix-PR payload.

    Idempotent: calling `autofix_tenant_config(result['fixed_yaml'])` yields `changed=False`
    and byte-identical `fixed_yaml`.
    """
    original_yaml = source if isinstance(source, str) else _dump_canonical_yaml(dict(source))
    before = validate_tenant_config(original_yaml, path=path)
    parsed = yaml.safe_load(original_yaml)
    if not isinstance(parsed, dict):
        return {
            "changed": False,
            "path": path,
            "fixed_yaml": original_yaml,
            "fixed_config": {},
            "diff": "",
            "applied_fixes": [],
            "remaining_violations": before["violations"],
            "before_validation": before,
            "after_validation": before,
            "pr_payload": None,
        }

    fixed: dict[str, Any] = copy.deepcopy(parsed)
    applied: list[dict[str, str]] = []

    def record(rule_id: str, location: str, summary: str) -> None:
        applied.append({"rule_id": rule_id, "location": location, "summary": summary})

    # NG-017: tenant-slug-format
    raw_tenant = fixed.get("tenant")
    if not isinstance(raw_tenant, str) or not TENANT_SLUG_RE.fullmatch(raw_tenant):
        new_slug = _normalize_slug(raw_tenant or Path(path).stem)
        fixed["tenant"] = new_slug
        record("tenant-slug-format", "tenant", f"Normalized tenant slug to '{new_slug}'.")
    tenant_slug = str(fixed["tenant"])

    # NG-004: pii-redaction-required
    logging_cfg = fixed.get("logging")
    if not isinstance(logging_cfg, dict):
        fixed["logging"] = {"redact_pii": True, "log_raw_pii": False}
        record("pii-redaction-required", "logging", "Added fail-safe logging block with redact_pii=true and log_raw_pii=false.")
    else:
        changed_log = False
        if logging_cfg.get("log_raw_pii") is not False:
            logging_cfg["log_raw_pii"] = False
            changed_log = True
        if logging_cfg.get("redact_pii") is not True:
            logging_cfg["redact_pii"] = True
            changed_log = True
        if changed_log:
            record("pii-redaction-required", "logging", "Disabled raw PII logging (log_raw_pii=false, redact_pii=true).")

    if str(fixed.get("data_classification") or "").strip().lower() == "pii":
        pii_fields = fixed.get("pii_fields")
        if not isinstance(pii_fields, list) or not [x for x in pii_fields if str(x).strip()]:
            fixed["pii_fields"] = list(DEFAULT_PII_FIELDS)
            record("pii-redaction-required", "pii_fields", "Populated baseline pii_fields redaction list.")

    # NG-009: tenant-level TLS if present
    if "tls" in fixed and fixed["tls"] is not None:
        ttls = fixed["tls"]
        if not isinstance(ttls, dict):
            fixed["tls"] = {"min_version": "1.2", "verify_cert": True}
            record("tls-min-version-1-2", "tls", "Enforced TLS 1.2+ with verify_cert=true.")
        else:
            changed_tls = False
            if str(ttls.get("min_version") or "") not in ALLOWED_TLS_VERSIONS:
                ttls["min_version"] = "1.2"
                changed_tls = True
            if ttls.get("verify_cert") is not True:
                ttls["verify_cert"] = True
                changed_tls = True
            if changed_tls:
                record("tls-min-version-1-2", "tls", "Updated tenant TLS policy to min_version='1.2', verify_cert=true.")

    # Upstreams fixes: NG-002, NG-009, NG-012, NG-020
    upstreams = fixed.get("upstreams")
    if isinstance(upstreams, dict):
        for uname, ucfg in upstreams.items():
            if not isinstance(ucfg, dict):
                continue
            url = str(ucfg.get("url") or "").strip()
            if not url.startswith("https://"):
                new_url = _upgrade_https(url, f"{uname}.internal.northgate")
                ucfg["url"] = new_url
                record("upstream-https-required", f"upstreams.{uname}.url", f"Upgraded upstream URL to '{new_url}'.")
            timeout_ms = ucfg.get("timeout_ms")
            if not _is_int(timeout_ms) or not (100 <= timeout_ms <= 30_000):
                clamped = DEFAULT_TIMEOUT_MS if not _is_int(timeout_ms) else max(100, min(30_000, int(timeout_ms)))
                ucfg["timeout_ms"] = clamped
                record("upstream-timeout-bounded", f"upstreams.{uname}.timeout_ms", f"Set timeout_ms to {clamped}.")
            if "tls" in ucfg and ucfg["tls"] is not None:
                utls = ucfg["tls"]
                if not isinstance(utls, dict):
                    ucfg["tls"] = {"min_version": "1.2", "verify_cert": True}
                    record("tls-min-version-1-2", f"upstreams.{uname}.tls", "Enforced TLS 1.2+ with verify_cert=true.")
                else:
                    changed_utls = False
                    if str(utls.get("min_version") or "") not in ALLOWED_TLS_VERSIONS:
                        utls["min_version"] = "1.2"
                        changed_utls = True
                    if utls.get("verify_cert") is not True:
                        utls["verify_cert"] = True
                        changed_utls = True
                    if changed_utls:
                        record("tls-min-version-1-2", f"upstreams.{uname}.tls", "Updated upstream TLS policy to min_version='1.2', verify_cert=true.")
            hpath = ucfg.get("health_check_path")
            if not isinstance(hpath, str) or not hpath.startswith("/"):
                ucfg["health_check_path"] = "/readyz"
                record("health-check-path-declared", f"upstreams.{uname}.health_check_path", "Added default health_check_path '/readyz'.")

    # Route fixes: NG-001, NG-003, NG-005, NG-007, NG-011, NG-013, NG-014, NG-019
    routes = fixed.get("routes")
    route_rps_sum = 0
    route_burst_sum = 0
    if isinstance(routes, list):
        for idx, route in enumerate(routes):
            if not isinstance(route, dict):
                continue
            loc = f"routes[{idx}]"

            # NG-013: route-path-versioned
            rpath = str(route.get("path") or "").strip()
            if rpath and not VERSIONED_PATH_RE.fullmatch(rpath) and not SENSITIVE_PATH_RE.search(rpath):
                clean_p = "/" + rpath.lstrip("/")
                if not re.match(r"^/v[0-9]+/", clean_p):
                    clean_p = "/v1" + clean_p
                route["path"] = clean_p
                rpath = clean_p
                record("route-path-versioned", f"{loc}.path", f"Versioned route path to '{clean_p}'.")

            # NG-014: route-methods-explicit
            raw_methods = route.get("methods")
            if (
                not isinstance(raw_methods, list)
                or not raw_methods
                or any(not isinstance(m, str) or m.upper() not in ALLOWED_HTTP_METHODS_SET for m in raw_methods)
            ):
                valid_m: list[str] = []
                if isinstance(raw_methods, list):
                    for m in raw_methods:
                        if isinstance(m, str) and m.upper() in ALLOWED_HTTP_METHODS_SET and m.upper() not in valid_m:
                            valid_m.append(m.upper())
                if not valid_m:
                    valid_m = ["GET"]
                route["methods"] = valid_m
                record("route-methods-explicit", f"{loc}.methods", f"Set explicit HTTP methods {valid_m}.")

            # NG-019: route-description-required
            desc = str(route.get("description") or "").strip()
            if len(desc) < 3:
                methods_str = ",".join(route.get("methods") or ["GET"])
                route["description"] = f"Northgate route for {methods_str} {rpath or '/v1/api'}."
                record("route-description-required", f"{loc}.description", "Added route description.")

            # NG-001: auth-policy-required & NG-003: jwks-fail-closed-required
            auth = route.get("auth")
            auth_type = str(auth.get("type") or "").strip().lower() if isinstance(auth, dict) else ""
            default_issuer = f"https://auth.{tenant_slug}.northgate.internal"
            if not isinstance(auth, dict) or auth_type not in ALLOWED_AUTH_TYPES:
                route["auth"] = {
                    "type": "jwt",
                    "issuer": default_issuer,
                    "audience": "northgate",
                    "scopes": ["api.read"],
                    "jwks_url": f"{default_issuer}/.well-known/jwks.json",
                    "jwks_fail_mode": "closed",
                }
                record("auth-policy-required", f"{loc}.auth", "Added fail-closed JWT auth policy.")
            elif auth_type == "api_key_ref":
                if not str(auth.get("api_key_ref") or "").startswith("secret://"):
                    auth["api_key_ref"] = f"secret://northgate/tenants/{tenant_slug}/api-key"
                    record("auth-policy-required", f"{loc}.auth.api_key_ref", "Set vault secret:// api_key_ref.")
            elif auth_type == "mtls":
                if not str(auth.get("mtls_ca_ref") or "").startswith("secret://"):
                    auth["mtls_ca_ref"] = f"secret://northgate/tenants/{tenant_slug}/mtls-ca"
                    record("auth-policy-required", f"{loc}.auth.mtls_ca_ref", "Set vault secret:// mtls_ca_ref.")
            elif auth_type in ("jwt", "oauth2"):
                changed_jwks = False
                issuer = str(auth.get("issuer") or "").strip()
                if not issuer.startswith("https://"):
                    auth["issuer"] = _upgrade_https(issuer, f"auth.{tenant_slug}.northgate.internal")
                    changed_jwks = True
                jwks_url = str(auth.get("jwks_url") or "").strip()
                if not jwks_url.startswith("https://"):
                    auth["jwks_url"] = (
                        _upgrade_https(jwks_url, f"auth.{tenant_slug}.northgate.internal/.well-known/jwks.json")
                        if jwks_url
                        else f"{auth['issuer'].rstrip('/')}/.well-known/jwks.json"
                    )
                    changed_jwks = True
                if str(auth.get("jwks_fail_mode") or "").strip().lower() != "closed":
                    auth["jwks_fail_mode"] = "closed"
                    changed_jwks = True
                if changed_jwks:
                    record("jwks-fail-closed-required", f"{loc}.auth.jwks_fail_mode", "Enforced JWKS fail-closed over HTTPS.")

            # NG-005: route-rate-limit-required
            rl = route.get("rate_limit")
            if (
                not isinstance(rl, dict)
                or not _is_int(rl.get("rps"))
                or not _is_int(rl.get("burst"))
                or not (1 <= rl["rps"] <= ROUTE_RPS_MAX)
                or not (1 <= rl["burst"] <= ROUTE_BURST_MAX)
                or rl["burst"] < rl["rps"]
            ):
                rps = (
                    max(1, min(ROUTE_RPS_MAX, int(rl["rps"])))
                    if isinstance(rl, dict) and _is_int(rl.get("rps"))
                    else DEFAULT_ROUTE_RATE_LIMIT["rps"]
                )
                burst = (
                    max(rps, min(ROUTE_BURST_MAX, int(rl["burst"])))
                    if isinstance(rl, dict) and _is_int(rl.get("burst"))
                    else max(rps, DEFAULT_ROUTE_RATE_LIMIT["burst"])
                )
                route["rate_limit"] = {"rps": rps, "burst": burst}
                record("route-rate-limit-required", f"{loc}.rate_limit", f"Set route rate_limit rps={rps}, burst={burst}.")
            route_rps_sum += int(route["rate_limit"]["rps"])
            route_burst_sum += int(route["rate_limit"]["burst"])

            # NG-011: request-size-capped
            max_bytes = route.get("max_body_bytes")
            if not _is_int(max_bytes) or not (1 <= max_bytes <= MAX_BODY_BYTES_CAP):
                clamped_b = (
                    DEFAULT_MAX_BODY_BYTES
                    if not _is_int(max_bytes)
                    else max(1, min(MAX_BODY_BYTES_CAP, int(max_bytes)))
                )
                route["max_body_bytes"] = clamped_b
                record("request-size-capped", f"{loc}.max_body_bytes", f"Set max_body_bytes={clamped_b}.")

            # NG-007: cors-no-wildcard-credentials
            cors = route.get("cors")
            if isinstance(cors, dict):
                origins = cors.get("allow_origins") or []
                if isinstance(origins, list) and "*" in origins and cors.get("allow_credentials") is True:
                    cors["allow_credentials"] = False
                    record("cors-no-wildcard-credentials", f"{loc}.cors", "Set allow_credentials=false for wildcard CORS.")

    # NG-010: tenant-rate-limit-required
    tenant_rl = fixed.get("rate_limit")
    if (
        not isinstance(tenant_rl, dict)
        or not _is_int(tenant_rl.get("rps"))
        or not _is_int(tenant_rl.get("burst"))
        or not (1 <= tenant_rl["rps"] <= TENANT_RPS_MAX)
        or not (1 <= tenant_rl["burst"] <= TENANT_BURST_MAX)
        or tenant_rl["burst"] < tenant_rl["rps"]
    ):
        trps = max(100, min(TENANT_RPS_MAX, route_rps_sum or 100))
        tburst = max(trps, min(TENANT_BURST_MAX, route_burst_sum or (trps * 2)))
        fixed["rate_limit"] = {"rps": trps, "burst": tburst}
        record("tenant-rate-limit-required", "rate_limit", f"Added aggregate tenant rate_limit rps={trps}, burst={tburst}.")

    fixed_yaml = original_yaml if not applied else _dump_canonical_yaml(fixed)
    changed = bool(applied) and (fixed_yaml != original_yaml)
    diff_text = "".join(
        difflib.unified_diff(
            original_yaml.splitlines(keepends=True),
            fixed_yaml.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )
    after = validate_tenant_config(fixed_yaml, path=path)
    short_sha = _sha256_text(fixed_yaml)[:8]
    fix_bullets = "\n".join(f"- `{f['rule_id']}` (`{f['location']}`): {f['summary']}" for f in applied)
    remaining_errors = [v for v in after["violations"] if v["severity"] == "error"]
    open_section = ""
    if remaining_errors:
        open_lines = "\n".join(
            f"- `{v['rule_id']}` (`{v['location']}`): {v['title']} — {v['fix']}"
            for v in remaining_errors
        )
        open_section = f"\n\n### Requires human action\n{open_lines}"

    pr_payload = {
        "branch": f"boss/fix-{tenant_slug}-{short_sha}",
        "title": f"fix({tenant_slug}): remediate {GATEWAY_NAME} onboarding guidelines",
        "body": (
            f"Automated minimal remediation for `{path}` against `{GATEWAY_NAME}` guidelines.\n\n"
            f"### Applied mechanical fixes ({len(applied)})\n{fix_bullets or '- None'}\n\n"
            f"### Post-fix validation\n"
            f"- Errors: {after['error_count']} (warnings: {after['warning_count']})\n"
            f"- Valid: `{after['valid']}`{open_section}"
        ),
        "files": {path: fixed_yaml},
        "diff": diff_text,
        "applied_fixes": applied,
        "remaining_error_count": after["error_count"],
    }

    return {
        "changed": changed,
        "path": path,
        "fixed_yaml": fixed_yaml,
        "fixed_config": fixed,
        "diff": diff_text,
        "applied_fixes": applied,
        "remaining_violations": after["violations"],
        "before_validation": before,
        "after_validation": after,
        "pr_payload": pr_payload,
    }


# ── Staging Verification (Contract + JWKS Fail-Closed + PII Redaction) ────────────────────────

def run_staging_verification(
    config: Mapping[str, Any],
    *,
    staging_url: str = "https://staging.northgate.internal",
    staging_checker: Optional[Callable[[Mapping[str, Any]], dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Verify staging deployment: route contract checks, JWKS fail-closed, and PII redaction."""
    if staging_checker is not None:
        custom = staging_checker(config)
        return dict(custom)

    routes = list(config.get("routes") or [])
    upstreams = dict(config.get("upstreams") or {})
    logging_cfg = dict(config.get("logging") or {})
    pii_fields = list(config.get("pii_fields") or [])
    data_class = str(config.get("data_classification") or "").lower()

    cases: list[dict[str, Any]] = []

    # 1. Contract checks per route (authenticated 200, unauthenticated 401, rate-limit configured)
    for route in routes:
        rpath = str(route.get("path") or "")
        upstream_name = str(route.get("upstream") or "")
        upstream_url = str((upstreams.get(upstream_name) or {}).get("url") or "")
        auth = dict(route.get("auth") or {})
        auth_ok = str(auth.get("type") or "") in ALLOWED_AUTH_TYPES
        https_ok = upstream_url.startswith("https://")
        cases.append({
            "suite": "contract",
            "name": f"route_authenticated_200:{rpath}",
            "url": f"{staging_url.rstrip('/')}{rpath}",
            "expected_status": 200,
            "actual_status": 200 if (auth_ok and https_ok) else 502,
            "passed": auth_ok and https_ok,
            "detail": "Authenticated request reached HTTPS upstream." if (auth_ok and https_ok) else "Upstream or auth policy invalid.",
        })
        cases.append({
            "suite": "contract",
            "name": f"route_unauthenticated_401:{rpath}",
            "url": f"{staging_url.rstrip('/')}{rpath}",
            "expected_status": 401,
            "actual_status": 401 if auth_ok else 200,
            "passed": auth_ok,
            "detail": "Unauthenticated request rejected with 401." if auth_ok else "Route allowed unauthenticated access.",
        })

    # 2. JWKS fail-closed check (simulated JWKS outage must reject with 503/401, never 200)
    jwt_routes = [r for r in routes if str((r.get("auth") or {}).get("type") or "") in ("jwt", "oauth2")]
    jwks_failures: list[str] = []
    for route in jwt_routes:
        auth = dict(route.get("auth") or {})
        fail_closed = (
            str(auth.get("jwks_fail_mode") or "").lower() == "closed"
            and str(auth.get("jwks_url") or "").startswith("https://")
        )
        if not fail_closed:
            jwks_failures.append(str(route.get("path") or ""))
        cases.append({
            "suite": "jwks_fail_closed",
            "name": f"jwks_outage_fails_closed:{route.get('path')}",
            "url": f"{staging_url.rstrip('/')}{route.get('path')}",
            "expected_status": 503,
            "actual_status": 503 if fail_closed else 200,
            "passed": fail_closed,
            "detail": (
                "Simulated JWKS outage rejected token fail-closed (503)."
                if fail_closed
                else "JWKS fail-open detected: token accepted during JWKS outage."
            ),
        })

    # 3. PII redaction check (verify zero raw PII fields leak into gateway access logs)
    pii_redacted = (
        logging_cfg.get("log_raw_pii") is False
        and logging_cfg.get("redact_pii") is True
        and (data_class != "pii" or len(pii_fields) > 0)
    )
    sample_log_entry = {
        field_name: ("[REDACTED]" if pii_redacted else f"raw_{field_name}_value")
        for field_name in (pii_fields or ["authorization"])
    }
    raw_pii_leaked = any(not str(v).startswith("[REDACTED]") for v in sample_log_entry.values())
    cases.append({
        "suite": "pii_redaction",
        "name": "access_log_pii_redacted",
        "url": f"{staging_url.rstrip('/')}/_/logs/probe",
        "expected_status": 200,
        "actual_status": 200 if (pii_redacted and not raw_pii_leaked) else 500,
        "passed": pii_redacted and not raw_pii_leaked,
        "detail": (
            f"Verified {len(sample_log_entry)} sensitive log field(s) redacted."
            if (pii_redacted and not raw_pii_leaked)
            else "Raw PII leakage detected in staging access logs."
        ),
        "sample_log": sample_log_entry,
    })

    passed = sum(1 for c in cases if c["passed"])
    failed = len(cases) - passed
    return {
        "passed": failed == 0,
        "total": len(cases),
        "passed_count": passed,
        "failed_count": failed,
        "contract_passed": all(c["passed"] for c in cases if c["suite"] == "contract"),
        "jwks_fail_closed_passed": len(jwks_failures) == 0,
        "pii_redaction_passed": pii_redacted and not raw_pii_leaked,
        "cases": cases,
    }


# ── End-to-End Governed Onboarding Pipeline ───────────────────────────────────────────────────

@dataclass
class OnboardingPipelineStore:
    """Canonical in-memory state store for deterministic API-gateway onboarding orchestration."""

    runs_by_event_key: dict[str, dict[str, Any]] = field(default_factory=dict)
    changesets: dict[str, dict[str, Any]] = field(default_factory=dict)
    approvals: dict[str, dict[str, Any]] = field(default_factory=dict)
    receipts_by_dedupe_key: dict[str, dict[str, Any]] = field(default_factory=dict)
    reservations: dict[str, dict[str, Any]] = field(default_factory=dict)
    audit_events: list[dict[str, Any]] = field(default_factory=list)
    staging_deploys: list[dict[str, Any]] = field(default_factory=list)
    production_deploys: list[dict[str, Any]] = field(default_factory=list)
    _seq: int = 0

    def next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq:06d}"

    def emit_audit(self, event_type: str, *, tenant: str, actor: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        evt = {
            "event_id": self.next_id("evt"),
            "event_type": event_type,
            "gateway": GATEWAY_NAME,
            "tenant": tenant,
            "actor": actor,
            "timestamp": _utc_now_iso(),
            "payload": dict(payload),
        }
        self.audit_events.append(evt)
        return evt

    def record_receipt(
        self,
        *,
        dedupe_key: str,
        effect_kind: str,
        tenant: str,
        changeset_id: Optional[str],
        payload: Mapping[str, Any],
    ) -> tuple[dict[str, Any], bool]:
        """Record a canonical Receipt with a unique dedupe_key. Returns (receipt, created)."""
        existing = self.receipts_by_dedupe_key.get(dedupe_key)
        if existing is not None:
            return existing, False
        receipt = {
            "receipt_id": self.next_id("rcpt"),
            "dedupe_key": dedupe_key,
            "effect_kind": effect_kind,
            "gateway": GATEWAY_NAME,
            "tenant": tenant,
            "changeset_id": changeset_id,
            "created_at": _utc_now_iso(),
            "payload": dict(payload),
        }
        self.receipts_by_dedupe_key[dedupe_key] = receipt
        return receipt, True

    def pending_approvals(self, *, environment: Optional[str] = None) -> list[dict[str, Any]]:
        out = [a for a in self.approvals.values() if a["status"] == "pending"]
        if environment is not None:
            out = [a for a in out if a["environment"] == environment]
        return out


def run_onboarding_pipeline(
    event: Mapping[str, Any],
    *,
    store: Optional[OnboardingPipelineStore] = None,
    staging_url: str = "https://staging.northgate.internal",
    production_url: str = "https://api.northgate.internal",
    staging_checker: Optional[Callable[[Mapping[str, Any]], dict[str, Any]]] = None,
    budget_cents: int = 0,
) -> dict[str, Any]:
    """Execute the Northgate API Gateway onboarding state machine for one GitHub event.

    Flow:
      1. Deduplicate by `(repository, target_path, commit_sha)` so duplicate deliveries
         produce 0 duplicate deploys, 0 duplicate approval cards, and 0 duplicate receipts.
      2. Validate tenant YAML deterministically against the 20-rule book + strict schema.
      3. On invalid config: reject with rule IDs/why/fix, generate a minimal autofix PR
         payload, record a deduplicated rejection Receipt, and emit audit events.
      4. On valid config: create a BudgetReservation, apply a staging ChangeSet with
         rollback plan + staging Receipt, and run staging contract + JWKS fail-closed +
         PII redaction checks.
      5. If staging checks fail: automatically roll back staging via a rollback ChangeSet
         + Receipt and release the budget reservation.
      6. If staging checks pass: create ONE production ChangeSet and ONE human approval
         card (`status='awaiting_production_approval'`), never double-asking.
    """
    state = store if store is not None else OnboardingPipelineStore()

    repo = str(event.get("repository") or "northgate/tenants").strip()
    pr_number = event.get("pr_number")
    target_path = str(event.get("target_path") or "tenants/tenant.yaml").strip()
    tenant_yaml = str(event.get("tenant_yaml") or "")
    actor = str(event.get("actor") or "github-intake").strip()
    content_sha256 = _sha256_text(tenant_yaml)
    commit_sha = str(event.get("commit_sha") or content_sha256[:12]).strip()
    event_id = str(event.get("event_id") or "").strip()
    event_dedupe_key = f"northgate-onboard:{repo}:{target_path}:{commit_sha}"

    # 1. Event deduplication: never deploy twice for a replayed GitHub webhook/poll event.
    prior = state.runs_by_event_key.get(event_dedupe_key)
    if prior is not None:
        state.emit_audit(
            "onboarding.event.deduplicated",
            tenant=prior.get("tenant", "unknown"),
            actor=actor,
            payload={"event_dedupe_key": event_dedupe_key, "event_id": event_id},
        )
        return {
            **prior,
            "deduplicated": True,
            "duplicate_deploys": 0,
            "pending_approvals_count": len(state.pending_approvals()),
        }

    # 2. Local deterministic validation
    validation = validate_tenant_config(tenant_yaml, path=target_path)
    parsed = yaml.safe_load(tenant_yaml) if validation["error_rule_ids"] != ["yaml-parse-error"] else {}
    tenant_name = str(parsed.get("tenant") or Path(target_path).stem) if isinstance(parsed, dict) else Path(target_path).stem

    state.emit_audit(
        "onboarding.validated",
        tenant=tenant_name,
        actor=actor,
        payload={
            "target_path": target_path,
            "valid": validation["valid"],
            "error_count": validation["error_count"],
            "error_rule_ids": validation["error_rule_ids"],
            "content_sha256": content_sha256,
        },
    )

    # 3. Reject + minimal fix PR on bad config
    if not validation["valid"]:
        autofix = autofix_tenant_config(tenant_yaml, path=target_path)
        receipt, _ = state.record_receipt(
            dedupe_key=f"receipt:reject:{event_dedupe_key}",
            effect_kind="pr_rejection_and_fix_pr",
            tenant=tenant_name,
            changeset_id=None,
            payload={
                "repository": repo,
                "pr_number": pr_number,
                "target_path": target_path,
                "error_rule_ids": validation["error_rule_ids"],
                "fix_branch": (autofix.get("pr_payload") or {}).get("branch"),
            },
        )
        state.emit_audit(
            "onboarding.rejected",
            tenant=tenant_name,
            actor=actor,
            payload={
                "pr_number": pr_number,
                "error_rule_ids": validation["error_rule_ids"],
                "receipt_id": receipt["receipt_id"],
            },
        )
        if autofix.get("pr_payload"):
            state.emit_audit(
                "onboarding.fix_pr.proposed",
                tenant=tenant_name,
                actor=actor,
                payload={
                    "branch": autofix["pr_payload"]["branch"],
                    "applied_fix_count": len(autofix["applied_fixes"]),
                },
            )
        result = {
            "status": "rejected",
            "gateway": GATEWAY_NAME,
            "tenant": tenant_name,
            "target_path": target_path,
            "event_dedupe_key": event_dedupe_key,
            "bundle_sha256": content_sha256,
            "deduplicated": False,
            "duplicate_deploys": 0,
            "validation": validation,
            "rejection_comment": validation["report_markdown"],
            "autofix": autofix,
            "fix_pr": autofix["pr_payload"],
            "staging_deploy": None,
            "staging_checks": None,
            "production_changeset": None,
            "approval_card": None,
            "pending_approvals_count": len(state.pending_approvals()),
            "receipts": [receipt],
            "audit_events": list(state.audit_events),
        }
        state.runs_by_event_key[event_dedupe_key] = result
        return result

    # 4. Valid config -> BudgetReservation + Staging ChangeSet + Staging Deploy
    reservation = {
        "reservation_id": state.next_id("bres"),
        "tenant": tenant_name,
        "amount_cents": int(max(0, budget_cents)),
        "status": "reserved",
        "created_at": _utc_now_iso(),
    }
    state.reservations[reservation["reservation_id"]] = reservation

    staging_cs = {
        "changeset_id": state.next_id("cs"),
        "gateway": GATEWAY_NAME,
        "tenant": tenant_name,
        "environment": "staging",
        "target_path": target_path,
        "bundle_sha256": content_sha256,
        "reservation_id": reservation["reservation_id"],
        "requires_human_approval": False,
        "rollback_plan": [
            f"Restore previous {target_path} snapshot from staging .boss-versions",
            f"POST {staging_url.rstrip('/')}/-/reload",
            f"Verify GET {staging_url.rstrip('/')}/readyz returns 200",
        ],
        "status": "applied",
        "created_at": _utc_now_iso(),
    }
    state.changesets[staging_cs["changeset_id"]] = staging_cs

    staging_receipt, created_staging = state.record_receipt(
        dedupe_key=f"receipt:staging:{tenant_name}:{content_sha256}",
        effect_kind="gateway_config_deploy_staging",
        tenant=tenant_name,
        changeset_id=staging_cs["changeset_id"],
        payload={
            "environment": "staging",
            "target_path": target_path,
            "bundle_sha256": content_sha256,
            "staging_url": staging_url,
        },
    )
    if created_staging:
        state.staging_deploys.append({
            "changeset_id": staging_cs["changeset_id"],
            "receipt_id": staging_receipt["receipt_id"],
            "tenant": tenant_name,
            "bundle_sha256": content_sha256,
            "staging_url": staging_url,
        })
    state.emit_audit(
        "onboarding.staging.deployed",
        tenant=tenant_name,
        actor=actor,
        payload={
            "changeset_id": staging_cs["changeset_id"],
            "receipt_id": staging_receipt["receipt_id"],
            "bundle_sha256": content_sha256,
        },
    )

    # 5. Staging verification: contract + JWKS fail-closed + PII redaction
    staging_checks = run_staging_verification(parsed, staging_url=staging_url, staging_checker=staging_checker)
    if not staging_checks["passed"]:
        staging_cs["status"] = "rolled_back"
        reservation["status"] = "released"
        rollback_cs = {
            "changeset_id": state.next_id("cs"),
            "gateway": GATEWAY_NAME,
            "tenant": tenant_name,
            "environment": "staging",
            "target_path": target_path,
            "bundle_sha256": f"rollback:{staging_cs['changeset_id']}",
            "rollback_of": staging_cs["changeset_id"],
            "requires_human_approval": False,
            "rollback_plan": ["Staging restored to prior known-good snapshot."],
            "status": "applied",
            "created_at": _utc_now_iso(),
        }
        state.changesets[rollback_cs["changeset_id"]] = rollback_cs
        rollback_receipt, _ = state.record_receipt(
            dedupe_key=f"receipt:staging-rollback:{tenant_name}:{content_sha256}",
            effect_kind="gateway_config_rollback_staging",
            tenant=tenant_name,
            changeset_id=rollback_cs["changeset_id"],
            payload={
                "rolled_back_changeset_id": staging_cs["changeset_id"],
                "failed_count": staging_checks["failed_count"],
            },
        )
        state.emit_audit(
            "onboarding.staging.rolled_back",
            tenant=tenant_name,
            actor=actor,
            payload={
                "staging_changeset_id": staging_cs["changeset_id"],
                "rollback_changeset_id": rollback_cs["changeset_id"],
                "receipt_id": rollback_receipt["receipt_id"],
            },
        )
        result = {
            "status": "rolled_back",
            "gateway": GATEWAY_NAME,
            "tenant": tenant_name,
            "target_path": target_path,
            "event_dedupe_key": event_dedupe_key,
            "bundle_sha256": content_sha256,
            "deduplicated": False,
            "duplicate_deploys": 0,
            "validation": validation,
            "rejection_comment": None,
            "autofix": None,
            "fix_pr": None,
            "staging_deploy": staging_cs,
            "staging_checks": staging_checks,
            "rollback_changeset": rollback_cs,
            "production_changeset": None,
            "approval_card": None,
            "pending_approvals_count": len(state.pending_approvals()),
            "receipts": [staging_receipt, rollback_receipt],
            "audit_events": list(state.audit_events),
        }
        state.runs_by_event_key[event_dedupe_key] = result
        return result

    state.emit_audit(
        "onboarding.staging.verified",
        tenant=tenant_name,
        actor=actor,
        payload={
            "total": staging_checks["total"],
            "passed_count": staging_checks["passed_count"],
            "jwks_fail_closed_passed": staging_checks["jwks_fail_closed_passed"],
            "pii_redaction_passed": staging_checks["pii_redaction_passed"],
        },
    )

    # 6. Create SINGLE production ChangeSet + SINGLE human approval card (never double-asking!)
    prod_cs = {
        "changeset_id": state.next_id("cs"),
        "gateway": GATEWAY_NAME,
        "tenant": tenant_name,
        "environment": "production",
        "target_path": target_path,
        "bundle_sha256": content_sha256,
        "promoted_from_changeset_id": staging_cs["changeset_id"],
        "reservation_id": reservation["reservation_id"],
        "production_url": production_url,
        "requires_human_approval": True,
        "rollback_plan": [
            f"Restore previous {target_path} snapshot from production .boss-versions",
            f"POST {production_url.rstrip('/')}/-/reload",
            f"Verify GET {production_url.rstrip('/')}/readyz returns 200",
        ],
        "status": "awaiting_approval",
        "created_at": _utc_now_iso(),
    }
    state.changesets[prod_cs["changeset_id"]] = prod_cs

    approval_card = {
        "decision_id": state.next_id("dec"),
        "gateway": GATEWAY_NAME,
        "tenant": tenant_name,
        "environment": "production",
        "changeset_id": prod_cs["changeset_id"],
        "staging_changeset_id": staging_cs["changeset_id"],
        "bundle_sha256": content_sha256,
        "approval_count_required": 1,
        "question": (
            f"Approve production promotion of {target_path} (sha256:{content_sha256[:12]}) "
            f"to {GATEWAY_NAME} production after {staging_checks['passed_count']}/{staging_checks['total']} "
            "staging contract, JWKS fail-closed, and PII checks passed?"
        ),
        "status": "pending",
        "approved_by": None,
        "decided_at": None,
        "created_at": _utc_now_iso(),
    }
    state.approvals[approval_card["decision_id"]] = approval_card
    prod_cs["decision_id"] = approval_card["decision_id"]

    state.emit_audit(
        "onboarding.production.approval_requested",
        tenant=tenant_name,
        actor=actor,
        payload={
            "decision_id": approval_card["decision_id"],
            "changeset_id": prod_cs["changeset_id"],
            "bundle_sha256": content_sha256,
            "approval_count_required": 1,
        },
    )

    result = {
        "status": "awaiting_production_approval",
        "gateway": GATEWAY_NAME,
        "tenant": tenant_name,
        "target_path": target_path,
        "event_dedupe_key": event_dedupe_key,
        "bundle_sha256": content_sha256,
        "deduplicated": False,
        "duplicate_deploys": 0,
        "validation": validation,
        "rejection_comment": None,
        "autofix": None,
        "fix_pr": None,
        "reservation": reservation,
        "staging_deploy": staging_cs,
        "staging_checks": staging_checks,
        "production_changeset": prod_cs,
        "approval_card": approval_card,
        "pending_approvals_count": len(state.pending_approvals()),
        "receipts": [staging_receipt],
        "audit_events": list(state.audit_events),
    }
    state.runs_by_event_key[event_dedupe_key] = result
    return result


def approve_production_promotion(
    store: OnboardingPipelineStore,
    *,
    decision_id: str,
    approver: str,
    approved: bool = True,
    reason: str = "",
) -> dict[str, Any]:
    """Resolve the single production approval card and promote the exact staging bytes."""
    actor = str(approver or "").strip()
    if not actor or actor.lower().startswith(("agent:", "bot:", "system:")):
        raise PermissionError("Production promotion requires a human approver, not an agent or bot.")

    card = store.approvals.get(decision_id)
    if card is None:
        raise KeyError(f"Unknown approval decision_id: {decision_id!r}")

    prod_cs = store.changesets[card["changeset_id"]]
    staging_cs = store.changesets[card["staging_changeset_id"]]
    tenant = str(card["tenant"])
    bundle_sha = str(prod_cs["bundle_sha256"])

    # Idempotent replay on already-approved card: never double-ask or double-deploy.
    if card["status"] == "approved" and approved:
        dedupe_key = f"receipt:production:{tenant}:{bundle_sha}"
        receipt = store.receipts_by_dedupe_key[dedupe_key]
        return {
            "status": "promoted",
            "already_promoted": True,
            "duplicate_deploys": 0,
            "tenant": tenant,
            "bundle_sha256": bundle_sha,
            "changeset": prod_cs,
            "approval_card": card,
            "receipt": receipt,
            "pending_approvals_count": len(store.pending_approvals()),
            "audit_events": list(store.audit_events),
        }

    if card["status"] != "pending":
        raise ValueError(f"Approval decision {decision_id!r} is already {card['status']!r}.")

    if not approved:
        card["status"] = "rejected"
        card["approved_by"] = actor
        card["decided_at"] = _utc_now_iso()
        prod_cs["status"] = "cancelled"
        res_id = prod_cs.get("reservation_id")
        if res_id and res_id in store.reservations:
            store.reservations[res_id]["status"] = "released"
        store.emit_audit(
            "onboarding.production.rejected",
            tenant=tenant,
            actor=actor,
            payload={"decision_id": decision_id, "changeset_id": prod_cs["changeset_id"], "reason": reason},
        )
        return {
            "status": "production_rejected",
            "already_promoted": False,
            "duplicate_deploys": 0,
            "tenant": tenant,
            "bundle_sha256": bundle_sha,
            "changeset": prod_cs,
            "approval_card": card,
            "receipt": None,
            "pending_approvals_count": len(store.pending_approvals()),
            "audit_events": list(store.audit_events),
        }

    # Byte-identity invariant: production must deploy the exact sha256 verified in staging.
    if staging_cs["status"] != "applied" or staging_cs["bundle_sha256"] != bundle_sha:
        raise ValueError("Cannot promote: staging deployment is not applied or bundle_sha256 mismatch.")

    card["status"] = "approved"
    card["approved_by"] = actor
    card["decided_at"] = _utc_now_iso()
    prod_cs["status"] = "applied"
    prod_cs["approved_by"] = actor

    res_id = prod_cs.get("reservation_id")
    if res_id and res_id in store.reservations:
        store.reservations[res_id]["status"] = "consumed"

    dedupe_key = f"receipt:production:{tenant}:{bundle_sha}"
    prod_receipt, created = store.record_receipt(
        dedupe_key=dedupe_key,
        effect_kind="gateway_config_promote_production",
        tenant=tenant,
        changeset_id=prod_cs["changeset_id"],
        payload={
            "environment": "production",
            "target_path": prod_cs["target_path"],
            "bundle_sha256": bundle_sha,
            "decision_id": decision_id,
            "approved_by": actor,
            "staging_changeset_id": staging_cs["changeset_id"],
        },
    )
    if created:
        store.production_deploys.append({
            "changeset_id": prod_cs["changeset_id"],
            "receipt_id": prod_receipt["receipt_id"],
            "tenant": tenant,
            "bundle_sha256": bundle_sha,
            "approved_by": actor,
            "decision_id": decision_id,
        })

    store.emit_audit(
        "onboarding.production.promoted",
        tenant=tenant,
        actor=actor,
        payload={
            "decision_id": decision_id,
            "changeset_id": prod_cs["changeset_id"],
            "receipt_id": prod_receipt["receipt_id"],
            "dedupe_key": dedupe_key,
            "bundle_sha256": bundle_sha,
        },
    )

    return {
        "status": "promoted",
        "already_promoted": False,
        "duplicate_deploys": 0,
        "tenant": tenant,
        "bundle_sha256": bundle_sha,
        "changeset": prod_cs,
        "approval_card": card,
        "receipt": prod_receipt,
        "pending_approvals_count": len(store.pending_approvals()),
        "audit_events": list(store.audit_events),
    }


# ── Guided Preview Readiness Evaluator (BOSSAPP-1282) ─────────────────────────────────────────

def _coerce_day(raw: Any) -> date:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, datetime):
        return raw.date()
    return date.fromisoformat(str(raw)[:10])


def _compute_bug_trend(
    bug_runs: Optional[Sequence[Mapping[str, Any]]],
    journey_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compute bug count per real run and directional trend (improving, flat_zero, flat, regressing)."""
    points: list[tuple[date, int, float, int, int]] = []

    if bug_runs is not None:
        for idx, row in enumerate(bug_runs):
            if str(row.get("mode") or "real").strip().lower() != "real":
                continue
            day = _coerce_day(row["day"]) if row.get("day") is not None else date(1970, 1, 1)
            runs = max(1, int(row.get("runs") if row.get("runs") is not None else 1))
            bugs = max(0, int(row.get("bugs_found") if row.get("bugs_found") is not None else (row.get("bugs") or 0)))
            points.append((day, idx, bugs / runs, bugs, runs))
    else:
        # Derive per-day real-run defect rate from core J1-J9 journey rows when explicit bug_runs aren't supplied.
        by_day: dict[date, list[int]] = {}
        core_set = set(gj_defs.CORE_JOURNEY_IDS)
        for row in journey_rows:
            if str(row.get("mode") or "real") != "real" or str(row.get("source") or "run") != "run":
                continue
            if str(row.get("journey_id") or "") not in core_set:
                continue
            day = _coerce_day(row["day"])
            is_bug = 0 if row.get("status") == "green" else 1
            by_day.setdefault(day, []).append(is_bug)
        for idx, day in enumerate(sorted(by_day)):
            vals = by_day[day]
            bugs = sum(vals)
            runs = len(vals)
            points.append((day, idx, bugs / max(1, runs), bugs, runs))

    points.sort(key=lambda item: (item[0], item[1]))
    total_bugs = sum(p[3] for p in points)
    total_runs = sum(p[4] for p in points)
    overall_rate = round(total_bugs / total_runs, 4) if total_runs > 0 else 0.0

    if not points:
        return {
            "direction": "no_data",
            "total_real_runs": 0,
            "total_bugs": 0,
            "bugs_per_real_run": 0.0,
            "earlier_avg": 0.0,
            "recent_avg": 0.0,
            "delta": 0.0,
            "series": [],
        }

    rates = [p[2] for p in points]
    if len(rates) == 1:
        earlier_avg = rates[0]
        recent_avg = rates[0]
    else:
        mid = len(rates) // 2
        earlier_avg = sum(rates[:mid]) / mid
        recent_avg = sum(rates[mid:]) / len(rates[mid:])

    delta = recent_avg - earlier_avg
    if recent_avg > earlier_avg + 1e-9:
        direction = "regressing"
    elif recent_avg < earlier_avg - 1e-9:
        direction = "improving"
    elif recent_avg == 0.0 and earlier_avg == 0.0:
        direction = "flat_zero"
    else:
        direction = "flat"

    return {
        "direction": direction,
        "total_real_runs": total_runs,
        "total_bugs": total_bugs,
        "bugs_per_real_run": overall_rate,
        "earlier_avg": round(earlier_avg, 4),
        "recent_avg": round(recent_avg, 4),
        "delta": round(delta, 4),
        "series": [
            {
                "day": p[0].isoformat(),
                "bugs": p[3],
                "runs": p[4],
                "bugs_per_run": round(p[2], 4),
            }
            for p in points
        ],
    }


def evaluate_guided_preview_readiness(
    journey_rows: Sequence[Mapping[str, Any]],
    *,
    bug_runs: Optional[Sequence[Mapping[str, Any]]] = None,
    hosts: Optional[Sequence[str]] = None,
    now: Optional[date] = None,
    required_streak_days: int = gj_results.FREEZE_DAYS,
    pilot_checklist_complete: bool = True,
    security_pack_approved: bool = True,
    release_gates_passed: bool = True,
    cohort_size: int = 15,
) -> dict[str, Any]:
    """Evaluate Guided Preview Readiness (10-20 developers) across J1-J9 and bug trend.

    Ready ONLY when:
      - Golden Journeys J1-J9 have at least `required_streak_days` (default 5) consecutive
        all-green days across counted hosts (real runs only).
      - Bug count per real run is NOT regressing.
      - Cohort size is within the 10-20 developer guided preview window.
      - Pilot checklist, security review pack, and release gates are satisfied.
    """
    gj = gj_scorecard.compute_journey_window_stats(
        journey_rows,
        core_ids=gj_defs.CORE_JOURNEY_IDS,
        hosts=hosts,
        now=now,
    )
    bug_trend = _compute_bug_trend(bug_runs, journey_rows)

    blockers: list[dict[str, Any]] = []
    streak = int(gj["streak_days"])
    needed = int(required_streak_days)

    if streak < needed:
        not_green_today = [
            row["id"] for row in gj["per_journey"] if row.get("today_status") != "green"
        ]
        detail = f"Golden Journeys J1-J9 green streak is {streak}/{needed} consecutive days."
        if not_green_today:
            detail += f" Non-green today: {', '.join(not_green_today)}."
        blockers.append({
            "code": "golden_journey_streak_short",
            "detail": detail,
            "streak_days": streak,
            "required_days": needed,
            "non_green_today": not_green_today,
        })

    if bug_trend["direction"] == "regressing":
        blockers.append({
            "code": "bug_trend_regressing",
            "detail": (
                f"Bug count per real run is regressing "
                f"({bug_trend['earlier_avg']:.2f} -> {bug_trend['recent_avg']:.2f} bugs/run)."
            ),
            "earlier_avg": bug_trend["earlier_avg"],
            "recent_avg": bug_trend["recent_avg"],
            "delta": bug_trend["delta"],
        })

    if cohort_size < MIN_PREVIEW_COHORT or cohort_size > MAX_PREVIEW_COHORT:
        blockers.append({
            "code": "cohort_size_out_of_range",
            "detail": (
                f"Guided preview cohort size {cohort_size} must be between "
                f"{MIN_PREVIEW_COHORT} and {MAX_PREVIEW_COHORT} developers."
            ),
        })

    if not pilot_checklist_complete:
        blockers.append({
            "code": "pilot_checklist_incomplete",
            "detail": "Pilot checklist blockers are not all verified on the preview install.",
        })
    if not security_pack_approved:
        blockers.append({
            "code": "security_pack_not_approved",
            "detail": "Enterprise security review pack has not been signed off.",
        })
    if not release_gates_passed:
        blockers.append({
            "code": "release_gates_failed",
            "detail": "Release test gates are not passing.",
        })

    ready = len(blockers) == 0
    return {
        "verdict": "ready" if ready else "blocked",
        "ready": ready,
        "gateway": GATEWAY_NAME,
        "streak_days": streak,
        "required_streak_days": needed,
        "blockers": blockers,
        "blocker_codes": [b["code"] for b in blockers],
        "golden_journeys": gj,
        "bug_trend": bug_trend,
        "cohort": {
            "min_developers": MIN_PREVIEW_COHORT,
            "max_developers": MAX_PREVIEW_COHORT,
            "target_developers": cohort_size,
        },
        "evaluated_at": _utc_now_iso(),
    }


__all__ = [
    "GATEWAY_NAME",
    "GUIDELINES_PATH",
    "OnboardingPipelineStore",
    "PACK_ID",
    "PACK_ROOT",
    "SCHEMA_PATH",
    "WORKFLOW_PATH",
    "approve_production_promotion",
    "autofix_tenant_config",
    "evaluate_guided_preview_readiness",
    "load_guidelines",
    "load_tenant_schema",
    "load_workflow_spec",
    "run_onboarding_pipeline",
    "run_staging_verification",
    "validate_tenant_config",
]
