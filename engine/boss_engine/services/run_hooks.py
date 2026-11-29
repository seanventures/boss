"""HOOKS AND WEBHOOKS RESUME A WAITING RUN (BOSSAPP-1516, docs/design/ONE_RUN_ENGINE.md §3.4).

A hook is a named wait that something else resumes with a payload. A workflow step of kind
`hook` opens one when it is reached and parks `waiting`; the payload a caller hands it becomes
the step's recorded result, and the run goes on at once — the delivery completes the step in its
own transaction, so the step's status change is announced on `boss_workflow_wake` at commit and
the workflow advancer (services/workflow_advancer.py) moves the run in the same breath. Nothing
polls a hook.

WHO MAY RESUME ONE (`caller_policy`; one is required, and THE TOKEN ALONE NEVER AUTHORISES):

  person           a signed-in member who holds a named permission (`run_hook:resume` unless the
                   step names another) in the run's project; optionally never the person who
                   answered the steps named in `distinct_from` (separation of duties, the same
                   rule a gate's `approval.distinct_from` holds)
  service_account  a service account or API key whose effective permissions include
                   `run_hook:resume` in the project (optionally one named principal)
  hmac             a sender holding the hook's signing secret (its own, or a named project
                   secret), kept in the secret backend. The inbound triggers' headers
                   (`X-BOSS-Timestamp`, `X-BOSS-Signature`, `X-BOSS-Delivery`), but the
                   signature also covers the TOKEN — `v1=<hmac(secret, "<ts>.<token>.<body>")>`
                   — so a delivery for one hook never verifies at another sharing the secret,
                   and a signed delivery is taken once per secret (run_hook_signed_deliveries)
  github / slack   a provider event BOSS already verified (the GitHub App signature), routed to
                   the hook by a deterministic token naming the ONE check it waits on, in the
                   same project (`route_github_event`); a failed conclusion fails the step
  internal         BOSS itself, in process: a child run ending (the "Run another workflow" step
                   waits on one), a job, the kernel. No network caller ever passes it.

THE DOORS. `POST /v1/run-hooks/{token}` (public, hmac-signed, 202) and
`POST /v1/runs/{run_id}/hooks/{hook_id}/resume` (authenticated; person and service_account
hooks). An unknown token, an expired or answered hook, another project's hook, a missing or
forged signature and a caller the policy does not name all get THE SAME refusal (`REFUSED`), so
the door is no oracle for which tokens exist. A caller who has proved who they are and is
allowed may be told more: a payload that does not match the hook's schema (422), a duplicate.

DELIVERIES ARE DEDUPLICATED on (hook, delivery id): `X-BOSS-Delivery`, the body's `delivery_id`,
or for a signed request without one the hash of its signed timestamp and body. A retried
delivery is answered "duplicate" and never resumes the run twice. Each received delivery is a
`hook.received` event (who, how, when, how big — never the payload or a secret).

EXPIRY reuses the decision SLA's three outcomes (sweep_gate_timeouts): `block` (the step fails
with why and the run stops for a person: retry or skip), `escalate` (still waiting, an event a
person's process picks up, once), `default` (the step succeeds with the hook's default payload,
recorded as such). The step's `run_after` is the hook's expiry, so the advancer wakes the run on
time; the worker's sweep catches any it did not. RETENTION: a received or expired hook keeps its
payload and deliveries until `retain_until` (30 days by default), then is `disposed`.

Never stored or logged: the signing secret (secret backend only; returned once, at creation or
rotation). The token is stored only as its sha256; an hmac hook's URL, which carries it, is shown
on its step so whoever runs the workflow can hand it to the sender — like an inbound trigger's
URL, it finds the hook and authorises nothing.
"""
from __future__ import annotations

import hashlib
import hmac as _hmac
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .core import emit_event, make_id, now_utc

log = logging.getLogger("boss.workflow.hooks")

PUBLIC_PATH_PREFIX = "/v1/run-hooks/"

POLICIES = ("person", "service_account", "hmac", "github", "slack", "internal")
#: The policies a network caller can satisfy on each door.
AUTHENTICATED_POLICIES = frozenset({"person", "service_account"})
SIGNED_POLICIES = frozenset({"hmac"})
PROVIDER_POLICIES = frozenset({"github", "slack"})
ON_EXPIRY = ("block", "escalate", "default")
PURPOSES = ("hook", "subworkflow")

RESUME_PERMISSION = "run_hook:resume"
#: The legacy member permission a person needs when no identity credential is presented.
LEGACY_PERMISSION = "workflow_execute"

DEFAULT_EXPIRES_SECONDS = 7 * 24 * 3600
MAX_EXPIRES_SECONDS = 365 * 24 * 3600
DEFAULT_RETAIN_SECONDS = 30 * 24 * 3600
MAX_RETAIN_SECONDS = 365 * 24 * 3600
#: The largest body either door reads. A hook's payload is an answer, not a file.
MAX_BODY_BYTES = 256 * 1024
#: How far a signed delivery's timestamp may be from now, either way. Tight: within it the
#: per-secret receipt (run_hook_signed_deliveries) stops a replay; past it the timestamp does.
TIMESTAMP_TOLERANCE_SECONDS = 120
MAX_DELIVERY_ID_LENGTH = 200
#: Requests per minute the public door takes from one address, and for one token.
IP_LIMIT_PER_MINUTE = 120
TOKEN_LIMIT_PER_MINUTE = 60
#: PBKDF2 rounds of a miss's dummy secret (see `_dummy_secret`).
DUMMY_ROUNDS = 2000
#: Every refusal at the public door is answered no sooner than this after it arrived (plus up to
#: REFUSAL_JITTER_SECONDS), so a real hook's secret read (measured ~3.5 ms more than a miss) is
#: not a timing oracle. The route waits it out asynchronously, after its transaction has ended.
REFUSAL_FLOOR_SECONDS = 0.05
REFUSAL_JITTER_SECONDS = 0.01

SIGNATURE_SCHEME = "v1"
SIGNATURE_HEADER = "x-boss-signature"
TIMESTAMP_HEADER = "x-boss-timestamp"
DELIVERY_HEADER = "x-boss-delivery"

#: THE ONE REFUSAL. Unknown, expired, answered, another project's, unsigned, forged, not the
#: named caller: all of them read exactly this, so nobody learns which tokens exist.
REFUSED: dict[str, Any] = {"status": "refused"}

_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._/@+-]{0,199}$")


class HookRefused(Exception):
    """The caller may not resume this hook. `reason` is for the hook's own record (refused_count,
    the log line), never for the response, which is always `REFUSED`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PayloadRefused(ValueError):
    """An allowed caller's payload does not match the hook's schema. `problems` say where."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class HookSpecError(ValueError):
    """A hook asked for with a policy, schema or expiry BOSS cannot honour."""


@dataclass(frozen=True)
class Caller:
    """Who is resuming: built by the door that verified them, never from what they claim.

    `kind` is the policy they can satisfy (person, service_account, hmac, github, slack,
    internal, or `agent` — an agent's run token, which satisfies none of the network policies).
    `principal_id` is the identity principal when a credential was presented; `actor` the name
    recorded (a legacy member id, a principal id, `github`). `scopes` are an API key's own scopes,
    intersected with the principal's live permissions (identity/api_keys.py)."""

    kind: str
    actor: str
    principal_id: Optional[str] = None
    scopes: Optional[frozenset[str]] = None
    project_ids: Optional[frozenset[str]] = None
    repository: Optional[str] = None
    via: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


INTERNAL = Caller(kind="internal", actor="system", via="internal")


# ── tokens, secrets, signatures ──────────────────────────────────────────────────────────────


def token_hash(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def new_token() -> str:
    """A random path token: unguessable, URL-safe, and only ever stored as its hash."""
    return "rh_" + secrets.token_urlsafe(32)


def public_path(token: str) -> str:
    return f"{PUBLIC_PATH_PREFIX}{token}"


def sign(secret: str, timestamp: int | str, token: str, raw_body: bytes) -> str:
    """X-BOSS-Signature for a delivery to ONE hook: HMAC-SHA256 over
    ``"<timestamp>.<token>.<raw body>"``. The token is inside the signature, so a delivery
    captured for one hook never verifies at another that shares its secret (a named project
    secret used by a staging and a production hook)."""
    message = (str(timestamp).encode("ascii") + b"." + str(token).encode("utf-8") + b"."
               + raw_body)
    digest = _hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"{SIGNATURE_SCHEME}={digest}"


def _signature_matches(secret: str, timestamp: str, token: str, raw_body: bytes,
                       header: str) -> bool:
    expected = sign(secret, timestamp, token, raw_body)
    matched = False
    for candidate in (part.strip() for part in str(header).split(",")):
        # Every candidate compared, in constant time, whether or not one already matched.
        if candidate and _hmac.compare_digest(candidate.encode(), expected.encode()):
            matched = True
    return matched


def _new_secret() -> str:
    return "rhsec_" + secrets.token_urlsafe(32)


def _store_secret(connection: Connection, project_id: str, hook_id: str, value: str,
                  actor: str) -> str:
    """Write the signing secret through to the secret backend; keep only its reference."""
    from ..config import get_settings
    from .secret_backends import default_secret_backend
    from .secrets_service import put_secret

    settings = get_settings()
    stored = put_secret(connection, settings, project_id=project_id, name=f"run_hook_{hook_id}",
                        value=value, secret_kind="api_token",
                        backend=default_secret_backend(settings), actor=actor)
    return str(stored["secret_ref_id"])


def _named_secret_ref(connection: Connection, project_id: str, name: str) -> str:
    """The reference of a project secret by its name, or HookSpecError."""
    from .secrets_service import ref_key_for

    ref = connection.execute(text(
        "SELECT id FROM secret_refs WHERE project_id = :p AND ref_key = :k AND status = 'active' "
        "ORDER BY updated_at DESC LIMIT 1"),
        {"p": project_id, "k": ref_key_for(project_id, name)}).scalar()
    if not ref:
        raise HookSpecError(f"this project has no secret named '{name}' to sign with.")
    return str(ref)


def _read_secret(connection: Connection, project_id: str, secret_ref_id: str) -> str:
    from ..config import get_settings
    from .secret_backends import resolve_secret_ref

    return resolve_secret_ref(connection, secret_ref_id, get_settings(), project_id=project_id)


# ── the hook's shape: policy, schema, expiry ────────────────────────────────────────────────


def normalise_policy(raw: Any) -> dict[str, Any]:
    """The caller policy as stored. Raises HookSpecError for one BOSS cannot honour."""
    if isinstance(raw, str):
        raw = {"policy": raw}
    if not isinstance(raw, dict):
        raise HookSpecError("a hook needs a caller policy: who may resume it.")
    policy = str(raw.get("policy") or "").strip().lower()
    if policy not in POLICIES:
        raise HookSpecError(f"caller policy must be one of {', '.join(POLICIES)}.")
    out: dict[str, Any] = {"policy": policy}
    if policy == "person":
        permission = str(raw.get("permission") or RESUME_PERMISSION).strip()
        from ..identity.catalogue import is_known

        if not is_known(permission):
            raise HookSpecError(f"'{permission}' is not a permission BOSS knows.")
        out["permission"] = permission
        distinct = raw.get("distinct_from") or []
        if isinstance(distinct, str):
            distinct = [distinct]
        if not isinstance(distinct, list) or not all(isinstance(d, str) and d.strip()
                                                     for d in distinct):
            raise HookSpecError("distinct_from lists step ids.")
        if distinct:
            out["distinct_from"] = [d.strip() for d in distinct][:10]
    elif policy == "service_account":
        if raw.get("principal_id"):
            out["principal_id"] = str(raw["principal_id"]).strip()[:120]
    elif policy == "hmac":
        # A NAMED PROJECT SECRET the sender already holds (a deterministic token then gives it
        # the URL too); without one, the hook gets a secret of its own, handed over once.
        if raw.get("secret"):
            name = str(raw["secret"]).strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name):
                raise HookSpecError("secret names a project secret: letters, digits, . _ -")
            out["secret"] = name
    elif policy == "github":
        if raw.get("repository"):
            out["repository"] = str(raw["repository"]).strip().lower()[:200]
    return out


_SCHEMA_KEYS = frozenset({
    "type", "properties", "required", "additionalProperties", "items", "enum", "const",
    "minLength", "maxLength", "minimum", "maximum", "minItems", "maxItems", "pattern",
    "title", "description", "examples", "default", "format",
})
_TYPES = frozenset({"object", "array", "string", "number", "integer", "boolean", "null"})


def schema_problems(schema: Any, path: str = "schema", depth: int = 0) -> list[str]:
    """What is wrong with a payload schema itself: the JSON Schema subset hooks validate."""
    if schema in (None, {}):
        return []
    if not isinstance(schema, dict):
        return [f"{path} must be an object."]
    if depth > 8:
        return [f"{path} nests too deep."]
    problems = [f"{path}.{k} is not supported." for k in schema if k not in _SCHEMA_KEYS]
    kind = schema.get("type")
    kinds = kind if isinstance(kind, list) else [kind] if kind is not None else []
    if any(k not in _TYPES for k in kinds):
        problems.append(f"{path}.type must be one of {', '.join(sorted(_TYPES))}.")
    props = schema.get("properties")
    if props is not None:
        if not isinstance(props, dict):
            problems.append(f"{path}.properties must be an object.")
        else:
            for name, sub in props.items():
                problems += schema_problems(sub, f"{path}.properties.{name}", depth + 1)
    if "items" in schema:
        problems += schema_problems(schema["items"], f"{path}.items", depth + 1)
    required = schema.get("required")
    if required is not None and not (isinstance(required, list)
                                     and all(isinstance(r, str) for r in required)):
        problems.append(f"{path}.required lists property names.")
    if "pattern" in schema:
        try:
            if len(str(schema["pattern"])) > 200:
                raise re.error("too long")
            re.compile(str(schema["pattern"]))
        except re.error:
            problems.append(f"{path}.pattern is not a usable regular expression.")
    return problems[:20]


def _type_ok(value: Any, kind: str) -> bool:
    if kind == "object":
        return isinstance(value, dict)
    if kind == "array":
        return isinstance(value, list)
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "null":
        return value is None
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return False


def payload_problems(schema: Any, value: Any, path: str = "payload",
                     depth: int = 0) -> list[str]:
    """Where `value` does not match `schema` (the subset `schema_problems` accepts). Bounded:
    at most 20 problems, 8 levels deep."""
    if not isinstance(schema, dict) or not schema or depth > 8:
        return []
    problems: list[str] = []
    kind = schema.get("type")
    kinds = kind if isinstance(kind, list) else [kind] if kind is not None else []
    if kinds and not any(_type_ok(value, k) for k in kinds):
        return [f"{path} must be {' or '.join(kinds)}."]
    if "const" in schema and value != schema["const"]:
        problems.append(f"{path} must be {json.dumps(schema['const'])[:80]}.")
    if "enum" in schema and isinstance(schema["enum"], list) and value not in schema["enum"]:
        problems.append(f"{path} must be one of {json.dumps(schema['enum'])[:200]}.")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            problems.append(f"{path} is shorter than {schema['minLength']} characters.")
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            problems.append(f"{path} is longer than {schema['maxLength']} characters.")
        if "pattern" in schema:
            try:
                if not re.search(str(schema["pattern"]), value[:10_000]):
                    problems.append(f"{path} does not match the pattern it must.")
            except re.error:
                problems.append(f"{path} cannot be checked: the schema's pattern is broken.")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            problems.append(f"{path} is below {schema['minimum']}.")
        if "maximum" in schema and value > schema["maximum"]:
            problems.append(f"{path} is above {schema['maximum']}.")
    if isinstance(value, dict):
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for name in schema.get("required") or []:
            if name not in value:
                problems.append(f"{path}.{name} is required.")
        for name, sub in props.items():
            if name in value:
                problems += payload_problems(sub, value[name], f"{path}.{name}", depth + 1)
        if schema.get("additionalProperties") is False:
            problems += [f"{path}.{k} is not expected." for k in value if k not in props]
    if isinstance(value, list):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            problems.append(f"{path} needs at least {schema['minItems']} items.")
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            problems.append(f"{path} takes at most {schema['maxItems']} items.")
        if isinstance(schema.get("items"), dict):
            for i, item in enumerate(value[:1000]):
                problems += payload_problems(schema["items"], item, f"{path}[{i}]", depth + 1)
                if len(problems) >= 20:
                    break
    return problems[:20]


def step_spec_problems(step: dict[str, Any]) -> list[tuple[str, str]]:
    """What is wrong with a `hook` step as written: (field, sentence) pairs. Normalises the step
    in place (policy, expiry, retention) so the version stores what will run."""
    step_id = step.get("id")
    found: list[tuple[str, str]] = []
    try:
        step["caller"] = normalise_policy(step.get("caller"))
    except HookSpecError as error:
        found.append(("caller", f"hook step '{step_id}': {error}"))
        step["caller"] = step.get("caller") or {}
    policy = (step.get("caller") or {}).get("policy")
    if policy == "internal":
        found.append(("caller", f"hook step '{step_id}': only BOSS itself opens an internal "
                                "hook; a workflow names who outside the run resumes it."))
    token = step.get("token")
    if token is not None and (not isinstance(token, str) or not token.strip()):
        found.append(("token", f"hook step '{step_id}' token is a template string."))
    if policy in PROVIDER_POLICIES and not str(token or "").strip():
        found.append(("token", f"hook step '{step_id}': a {policy} hook is found by the event "
                               "that resumes it, so it needs a token template naming the one "
                               "check it waits on, e.g. "
                               "github:ci:{input.repository}:{input.sha}:build (a GitHub Actions workflow) or "
                               "github:check:{input.repository}:{input.sha}:<app slug>:<check>."))
    if policy == "github" and str(token or "").strip() and not re.match(
            r"^github:(ci|check|pr_merged|push):", str(token).strip().lower()):
        found.append(("token", f"hook step '{step_id}': a github token starts github:ci:, "
                               "github:check:, github:pr_merged: or github:push:."))
    if policy in ("hmac", "person", "service_account") and "/" in str(token or ""):
        found.append(("token", f"hook step '{step_id}': a hook token is part of a URL, so it "
                               "cannot contain '/'."))
    for problem in schema_problems(step.get("payload_schema")):
        found.append(("payload_schema", f"hook step '{step_id}': {problem}"))
    for name, default, ceiling in (("expires_in_seconds", DEFAULT_EXPIRES_SECONDS,
                                    MAX_EXPIRES_SECONDS),
                                   ("retain_seconds", DEFAULT_RETAIN_SECONDS,
                                    MAX_RETAIN_SECONDS)):
        try:
            seconds = int(step.get(name, default))
        except (TypeError, ValueError):
            seconds = -1
        if seconds < 1 or seconds > ceiling:
            found.append((name, f"hook step '{step_id}' {name} must be between 1 and "
                                f"{ceiling}."))
        else:
            step[name] = seconds
    on_expiry = str(step.get("on_expiry") or "block").strip().lower()
    if on_expiry not in ON_EXPIRY:
        found.append(("on_expiry", f"hook step '{step_id}' on_expiry must be block, escalate "
                                   "or default."))
    else:
        step["on_expiry"] = on_expiry
    if on_expiry == "default":
        default_payload = step.get("default_payload")
        if not isinstance(default_payload, dict):
            found.append(("default_payload", f"hook step '{step_id}': on_expiry default needs "
                                             "the default_payload the run goes on with."))
        else:
            for problem in payload_problems(step.get("payload_schema"), default_payload,
                                            "default_payload"):
                found.append(("default_payload", f"hook step '{step_id}': {problem}"))
    return found


# ── opening a hook ───────────────────────────────────────────────────────────────────────────


def create_hook(connection: Connection, *, run_id: str, project_id: str,
                step_run_id: Optional[str], policy: Any, token: Optional[str] = None,
                schema: Optional[dict[str, Any]] = None, purpose: str = "hook",
                expires_in: Optional[timedelta] = timedelta(seconds=DEFAULT_EXPIRES_SECONDS),
                retain_for: timedelta = timedelta(seconds=DEFAULT_RETAIN_SECONDS),
                on_expiry: str = "block", default_payload: Optional[dict[str, Any]] = None,
                actor: str = "system") -> dict[str, Any]:
    """Open a hook. Returns its id, expiry and — ONLY HERE — its token and, for an hmac hook,
    its signing secret: the caller hands them to whoever will resume it. Neither is kept: the
    token as its hash, the secret in the secret backend."""
    stored_policy = normalise_policy(policy)
    if purpose not in PURPOSES:
        raise HookSpecError(f"purpose must be one of {', '.join(PURPOSES)}.")
    problems = schema_problems(schema)
    if problems:
        raise HookSpecError("; ".join(problems))
    if on_expiry not in ON_EXPIRY:
        raise HookSpecError("on_expiry must be block, escalate or default.")
    if token is None:
        token = new_token()
    token = str(token).strip()
    if not _TOKEN.fullmatch(token):
        raise HookSpecError("a hook token is 1-200 letters, digits and : . _ / @ + -.")
    hook_id = make_id("hook")
    secret = None
    secret_ref_id = None
    if stored_policy["policy"] == "hmac" and stored_policy.get("secret"):
        secret_ref_id = _named_secret_ref(connection, project_id, stored_policy["secret"])
    elif stored_policy["policy"] == "hmac":
        secret = _new_secret()
        secret_ref_id = _store_secret(connection, project_id, hook_id, secret, actor)
    now = now_utc()
    expires_at = now + expires_in if expires_in is not None else None
    try:
        with connection.begin_nested():
            connection.execute(text(
                """
                INSERT INTO run_hooks (id, run_id, step_run_id, project_id, token_hash, purpose,
                                       schema, caller_policy, secret_ref_id, on_expiry,
                                       default_payload, expires_at, retain_until, created_by)
                VALUES (:id, :run, :step, :p, :h, :purpose, CAST(:schema AS JSONB),
                        CAST(:policy AS JSONB), :secret, :on_expiry, CAST(:dflt AS JSONB),
                        :expires, :retain, :actor)
                """), {
                    "id": hook_id, "run": run_id, "step": step_run_id, "p": project_id,
                    "h": token_hash(token), "purpose": purpose,
                    "schema": json.dumps(schema or {}), "policy": json.dumps(stored_policy),
                    "secret": secret_ref_id, "on_expiry": on_expiry,
                    "dflt": json.dumps(default_payload) if default_payload is not None else None,
                    "expires": expires_at,
                    "retain": (expires_at or now) + retain_for,
                    "actor": actor})
    except Exception as error:  # noqa: BLE001 — a token another open hook holds
        if "uq_run_hooks_open_project_token" in str(error):
            raise HookSpecError("another open hook in this project already answers to this "
                                "token.") from None
        raise
    emit_event(connection, project_id, "hook.created", actor, "workflow_run", run_id, {
        "hook_id": hook_id, "step_run_id": step_run_id, "policy": stored_policy["policy"],
        "purpose": purpose, "expires_at": expires_at.isoformat() if expires_at else None})
    made: dict[str, Any] = {"id": hook_id, "token": token, "policy": stored_policy,
                            "expires_at": expires_at, "purpose": purpose}
    if stored_policy["policy"] in SIGNED_POLICIES:
        made["path"] = public_path(token)
        if secret is not None:
            made["secret"] = secret
    return made


def describe(row: Mapping[str, Any]) -> dict[str, Any]:
    """A hook for a screen or an API answer. Never its token, never its secret, and its payload
    only when asked for by someone who may read the run (the run's step shows it anyway)."""
    policy = row.get("caller_policy") or {}
    if isinstance(policy, str):
        policy = json.loads(policy)
    return {
        "id": row["id"], "run_id": row["run_id"], "step_run_id": row.get("step_run_id"),
        "purpose": row.get("purpose"), "policy": policy, "status": row["status"],
        "on_expiry": row.get("on_expiry"), "schema": row.get("schema") or {},
        "has_secret": bool(row.get("secret_ref_id")),
        "received_by": row.get("received_by"), "received_via": row.get("received_via"),
        "received_at": row.get("received_at"), "escalated_at": row.get("escalated_at"),
        "refused_count": int(row.get("refused_count") or 0),
        "expires_at": row.get("expires_at"), "retain_until": row.get("retain_until"),
        "created_at": row.get("created_at"),
    }


def list_for_run(connection: Connection, project_id: str, run_id: str) -> list[dict[str, Any]]:
    rows = connection.execute(text(
        "SELECT * FROM run_hooks WHERE run_id = :r AND project_id = :p "
        "ORDER BY created_at LIMIT 200"), {"r": run_id, "p": project_id}).mappings().all()
    return [describe(r) for r in rows]


def rotate_secret(connection: Connection, *, project_id: str, run_id: str, hook_id: str,
                  actor: str) -> dict[str, Any]:
    """A new signing secret for an open hmac hook, returned once; the old one stops verifying
    at once. Raises HookRefused (answered as the one refusal) for anything else."""
    row = connection.execute(text(
        "SELECT * FROM run_hooks WHERE id = :h AND run_id = :r AND project_id = :p FOR UPDATE"),
        {"h": hook_id, "r": run_id, "p": project_id}).mappings().first()
    if (row is None or row["status"] != "open" or not row["secret_ref_id"]
            or (row["caller_policy"] or {}).get("secret")):
        # A hook signed with a named project secret is rotated where that secret lives.
        raise HookRefused("not_an_open_signed_hook")
    secret = _new_secret()
    ref = _store_secret(connection, project_id, hook_id, secret, actor)
    connection.execute(text("UPDATE run_hooks SET secret_ref_id = :s, updated_at = now() "
                            "WHERE id = :h"), {"s": ref, "h": hook_id})
    emit_event(connection, project_id, "hook.secret_rotated", actor, "workflow_run", run_id,
               {"hook_id": hook_id})
    return {**describe({**row, "secret_ref_id": ref}), "secret": secret}


# ── who may resume ───────────────────────────────────────────────────────────────────────────


def _org_of(connection: Connection, project_id: str) -> Optional[str]:
    return connection.execute(text(
        "SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE p.id = :p"), {"p": project_id}).scalar()


def _principal_holds(connection: Connection, project_id: str, principal_id: str,
                     permission: str) -> bool:
    """`permission` at this project through the identity PDP's own binding paths; a principal
    that is not active holds nothing. A check that cannot answer is a no."""
    from ..identity import authz
    from ..identity.scope import ResolvedScope, ScopeKind

    org_id = _org_of(connection, project_id)
    if not org_id:
        return False
    try:
        status = connection.execute(text(
            "SELECT status FROM identity_principals WHERE id = :i AND org_id = :o"),
            {"i": str(principal_id), "o": str(org_id)}).scalar()
        if status != "active":
            return False
        scope = ResolvedScope(ScopeKind.PROJECT, str(org_id), project_id)
        return bool(authz.explain(str(principal_id), permission, scope, db=connection))
    except Exception:  # noqa: BLE001
        return False


def _legacy_permission(permission: str) -> Optional[str]:
    """The legacy member permission that carries a catalogue one (identity/migration.py), or
    None. FAIL CLOSED: a permission no legacy capability carries (deployment:production,
    github:merge, changeset:approve, …) is held by no legacy member — never widened to
    workflow_execute."""
    try:
        from ..identity.migration import CAPABILITY_PERMISSIONS

        for legacy, held in CAPABILITY_PERMISSIONS.items():
            if permission in held:
                return legacy
    except Exception:  # noqa: BLE001
        pass
    return None


def _member_holds(connection: Connection, project_id: str, actor: str, permission: str) -> bool:
    from ..config import get_settings
    from .members import (
        MemberDirectoryService, ProjectMemberNotFoundError, ProjectMemberPermissionError,
    )

    legacy = _legacy_permission(permission)
    if legacy is None:
        return False
    try:
        MemberDirectoryService(get_settings()).require_member(
            connection, project_id, actor, permission=legacy)
        return True
    except (ProjectMemberNotFoundError, ProjectMemberPermissionError):
        return False
    except Exception:  # noqa: BLE001 — a check that cannot answer is a no
        return False


def _answered_by(connection: Connection, run_id: str, step_id: str) -> list[str]:
    """Who answered a step of this run: its gate's approver, or whoever resumed its hook."""
    rows = connection.execute(text(
        """
        SELECT d.approved_by AS who FROM workflow_step_runs s
        JOIN decisions d ON d.id = s.decision_id
        WHERE s.workflow_run_id = :r AND s.step_id = :s AND d.status = 'approved'
        UNION ALL
        SELECT h.received_by FROM workflow_step_runs s
        JOIN run_hooks h ON h.step_run_id = s.id
        WHERE s.workflow_run_id = :r AND s.step_id = :s AND h.status = 'received'
        """), {"r": run_id, "s": step_id}).scalars().all()
    return [str(r) for r in rows if r]


def authorize(connection: Connection, hook: Mapping[str, Any], caller: Caller) -> None:
    """Raise HookRefused unless `caller` is who the hook's policy names. THE token never enters
    into it: whoever presents a token has only found the hook."""
    policy = hook["caller_policy"] or {}
    if isinstance(policy, str):
        policy = json.loads(policy)
    wanted = str(policy.get("policy") or "")
    project_id = str(hook["project_id"])
    if caller.kind != wanted:
        raise HookRefused(f"policy_{wanted}_not_{caller.kind}")
    if caller.project_ids is not None and project_id not in caller.project_ids:
        raise HookRefused("credential_not_for_project")
    if wanted == "person":
        permission = str(policy.get("permission") or RESUME_PERMISSION)
        if caller.scopes is not None and permission not in caller.scopes:
            raise HookRefused("credential_scope")
        held = (_principal_holds(connection, project_id, caller.principal_id, permission)
                if caller.principal_id else
                _member_holds(connection, project_id, caller.actor, permission))
        if not held:
            raise HookRefused("permission")
        distinct = policy.get("distinct_from") or []
        if distinct:
            from .workflows import _person_key

            me = _person_key(connection, caller.actor)
            for other in distinct:
                if any(_person_key(connection, who) == me
                       for who in _answered_by(connection, str(hook["run_id"]), str(other))):
                    raise HookRefused("separation_of_duties")
    elif wanted == "service_account":
        if not caller.principal_id:
            raise HookRefused("no_service_account")
        if policy.get("principal_id") and policy["principal_id"] != caller.principal_id:
            raise HookRefused("not_the_named_service_account")
        if caller.scopes is not None and RESUME_PERMISSION not in caller.scopes:
            raise HookRefused("credential_scope")
        if not _principal_holds(connection, project_id, caller.principal_id, RESUME_PERMISSION):
            raise HookRefused("permission")
    elif wanted == "github":
        repo = policy.get("repository")
        if repo and str(caller.repository or "").lower() != repo:
            raise HookRefused("other_repository")
    # hmac: the door verified the hook's own secret before building the caller.
    # internal: only in-process code can build an internal caller.


# ── a delivery ───────────────────────────────────────────────────────────────────────────────


def _note_refusal(connection: Connection, hook_id: str, reason: str) -> None:
    """Counted on the hook (the owner sees it), never itemised: a flood cannot fill a table."""
    connection.execute(text(
        "UPDATE run_hooks SET refused_count = refused_count + 1, last_refused_at = now() "
        "WHERE id = :h"), {"h": hook_id})
    log.info("run hook %s refused a delivery: %s", hook_id, reason)


def deliver(connection: Connection, hook_id: str, payload: Any, *, caller: Caller,
            delivery_id: Optional[str], body_bytes: int = 0) -> dict[str, Any]:
    """Resume the run waiting on this hook with `payload`, once.

    The caller is authorised against the hook's policy first. Then, holding the run's row (so
    no pass of the advancer moves the run under it), the delivery is recorded — a delivery id
    seen before answers `duplicate` — the hook is marked received, and the step it holds
    succeeds with the payload as its result. Returns {"status": "received"|"duplicate", ...}.
    Raises HookRefused or PayloadRefused; a refusal changes nothing but the hook's count."""
    hook = connection.execute(text("SELECT * FROM run_hooks WHERE id = :h"),
                              {"h": hook_id}).mappings().first()
    if hook is None:
        raise HookRefused("unknown")
    try:
        authorize(connection, hook, caller)
    except HookRefused as refused:
        _note_refusal(connection, hook_id, refused.reason)
        raise
    delivery_id = (str(delivery_id or "").strip()[:MAX_DELIVERY_ID_LENGTH]
                   or f"auto:{make_id('dlv')}")
    seen = connection.execute(text(
        "SELECT received_by FROM run_hook_deliveries WHERE hook_id = :h AND delivery_id = :d"),
        {"h": hook_id, "d": delivery_id}).first()
    if seen is not None:
        return {"status": "duplicate", "hook_id": hook_id, "run_id": hook["run_id"],
                "delivery_id": delivery_id}
    if hook["status"] != "open":
        raise HookRefused(f"hook_{hook['status']}")
    if not isinstance(payload, dict):
        raise PayloadRefused(["payload must be a JSON object."])
    problems = payload_problems(hook["schema"] or {}, payload)
    if problems:
        raise PayloadRefused(problems)

    # THE RUN'S ROW, THEN THE HOOK'S: the order advance_run takes them in.
    run = connection.execute(text(
        "SELECT id, status, project_id FROM workflow_runs WHERE id = :r FOR UPDATE"),
        {"r": hook["run_id"]}).mappings().first()
    hook = connection.execute(text("SELECT * FROM run_hooks WHERE id = :h FOR UPDATE"),
                              {"h": hook_id}).mappings().first()
    if hook is None or run is None or hook["status"] != "open":
        raise HookRefused("hook_closed")
    # PAST ITS EXPIRY IS CLOSED, whether or not a pass has applied `on_expiry` yet: a late
    # delivery never slips in ahead of `block` or `default`. An `escalate` hook stays answerable
    # past its expiry on purpose (still waiting, now loudly), as an escalated gate does.
    if str(hook["on_expiry"] or "block") != "escalate" and connection.execute(text(
            "SELECT expires_at IS NOT NULL AND expires_at <= clock_timestamp() "
            "FROM run_hooks WHERE id = :h"), {"h": hook_id}).scalar():
        raise HookRefused("hook_expired")
    from .workflows import TERMINAL_RUN_STATES

    if run["status"] in TERMINAL_RUN_STATES:
        _close(connection, hook_id, "disposed")
        raise HookRefused("run_over")
    inserted = connection.execute(text(
        "INSERT INTO run_hook_deliveries (hook_id, delivery_id, received_by, body_bytes) "
        "VALUES (:h, :d, :w, :n) ON CONFLICT DO NOTHING RETURNING hook_id"),
        {"h": hook_id, "d": delivery_id, "w": caller.actor, "n": int(body_bytes)}).first()
    if inserted is None:
        return {"status": "duplicate", "hook_id": hook_id, "run_id": hook["run_id"],
                "delivery_id": delivery_id}
    received_at = connection.execute(text(
        """
        UPDATE run_hooks SET status = 'received', payload = CAST(:payload AS JSONB),
               received_by = :who, received_via = :via, delivery_id = :d,
               received_at = clock_timestamp(),
               retain_until = clock_timestamp() + (retain_until - COALESCE(expires_at, created_at)),
               updated_at = now()
        WHERE id = :h RETURNING received_at
        """), {"h": hook_id, "payload": json.dumps(payload), "who": caller.actor,
               "via": caller.via or caller.kind, "d": delivery_id}).scalar()
    _release_step(connection, hook, payload, caller=caller, delivery_id=delivery_id,
                  received_at=received_at)
    emit_event(connection, str(hook["project_id"]), "hook.received", caller.actor,
               "workflow_run", str(hook["run_id"]), {
                   "hook_id": hook_id, "step_run_id": hook["step_run_id"],
                   "policy": (hook["caller_policy"] or {}).get("policy"),
                   "via": caller.via or caller.kind, "delivery_id": delivery_id,
                   "body_bytes": int(body_bytes), "received_at": received_at.isoformat()})
    return {"status": "received", "hook_id": hook_id, "run_id": str(hook["run_id"]),
            "delivery_id": delivery_id}


def _release_step(connection: Connection, hook: Mapping[str, Any], payload: dict[str, Any], *,
                  caller: Caller, delivery_id: str, received_at: Any) -> None:
    """What a received hook releases: its `hook` step's result, or a "Run another workflow"
    step's child run (the child's own ending is the payload)."""
    from . import workflows

    step_run_id = hook["step_run_id"]
    if not step_run_id:
        return
    if hook["purpose"] == "subworkflow":
        step = connection.execute(text(
            "SELECT * FROM workflow_step_runs WHERE id = :s AND status = 'waiting'"),
            {"s": step_run_id}).mappings().first()
        if step is None:
            return
        if payload.get("status") in workflows._CHILD_RELEASES:
            workflows.force_complete_waiting_step(
                connection, project_id=str(hook["project_id"]), step_run_id=step_run_id,
                output={"child_workflow_run_id": payload.get("child_workflow_run_id"),
                        "output": payload.get("output") or {}})
        else:
            workflows._block_run(
                connection, str(hook["run_id"]),
                f"subworkflow {payload.get('child_workflow_run_id')} ended in "
                f"{payload.get('status')}")
        return
    if caller.kind == "github" and payload.get("passed") is False:
        # A CHECK THAT DID NOT PASS IS NOT A RESUME WITH GOOD NEWS: the step fails with what
        # GitHub said, and the run stops for a person, as a failed CI wait does.
        try:
            workflows.force_fail_waiting_step(
                connection, project_id=str(hook["project_id"]), step_run_id=step_run_id,
                error=(f"GitHub {payload.get('event')} '{payload.get('name')}' concluded "
                       f"{payload.get('conclusion') or 'without a conclusion'}")[:500],
                output={"hook_id": hook["id"], "payload": payload,
                        "received_via": caller.via or caller.kind, "delivery_id": delivery_id})
        except workflows.WorkflowNotFoundError:
            log.info("hook %s was received but its step is no longer waiting", hook["id"])
        return
    try:
        workflows.force_complete_waiting_step(
            connection, project_id=str(hook["project_id"]), step_run_id=step_run_id,
            output={"hook_id": hook["id"], "payload": payload,
                    "received_by": caller.actor, "received_via": caller.via or caller.kind,
                    "delivery_id": delivery_id,
                    "received_at": received_at.isoformat() if received_at else None})
    except workflows.WorkflowNotFoundError:
        # The step is no longer waiting (cancelled, retried): nothing to release.
        log.info("hook %s was received but its step is no longer waiting", hook["id"])


def resume_internal(connection: Connection, *, token: str, payload: dict[str, Any],
                    delivery_id: Optional[str] = None) -> Optional[dict[str, Any]]:
    """BOSS ITSELF resuming the open internal hook that answers to `token`. None when there is
    none (a run from before hooks, or already settled)."""
    row = connection.execute(text(
        "SELECT id FROM run_hooks WHERE token_hash = :h AND status = 'open' "
        "AND caller_policy->>'policy' = 'internal'"), {"h": token_hash(token)}).first()
    if row is None:
        return None
    return deliver(connection, str(row[0]), payload, caller=INTERNAL,
                   delivery_id=delivery_id or f"internal:{token}")


def child_run_token(child_run_id: str) -> str:
    return f"child_run:{child_run_id}"


def settle_child_run(connection: Connection, child_run_id: str) -> Optional[dict[str, Any]]:
    """A CHILD RUN ENDED: resolve the internal hook its parent's "Run another workflow" step
    waits on, in the same transaction (ONE_RUN_ENGINE §3.6). Never waits on the parent's row:
    when a pass or a cancel holds it, the parent's own pass releases the step instead
    (workflows.advance_run still reads the child's status), woken by the child's status change.
    Never raises: the child's ending never fails for its parent's sake."""
    try:
        with connection.begin_nested():
            child = connection.execute(text(
                "SELECT id, status, output, parent_run_id FROM workflow_runs WHERE id = :c"),
                {"c": child_run_id}).mappings().first()
            if child is None or not child["parent_run_id"]:
                return None
            from .workflows import TERMINAL_RUN_STATES

            if child["status"] not in TERMINAL_RUN_STATES:
                return None
            hook = connection.execute(text(
                "SELECT id FROM run_hooks WHERE token_hash = :h AND status = 'open'"),
                {"h": token_hash(child_run_token(child_run_id))}).first()
            if hook is None:
                return None
            locked = connection.execute(text(
                "SELECT id FROM workflow_runs WHERE id = :p FOR UPDATE SKIP LOCKED"),
                {"p": child["parent_run_id"]}).first()
            if locked is None:
                return None
            output = child["output"] or {}
            return deliver(connection, str(hook[0]), {
                "child_workflow_run_id": child_run_id, "status": child["status"],
                "output": output if isinstance(output, dict) else {}},
                caller=INTERNAL, delivery_id=f"child_run:{child_run_id}:{child['status']}")
    except Exception:  # noqa: BLE001
        log.debug("could not settle the parent hook of %s", child_run_id, exc_info=True)
        return None


def _close(connection: Connection, hook_id: str, status: str) -> None:
    connection.execute(text(
        "UPDATE run_hooks SET status = :s, updated_at = now() WHERE id = :h AND status = 'open'"),
        {"h": hook_id, "s": status})


def close_for_step(connection: Connection, step_run_id: str, status: str = "disposed") -> None:
    """The step a hook held was settled another way (a fallback, a cancel, a retry)."""
    connection.execute(text(
        "UPDATE run_hooks SET status = :s, updated_at = now() "
        "WHERE step_run_id = :i AND status = 'open'"), {"i": step_run_id, "s": status})


# ── the doors ────────────────────────────────────────────────────────────────────────────────


def receive_signed(connection: Connection, token: str, raw_body: bytes,
                   headers: Mapping[str, str], *, now: Optional[float] = None,
                   refusals: Optional[list[tuple[str, str]]] = None) -> dict[str, Any]:
    """THE PUBLIC DOOR (`POST /v1/run-hooks/{token}`): an hmac hook resumed by a signed request.

    Returns REFUSED (the one refusal) for an unknown, closed or other-policy token, a missing,
    stale or forged signature, or a signed delivery already received by another hook under the
    same secret; {"status": "invalid", "problems": [...]} for a signed body that is not a JSON
    object or does not match the schema; {"status": "rate_limited"} for a VERIFIED sender past
    the per-token limit; else what `deliver` returns. `headers` are lower-cased.

    EQUAL WORK FOR A MISS: whatever matched, the same number of secret reads (a dummy derivation
    of a secret's size for a token with no signed hook) and HMACs is done, and nothing is
    written for a refusal on this path: `refusals` collects (hook id, reason) for the caller to
    count OFF the request path (the route does it after answering). With `refusals` None they
    are counted here (in-process callers). Never raises for anything a sender controls."""
    token = str(token or "").strip()
    signature = str(headers.get(SIGNATURE_HEADER) or "").strip()
    timestamp = str(headers.get(TIMESTAMP_HEADER) or "").strip()
    candidates: list[Mapping[str, Any]] = []
    if _TOKEN.fullmatch(token):
        candidates = [r for r in connection.execute(text(
            "SELECT * FROM run_hooks WHERE token_hash = :h ORDER BY created_at DESC LIMIT 5"),
            {"h": token_hash(token)}).mappings().all()
            if (r["caller_policy"] or {}).get("policy") in SIGNED_POLICIES and r["secret_ref_id"]]
    current = time.time() if now is None else now
    try:
        fresh = abs(current - int(timestamp)) <= TIMESTAMP_TOLERANCE_SECONDS
    except ValueError:
        fresh = False
    matched = None
    for hook in candidates or [None]:
        if hook is None:
            secret = _dummy_secret()            # the same derivation a real read costs
        else:
            try:
                secret = _read_secret(connection, str(hook["project_id"]),
                                      str(hook["secret_ref_id"]))
            except Exception:  # noqa: BLE001 — an unreadable secret verifies nothing
                secret = _dummy_secret()
        ok = _signature_matches(secret, timestamp or "0", token, raw_body, signature or "v1=0")
        if hook is not None and ok and signature and timestamp and matched is None:
            matched = hook
    noted = refusals if refusals is not None else []

    def refuse(reason: str) -> dict[str, Any]:
        for hook in candidates[:1]:
            noted.append((str(hook["id"]), reason))
        if refusals is None:
            for hook_id, why in noted:
                _note_refusal(connection, hook_id, why)
        # The time floor that hides a real hook's secret read is the ROUTE's, applied after this
        # transaction ends (routers/run_hooks.py): never a sleep holding a thread and row locks.
        return dict(REFUSED)

    if matched is None:
        return refuse("bad_signature")
    if not fresh:
        return refuse("stale_timestamp")
    delivery_id = (str(headers.get(DELIVERY_HEADER) or "").strip()[:MAX_DELIVERY_ID_LENGTH]
                   or "sig:" + hashlib.sha256(timestamp.encode() + b"." + raw_body).hexdigest())
    # THE PER-TOKEN LIMIT COUNTS ONLY PROVEN SENDERS: someone who merely knows a deterministic
    # URL cannot spend the real sender's allowance.
    from ..identity import ratelimit

    if not ratelimit.hit("run_hook.token", f"{matched['id']}", limit=TOKEN_LIMIT_PER_MINUTE,
                         window_seconds=60, db=connection).allowed:
        return {"status": "rate_limited"}
    try:
        payload = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        payload = None
    caller = Caller(kind="hmac", actor="signed_sender", via="hmac")
    try:
        if not isinstance(payload, dict):
            raise PayloadRefused(["body must be a JSON object."])
        already = connection.execute(text(
            "SELECT 1 FROM run_hook_deliveries WHERE hook_id = :h AND delivery_id = :d"),
            {"h": matched["id"], "d": delivery_id}).first()
        if already is None:
            # ONE SIGNED DELIVERY PER SECRET: the same delivery, replayed within the window to
            # another hook signed by the same secret (a later hook answering to a fixed token),
            # is refused. Rolled back with the delivery if it is refused further on.
            # Keyed on WHAT WAS SIGNED (timestamp, token, body), never on X-BOSS-Delivery: the
            # header is not under the signature, so a replay could simply send a fresh one. The
            # header stays the per-hook dedupe key (run_hook_deliveries, above).
            signed_key = "signed:" + hashlib.sha256(
                timestamp.encode() + b"." + token.encode() + b"." + raw_body).hexdigest()
            receipt = connection.begin_nested()
            claimed = connection.execute(text(
                "INSERT INTO run_hook_signed_deliveries (secret_ref_id, delivery_key, hook_id) "
                "VALUES (:s, :k, :h) ON CONFLICT DO NOTHING RETURNING hook_id"),
                {"s": matched["secret_ref_id"], "k": signed_key, "h": matched["id"]}).first()
            if claimed is None:
                receipt.rollback()
                earlier = connection.execute(text(
                    "SELECT hook_id FROM run_hook_signed_deliveries "
                    "WHERE secret_ref_id = :s AND delivery_key = :k"),
                    {"s": matched["secret_ref_id"], "k": signed_key}).scalar()
                if earlier == matched["id"]:
                    # The same signed request again, to the same hook, under a new header.
                    return {"status": "duplicate", "hook_id": str(matched["id"]),
                            "run_id": str(matched["run_id"]), "delivery_id": delivery_id}
                return refuse("replayed_to_another_hook")
            try:
                answered = deliver(connection, str(matched["id"]), payload, caller=caller,
                                   delivery_id=delivery_id, body_bytes=len(raw_body))
            except (HookRefused, PayloadRefused):
                receipt.rollback()
                raise
            receipt.commit()
            return answered
        return deliver(connection, str(matched["id"]), payload, caller=caller,
                       delivery_id=delivery_id, body_bytes=len(raw_body))
    except HookRefused as refused:
        return refuse(refused.reason)
    except PayloadRefused as refused:
        return {"status": "invalid", "problems": refused.problems}


def _dummy_secret() -> str:
    """A miss's stand-in for reading a secret: a key derivation of a real secret's size and
    roughly a backend read's cost, so a token with no signed hook takes as long as one with."""
    derived = hashlib.pbkdf2_hmac("sha256", b"run-hook-miss", b"run-hook", DUMMY_ROUNDS)
    return "rhsec_" + derived.hex()[:43]


def note_refusals(engine: Any, refusals: list[tuple[str, str]]) -> None:
    """Count the public door's refusals after the answer went (routers/run_hooks.py)."""
    if not refusals:
        return
    try:
        with engine.begin() as connection:
            for hook_id, reason in refusals[:5]:
                _note_refusal(connection, hook_id, reason)
    except Exception:  # noqa: BLE001 — a count never matters more than the door
        log.debug("could not count run hook refusals", exc_info=True)


def resume_authenticated(connection: Connection, *, run_id: str, hook_id: str,
                         payload: Any, caller: Caller, delivery_id: Optional[str] = None,
                         body_bytes: int = 0) -> dict[str, Any]:
    """THE AUTHENTICATED DOOR (`POST /v1/runs/{run_id}/hooks/{hook_id}/resume`): a person or a
    service account resuming a hook whose policy names them. The hook must belong to this run;
    anything else is the one refusal. Raises PayloadRefused for a schema mismatch."""
    row = connection.execute(text(
        "SELECT id, caller_policy FROM run_hooks WHERE id = :h AND run_id = :r"),
        {"h": hook_id, "r": run_id}).mappings().first()
    if row is None or (row["caller_policy"] or {}).get("policy") not in AUTHENTICATED_POLICIES:
        return dict(REFUSED)
    try:
        return deliver(connection, hook_id, payload, caller=caller, delivery_id=delivery_id,
                       body_bytes=body_bytes)
    except HookRefused:
        return dict(REFUSED)


# ── provider events ──────────────────────────────────────────────────────────────────────────


#: Conclusions a GitHub check or workflow run passes with. Anything else — failure, cancelled,
#: timed_out, action_required, stale, startup_failure — is not a pass, and fails the step.
GITHUB_PASSING = frozenset({"success", "neutral", "skipped"})


def github_key(value: str) -> str:
    """ONE SPELLING for a GitHub routing token, used for the event's tokens and for a hook's
    rendered template alike: lower case, whitespace as '-', nothing outside the token alphabet.
    A check called "Build / Test (3.11)" is `build-/-test-3.11`."""
    lowered = re.sub(r"\s+", "-", str(value or "").strip().lower())
    return re.sub(r"[^a-z0-9:._/@+-]", "", lowered)[:200]


def github_tokens(event: str, action: Optional[str], payload: Mapping[str, Any],
                  repository: str) -> list[str]:
    """The hook tokens a verified GitHub event answers to. Deterministic, so a workflow names the
    ONE check it waits on — never "anything finished for this commit", which a ten-second lint
    or another app's check would satisfy first:

      github:ci:<repo>:<sha>:<workflow name>     a GitHub Actions workflow run completed
      github:check:<repo>:<sha>:<app slug>:<check name>
                                                 a check run completed, by THAT GitHub App: any
                                                 app with checks:write can name a check, so the
                                                 hook names the app it trusts too
      github:pr_merged:<repo>:<number>           a pull request merged
      github:push:<repo>:<ref>                   a push

    A check suite carries no name, so it routes nothing."""
    repo = github_key(repository)
    if not repo:
        return []
    out: list[str] = []
    if event == "workflow_run" and action == "completed":
        body = payload.get("workflow_run") or {}
        sha, name = str(body.get("head_sha") or "").strip(), str(body.get("name") or "").strip()
        if sha and name:
            out.append(github_key(f"github:ci:{repo}:{sha}:{name}"))
    elif event == "check_run" and action == "completed":
        body = payload.get("check_run") or {}
        sha, name = str(body.get("head_sha") or "").strip(), str(body.get("name") or "").strip()
        app = str((body.get("app") or {}).get("slug") or "").strip()
        if sha and name and app:
            out.append(github_key(f"github:check:{repo}:{sha}:{app}:{name}"))
    elif event == "pull_request" and action == "closed":
        pr = payload.get("pull_request") or {}
        if pr.get("merged") and pr.get("number"):
            out.append(github_key(f"github:pr_merged:{repo}:{pr['number']}"))
    elif event == "push":
        ref = str(payload.get("ref") or "").strip()
        if ref:
            out.append(github_key(f"github:push:{repo}:{ref}"))
    return out


def _github_payload(event: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """What a waiting step is handed from a GitHub event: the facts, never the whole body. A
    check's `conclusion` passes through, and `passed` says whether it is a pass: the step fails
    on anything else (`_release_step`)."""
    if event in ("workflow_run", "check_run"):
        body = payload.get(event) or {}
        conclusion = str(body.get("conclusion") or "").lower() or None
        return {"event": event, "name": body.get("name"), "head_sha": body.get("head_sha"),
                "app": (body.get("app") or {}).get("slug") if event == "check_run"
                else "github-actions",
                "status": body.get("status"), "conclusion": conclusion,
                "passed": conclusion in GITHUB_PASSING,
                "url": body.get("html_url") or body.get("details_url") or body.get("url")}
    if event == "pull_request":
        pr = payload.get("pull_request") or {}
        return {"event": event, "number": pr.get("number"), "merged": bool(pr.get("merged")),
                "merge_commit_sha": pr.get("merge_commit_sha"), "url": pr.get("html_url")}
    if event == "push":
        return {"event": event, "ref": payload.get("ref"), "after": payload.get("after")}
    return {"event": event}


def route_github_event(connection: Connection, *, inbound_webhook_id: str) -> list[dict[str, Any]]:
    """A VERIFIED GitHub delivery (inbound_webhooks.ingest accepted it) resumes the open
    `github` hooks of ITS project that answer to its tokens. Never raises."""
    try:
        with connection.begin_nested():
            inbound = connection.execute(text(
                "SELECT project_id, provider_event, action, repo_full_name, delivery_key, "
                "payload, status, source FROM inbound_webhooks WHERE id = :i"),
                {"i": inbound_webhook_id}).mappings().first()
            if (inbound is None or inbound["source"] != "github"
                    or inbound["status"] != "accepted"):
                return []
            payload = inbound["payload"] or {}
            if isinstance(payload, str):
                payload = json.loads(payload)
            tokens = github_tokens(str(inbound["provider_event"] or ""), inbound["action"],
                                   payload, str(inbound["repo_full_name"] or ""))
            if not tokens:
                return []
            hooks = connection.execute(text(
                "SELECT id FROM run_hooks WHERE token_hash = ANY(:h) AND status = 'open' "
                "AND project_id = :p AND caller_policy->>'policy' = 'github'"),
                {"h": [token_hash(t) for t in tokens], "p": inbound["project_id"]}).all()
            caller = Caller(kind="github", actor="github", via="github",
                            repository=str(inbound["repo_full_name"] or "").lower())
            done = []
            for (hook_id,) in hooks:
                try:
                    with connection.begin_nested():
                        done.append(deliver(
                            connection, str(hook_id),
                            _github_payload(str(inbound["provider_event"]), payload),
                            caller=caller, delivery_id=f"github:{inbound['delivery_key']}"))
                except (HookRefused, PayloadRefused) as refused:
                    log.info("github event did not resume hook %s: %s", hook_id, refused)
            return done
    except Exception:  # noqa: BLE001 — a hook never fails the delivery that carried it
        log.warning("could not route GitHub delivery %s to run hooks", inbound_webhook_id,
                    exc_info=True)
        return []


# ── expiry and retention ─────────────────────────────────────────────────────────────────────


def expire_step(connection: Connection, run_id: str, step: Mapping[str, Any]) -> Optional[str]:
    """The hook a waiting `hook` step holds is past its expiry: apply its policy. Returns what
    was done (blocked, defaulted, escalated) or None. The caller holds the run's row."""
    from . import workflows

    hook = connection.execute(text(
        "SELECT * FROM run_hooks WHERE step_run_id = :s AND status = 'open' "
        "AND expires_at IS NOT NULL AND expires_at <= clock_timestamp() FOR UPDATE"),
        {"s": step["id"]}).mappings().first()
    if hook is None:
        return None
    project_id = str(hook["project_id"])
    action = str(hook["on_expiry"] or "block")
    if action == "escalate":
        if hook["escalated_at"] is not None:
            return None
        connection.execute(text("UPDATE run_hooks SET escalated_at = now(), updated_at = now() "
                                "WHERE id = :h"), {"h": hook["id"]})
        emit_event(connection, project_id, "workflow.hook_escalated", "workflow-policy",
                   "workflow_step_run", str(step["id"]),
                   {"hook_id": hook["id"], "step_id": step["step_id"],
                    "expires_at": hook["expires_at"].isoformat()})
        return "escalated"
    _close(connection, str(hook["id"]), "expired")
    if action == "default":
        workflows.force_complete_waiting_step(
            connection, project_id=project_id, step_run_id=str(step["id"]),
            output={"hook_id": hook["id"], "payload": hook["default_payload"] or {},
                    "defaulted": True, "reason": "nobody resumed the hook before it expired"})
        outcome = "defaulted"
    else:
        workflows.force_fail_waiting_step(
            connection, project_id=project_id, step_run_id=str(step["id"]),
            error="Nobody resumed this hook before it expired.",
            output={"hook_id": hook["id"], "expired_at": hook["expires_at"].isoformat()})
        outcome = "blocked"
    emit_event(connection, project_id, "workflow.hook_expired", "workflow-policy",
               "workflow_step_run", str(step["id"]),
               {"hook_id": hook["id"], "step_id": step["step_id"], "outcome": outcome})
    return outcome


def sweep(connection: Connection, *, project_id: str) -> dict[str, Any]:
    """The worker's safety net beside the gate SLA sweep: expire due hooks whose run no pass
    reached, and dispose received or expired hooks past their retention (payload dropped,
    deliveries deleted). Bounded per call."""
    from . import workflows

    expired: list[str] = []
    due = connection.execute(text(
        """
        SELECT h.run_id, s.id, s.step_id FROM run_hooks h
        JOIN workflow_step_runs s ON s.id = h.step_run_id
        WHERE h.project_id = :p AND h.status = 'open' AND h.purpose = 'hook'
          AND h.expires_at <= now() AND h.escalated_at IS NULL AND s.status = 'waiting'
        LIMIT 50
        """), {"p": project_id}).mappings().all()
    for row in due:
        try:
            with connection.begin_nested():
                workflows._run_row(connection, str(row["run_id"]), lock=True)
                if expire_step(connection, str(row["run_id"]), {"id": row["id"],
                                                                 "step_id": row["step_id"]}):
                    expired.append(str(row["id"]))
        except Exception as error:  # noqa: BLE001
            log.warning("hook expiry skipped step %s (non-fatal): %s", row["id"], error)
    disposed = connection.execute(text(
        """
        WITH gone AS (
          SELECT id FROM run_hooks WHERE project_id = :p AND status IN ('received', 'expired')
            AND retain_until < now() LIMIT 500)
        UPDATE run_hooks h SET status = 'disposed', payload = NULL, default_payload = NULL,
               updated_at = now()
        FROM gone WHERE h.id = gone.id RETURNING h.id
        """), {"p": project_id}).scalars().all()
    if disposed:
        connection.execute(text("DELETE FROM run_hook_deliveries WHERE hook_id = ANY(:h)"),
                           {"h": list(disposed)})
    # A signed receipt outlives its timestamp window only to be dropped.
    connection.execute(text(
        "DELETE FROM run_hook_signed_deliveries WHERE hook_id IN "
        "(SELECT id FROM run_hooks WHERE project_id = :p) "
        "AND received_at < now() - make_interval(secs => :keep)"),
        {"p": project_id, "keep": TIMESTAMP_TOLERANCE_SECONDS * 2})
    return {"expired": expired, "disposed": len(disposed)}


__all__ = [
    "AUTHENTICATED_POLICIES", "Caller", "HookRefused", "HookSpecError", "INTERNAL",
    "MAX_BODY_BYTES", "PayloadRefused", "POLICIES", "PUBLIC_PATH_PREFIX", "REFUSED",
    "RESUME_PERMISSION", "authorize", "child_run_token", "create_hook", "deliver", "describe",
    "expire_step", "github_tokens", "list_for_run", "new_token", "normalise_policy",
    "payload_problems", "receive_signed", "resume_authenticated", "resume_internal",
    "rotate_secret", "route_github_event", "schema_problems", "settle_child_run", "sign",
    "step_spec_problems", "sweep", "token_hash",
]
