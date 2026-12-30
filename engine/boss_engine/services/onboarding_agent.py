"""THE ONBOARDING ROLE AGENT'S HANDS (Phase 1, onboarding-agent stream).

A Solution Pack ships a working app; the customer then changes it ONLY through a configuration
overlay (org, roles and teams, approval limits, SLAs, fields, forms, integrations, branding,
rules) plus governed BOSS builds — never by forking. The onboarding agent (`onboarding_guide`,
"Compass") is the role that walks a new customer through that: guided setup first, then every
post-go-live customization request.

WHO DECIDES AND WHO ACTS — the boundary this module keeps:

* THE AGENT DECIDES. Compass is an ordinary role agent on the one agent-turn path
  (agent_steps.agent_brief + agent_loop): a model reasoning over the conversation, holding these
  skills through `role_skills` like every grant. Whether a request is an overlay change or a
  governed code task, and what it touches, is the AGENT'S classification, made in its turn.
  Nothing in this module reads the customer's words — there is no keyword table and no second
  decision engine here.
* THIS MODULE ENFORCES. Whatever the agent (or a prompt injection wearing its voice) declares,
  the skills below hold the lines that must hold structurally:
    - an overlay diff is APPLIED only with the customer's confirmation AND a `preview_id` that
      proves the exact same diff over the exact same base was previewed first;
    - an overlay that does not validate against the overlay interface is never written;
    - a governed code task's RISK TIER comes from the repo's one risk machinery
      (change_risk.gate_tier over the declared paths, and change_risk's declared sensitive
      areas): anything touching auth, approvals/governance, payments, secrets, permissions,
      migrations or infra is tier 3 (high risk), config-level work is tier 2 — the agent cannot
      talk a tier down;
    - routing a code task NEVER writes the overlay, and no code path here applies an overlay
      except `apply_overlay_change`;
    - every overlay write and every classification decision is audited through the repo's
      audit mechanism (`emit_event`; applied overlays are versioned `artifacts` rows, so the
      change journal and export already cover them).

THE OVERLAY INTERFACE IS A MINIMAL LOCAL STUB. The pack-format stream owns the overlay schema;
until it lands, `OVERLAY_SECTIONS` + `validate_overlay` below are the smallest honest interface
the agent can write against, and `run_acceptance` is the pack's acceptance contract evaluated
against the overlay (same MET / MISSING / `ACCEPTANCE:` vocabulary the Acceptance Agent uses).
Both are deliberately boring data shapes so the pack-format stream can replace them wholesale.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .change_risk import DEFAULT_AREAS, gate_tier
from .core import emit_event, json_hash, make_id


class OnboardingError(ValueError):
    """Something the agent or the operator can fix, phrased for them."""


#: The versioned overlay lives in `artifacts` (one row per applied version), so the audit
#: trail's change journal, export and retention already cover it — no new table.
OVERLAY_ARTIFACT_TYPE = "configuration_overlay"

#: The whole of what a customer may configure. Anything outside these sections is not an
#: overlay change — it is a governed build. The pack-format stream owns the real schema.
OVERLAY_SECTIONS = ("org", "roles", "teams", "approval_limits", "slas", "fields", "forms",
                    "integrations", "branding", "rules")
#: Sections whose value is a mapping merged key by key; a key set to null is removed.
_MAPPING_SECTIONS = ("org", "approval_limits", "slas", "branding")
#: Sections whose value is a list of {key: ...} entries merged by `key`;
#: {"key": k, "remove": true} takes an entry away.
_LIST_SECTIONS = ("roles", "teams", "fields", "forms", "integrations", "rules")

_FIELD_TYPES = ("text", "number", "date", "choice", "boolean")
_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
#: A mapping key that smells like a credential. An overlay is configuration a customer edits
#: and exports; a secret in it would be a secret in a diff preview, an event and an artifact.
_SECRET_KEY = re.compile(r"(?:^|_)(?:password|passwd|secret|token|api_key|apikey|credential|"
                         r"private_key)(?:$|_)", re.IGNORECASE)
_HEX_COLOUR = re.compile(r"^#[0-9a-fA-F]{6}$")


def empty_overlay() -> dict[str, Any]:
    out: dict[str, Any] = {"version": 0}
    for section in OVERLAY_SECTIONS:
        out[section] = {} if section in _MAPPING_SECTIONS else []
    return out


def _secret_keys(node: Any, where: str) -> list[str]:
    found: list[str] = []
    if isinstance(node, Mapping):
        for key, value in node.items():
            spot = f"{where}.{key}" if where else str(key)
            if _SECRET_KEY.search(str(key)):
                found.append(spot)
            found.extend(_secret_keys(value, spot))
    elif isinstance(node, (list, tuple)):
        for i, item in enumerate(node):
            found.extend(_secret_keys(item, f"{where}[{i}]"))
    return found


def _entries(overlay: Mapping[str, Any], section: str) -> list[dict[str, Any]]:
    value = overlay.get(section)
    return [e for e in value if isinstance(e, Mapping)] if isinstance(value, list) else []


def _keys(overlay: Mapping[str, Any], section: str) -> list[str]:
    return [str(e.get("key") or "") for e in _entries(overlay, section)]


def validate_overlay(overlay: Any) -> list[str]:
    """Why this overlay is not valid, as sentences; empty when it is.

    Fail closed: an unknown section, a malformed entry or a credential-shaped key is refused
    here, which is what forces work the overlay cannot express onto the governed-build road
    instead of letting it hide inside a config write.
    """
    if not isinstance(overlay, Mapping):
        return ["the overlay must be a mapping of sections."]
    problems: list[str] = []
    known = set(OVERLAY_SECTIONS) | {"version"}
    for key in overlay:
        if str(key) not in known:
            problems.append(f"'{key}' is not an overlay section; a change outside "
                            f"{', '.join(OVERLAY_SECTIONS)} is a governed build, not an overlay "
                            "edit.")
    for spot in _secret_keys({k: v for k, v in overlay.items() if k != "version"}, ""):
        problems.append(f"'{spot}' looks like a credential; secrets never go in an overlay — "
                        "connect the integration through BOSS's connections instead.")
    for section in _MAPPING_SECTIONS:
        if section in overlay and not isinstance(overlay[section], Mapping):
            problems.append(f"'{section}' must be a mapping.")
    for section in _LIST_SECTIONS:
        value = overlay.get(section)
        if section in overlay and not isinstance(value, list):
            problems.append(f"'{section}' must be a list of entries with a 'key'.")
            continue
        # FAIL CLOSED ON THE ENTRIES TOO: _entries/_keys skip a non-mapping, so without this
        # line a bare string (e.g. roles: ["admin"]) would merge, validate silent, and persist.
        for i, entry in enumerate(value or []):
            if not isinstance(entry, Mapping):
                problems.append(f"{section}: entry [{i}] must be a mapping with a 'key', not "
                                f"{type(entry).__name__}.")
        keys = _keys(overlay, section)
        for key in keys:
            if not _KEY_RE.match(key):
                problems.append(f"{section}: '{key}' is not a key (lowercase letters, digits "
                                "and underscores, starting with a letter).")
        if len(keys) != len(set(keys)):
            problems.append(f"{section}: entry keys must be unique.")
    org = overlay.get("org")
    if isinstance(org, Mapping) and "name" in org and not str(org.get("name") or "").strip():
        problems.append("org.name must be a non-empty name.")
    role_keys = set(_keys(overlay, "roles"))
    for team in _entries(overlay, "teams"):
        for member in team.get("roles") or []:
            if str(member) not in role_keys:
                problems.append(f"teams: '{team.get('key')}' names role '{member}', which the "
                                "overlay does not declare.")
    limits = overlay.get("approval_limits")
    if isinstance(limits, Mapping):
        for role, amount in limits.items():
            if str(role) not in role_keys:
                problems.append(f"approval_limits: '{role}' is not a declared role.")
            if not isinstance(amount, (int, float)) or isinstance(amount, bool) or amount < 0:
                problems.append(f"approval_limits: '{role}' must be a number of dollars >= 0.")
    slas = overlay.get("slas")
    if isinstance(slas, Mapping):
        for name, sla in slas.items():
            hours = sla.get("hours") if isinstance(sla, Mapping) else None
            if not isinstance(hours, (int, float)) or isinstance(hours, bool) or hours <= 0:
                problems.append(f"slas: '{name}' must state positive hours.")
    for field in _entries(overlay, "fields"):
        if str(field.get("type") or "") not in _FIELD_TYPES:
            problems.append(f"fields: '{field.get('key')}' must have a type in "
                            f"{', '.join(_FIELD_TYPES)}.")
        if str(field.get("type")) == "choice" and not field.get("options"):
            problems.append(f"fields: choice field '{field.get('key')}' needs options.")
    field_keys = set(_keys(overlay, "fields"))
    for form in _entries(overlay, "forms"):
        for named in form.get("fields") or []:
            if str(named) not in field_keys:
                problems.append(f"forms: '{form.get('key')}' names field '{named}', which the "
                                "overlay does not declare.")
    for integration in _entries(overlay, "integrations"):
        if not str(integration.get("provider") or "").strip():
            problems.append(f"integrations: '{integration.get('key')}' must name its provider.")
    branding = overlay.get("branding")
    if isinstance(branding, Mapping):
        colours = branding.get("colors")
        if colours is not None and not isinstance(colours, Mapping):
            problems.append("branding.colors must be a mapping of names to #rrggbb values.")
        for name, value in (colours or {}).items() if isinstance(colours, Mapping) else ():
            if not _HEX_COLOUR.match(str(value or "")):
                problems.append(f"branding.colors.{name} must be a #rrggbb colour.")
    for rule in _entries(overlay, "rules"):
        if not str(rule.get("text") or "").strip():
            problems.append(f"rules: '{rule.get('key')}' must say its rule in words.")
    return problems


# ── the stored overlay ────────────────────────────────────────────────────────────────────────

def current_overlay(connection: Connection, project_id: str) -> dict[str, Any]:
    """The project's applied overlay: the newest `configuration_overlay` artifact, else empty."""
    # ORDERED BY THE OVERLAY'S OWN VERSION, never by created_at alone: Postgres's now() is
    # transaction-stable, so two versions applied in one transaction tie on created_at and a
    # random-id tiebreak would read back whichever sorted higher.
    row = connection.execute(
        text("""SELECT content FROM artifacts
                 WHERE project_id = :p AND artifact_type = :t
                 ORDER BY COALESCE((content #>> '{overlay,version}')::int, 0) DESC,
                          created_at DESC, id DESC LIMIT 1"""),
        {"p": project_id, "t": OVERLAY_ARTIFACT_TYPE},
    ).mappings().first()
    content = row["content"] if row else None
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            content = None
    if isinstance(content, Mapping) and isinstance(content.get("overlay"), Mapping):
        return dict(content["overlay"])
    return empty_overlay()


def merge_overlay(base: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, Any]:
    """`base` with `changes` folded in (see _MAPPING_SECTIONS / _LIST_SECTIONS for the rules).
    Unknown sections are carried through so `validate_overlay` can refuse them BY NAME."""
    out: dict[str, Any] = json.loads(json.dumps(dict(base)))
    for section, incoming in changes.items():
        if section == "version":
            continue
        if section in _MAPPING_SECTIONS and isinstance(incoming, Mapping):
            merged = dict(out.get(section) or {})
            for key, value in incoming.items():
                if value is None:
                    merged.pop(str(key), None)
                else:
                    merged[str(key)] = value
            out[section] = merged
        elif section in _LIST_SECTIONS and isinstance(incoming, list):
            merged_list = [dict(e) for e in out.get(section) or [] if isinstance(e, Mapping)]
            by_key = {str(e.get("key")): i for i, e in enumerate(merged_list)}
            for entry in incoming:
                if not isinstance(entry, Mapping):
                    merged_list.append(entry)  # validate_overlay refuses it with a sentence
                    continue
                key = str(entry.get("key") or "")
                if entry.get("remove") is True:
                    merged_list = [e for e in merged_list
                                   if not (isinstance(e, Mapping) and str(e.get("key")) == key)]
                    by_key = {str(e.get("key")): i for i, e in enumerate(merged_list)
                              if isinstance(e, Mapping)}
                elif key in by_key:
                    merged_list[by_key[key]] = {k: v for k, v in entry.items() if k != "remove"}
                else:
                    by_key[key] = len(merged_list)
                    merged_list.append({k: v for k, v in entry.items() if k != "remove"})
            out[section] = merged_list
        else:
            out[section] = incoming
    return out


def _said(base: Mapping[str, Any], changes: Mapping[str, Any]) -> list[str]:
    """The diff in the customer's language, one line per touched thing."""
    lines: list[str] = []
    for section, incoming in changes.items():
        if section == "version":
            continue
        if section in _MAPPING_SECTIONS and isinstance(incoming, Mapping):
            have = base.get(section) or {}
            for key, value in incoming.items():
                old = have.get(str(key)) if isinstance(have, Mapping) else None
                if value is None:
                    lines.append(f"removes {section}.{key} (was {json.dumps(old)})")
                elif old is None:
                    lines.append(f"sets {section}.{key} to {json.dumps(value)}")
                elif old != value:
                    lines.append(f"changes {section}.{key} from {json.dumps(old)} "
                                 f"to {json.dumps(value)}")
        elif section in _LIST_SECTIONS and isinstance(incoming, list):
            have_keys = set(_keys(base, section))
            for entry in incoming:
                key = str(entry.get("key") or "?") if isinstance(entry, Mapping) else "?"
                noun = section[:-1] if section.endswith("s") else section
                if isinstance(entry, Mapping) and entry.get("remove") is True:
                    lines.append(f"removes {noun} '{key}'")
                elif key in have_keys:
                    lines.append(f"updates {noun} '{key}'")
                else:
                    lines.append(f"adds {noun} '{key}'")
        else:
            lines.append(f"replaces the whole '{section}' section")
    return lines or ["changes nothing"]


def _preview_id(base: Mapping[str, Any], changes: Mapping[str, Any]) -> str:
    """One id for ONE diff over ONE base. Apply recomputes it, so a diff that was never
    previewed, a preview edited after the fact, or a base that moved underneath (someone else
    applied first) all refuse with the same sentence — no stored state to race."""
    return json_hash({"base_version": int(base.get("version") or 0), "changes": dict(changes)})


# ── preview, confirm, apply ───────────────────────────────────────────────────────────────────

def preview_overlay_change(connection: Connection, project_id: str, *, actor: str,
                           changes: Any) -> dict[str, Any]:
    """What this diff would do, in plain words, and the `preview_id` an apply must echo.
    Writes nothing, whatever it is handed. The preview itself is audited."""
    if not isinstance(changes, Mapping) or not changes:
        return {"ok": False, "problems": ["changes must be a non-empty mapping of overlay "
                                          "sections."], "preview_id": None}
    base = current_overlay(connection, project_id)
    merged = merge_overlay(base, changes)
    problems = validate_overlay(merged)
    preview_id = _preview_id(base, changes)
    lines = _said(base, changes)
    emit_event(connection, project_id, "onboarding.overlay.previewed", actor,
               "configuration_overlay", preview_id,
               {"base_version": int(base.get("version") or 0), "would": lines,
                "valid": not problems, "problems": problems[:10]})
    if problems:
        return {"ok": False, "preview_id": None, "problems": problems, "would": lines,
                "note": "This cannot be applied as an overlay. If the ask is real, it is a "
                        "governed build: classify it with onboarding.customization.route as a "
                        "governed_code_task instead."}
    return {"ok": True, "preview_id": preview_id, "would": lines, "problems": [],
            "base_version": int(base.get("version") or 0),
            "note": "Show these lines to the customer. Apply only after they confirm, echoing "
                    "this preview_id with confirmed=true."}


def apply_overlay_change(connection: Connection, settings: Any, project_id: str, *, actor: str,
                         changes: Any, preview_id: Any, confirmed: Any) -> dict[str, Any]:
    """Write the overlay — only a previewed, confirmed, valid diff ever gets here past the
    three refusals below. The write is an `artifacts` row (versioned) plus an audit event."""
    if confirmed is not True:
        return {"ok": False, "applied": False,
                "problems": ["not applied: the customer has not confirmed this change. Preview "
                             "it, show them what it would do, and apply only on their yes."]}
    if not isinstance(changes, Mapping) or not changes:
        return {"ok": False, "applied": False,
                "problems": ["changes must be a non-empty mapping of overlay sections."]}
    base = current_overlay(connection, project_id)
    expected = _preview_id(base, changes)
    if str(preview_id or "") != expected:
        return {"ok": False, "applied": False,
                "problems": ["not applied: this exact diff was not previewed against the "
                             "current overlay (the preview is stale or the diff changed). "
                             "Preview it again and re-confirm."]}
    merged = merge_overlay(base, changes)
    problems = validate_overlay(merged)
    if problems:
        return {"ok": False, "applied": False, "problems": problems}
    version = int(base.get("version") or 0) + 1
    merged["version"] = version
    from ..config import get_settings
    from .core import create_artifact

    artifact_id = create_artifact(
        connection, settings or get_settings(), project_id, None, OVERLAY_ARTIFACT_TYPE,
        f"Configuration overlay v{version}",
        {"overlay": merged, "applied_by": actor, "preview_id": expected,
         "would": _said(base, changes)})
    emit_event(connection, project_id, "onboarding.overlay.applied", actor,
               "configuration_overlay", artifact_id,
               {"version": version, "preview_id": expected, "did": _said(base, changes)})
    return {"ok": True, "applied": True, "version": version, "artifact_id": artifact_id,
            "did": _said(base, changes)}


# ── the pack's acceptance contract, over the overlay ─────────────────────────────────────────
# A minimal local stand-in for the Solution Pack's acceptance tests (the pack-format stream
# owns the real contract): each item is judged on the overlay as data, in the same
# MET / MISSING / `ACCEPTANCE:` words the Acceptance Agent answers in, so the agent can read
# the result and explain it without translating vocabularies.

def _ac_org(o: Mapping[str, Any]) -> tuple[bool, str]:
    name = str((o.get("org") or {}).get("name") or "").strip()
    return bool(name), (f"org.name = {name!r}" if name else "org.name is not set")


def _ac_roles(o: Mapping[str, Any]) -> tuple[bool, str]:
    keys = _keys(o, "roles")
    return bool(keys), (f"roles: {', '.join(keys)}" if keys else "no roles declared")


def _ac_limits(o: Mapping[str, Any]) -> tuple[bool, str]:
    limits = o.get("approval_limits") or {}
    keys = set(_keys(o, "roles"))
    missing = sorted(keys - {str(k) for k in limits})
    return (bool(keys) and not missing,
            "every role has an approval limit" if keys and not missing
            else f"roles without an approval limit: {', '.join(missing) or '(no roles)'}")


def _ac_slas(o: Mapping[str, Any]) -> tuple[bool, str]:
    slas = o.get("slas") or {}
    return bool(slas), (f"SLAs: {', '.join(sorted(str(k) for k in slas))}" if slas
                        else "no SLA declared")


def _ac_forms(o: Mapping[str, Any]) -> tuple[bool, str]:
    forms = _keys(o, "forms")
    return bool(forms), (f"forms: {', '.join(forms)}" if forms else "no intake form declared")


def _ac_valid(o: Mapping[str, Any]) -> tuple[bool, str]:
    problems = validate_overlay(o)
    return not problems, ("the overlay validates" if not problems else "; ".join(problems[:3]))


ACCEPTANCE_CHECKS: tuple[tuple[str, str, Any], ...] = (
    ("AC-1", "The organization is named.", _ac_org),
    ("AC-2", "At least one role is declared.", _ac_roles),
    ("AC-3", "Every declared role has an approval limit.", _ac_limits),
    ("AC-4", "At least one SLA is declared.", _ac_slas),
    ("AC-5", "At least one intake form is declared.", _ac_forms),
    ("AC-6", "The whole overlay validates against the overlay interface.", _ac_valid),
)


def run_acceptance(connection: Connection, project_id: str, *, actor: str) -> dict[str, Any]:
    """Run the pack's acceptance contract against the applied overlay and say the result in
    both vocabularies: the gate's (`items`, `acceptance`) and the customer's (`plain`)."""
    overlay = current_overlay(connection, project_id)
    items: list[dict[str, Any]] = []
    plain: list[str] = []
    for item_id, said, check in ACCEPTANCE_CHECKS:
        met, evidence = check(overlay)
        items.append({"id": item_id, "text": said, "status": "MET" if met else "MISSING",
                      "evidence": evidence})
        plain.append(f"{said} — {'yes' if met else 'not yet'}: {evidence}.")
    met_all = all(i["status"] == "MET" for i in items)
    emit_event(connection, project_id, "onboarding.acceptance.ran", actor,
               "configuration_overlay", f"v{int(overlay.get('version') or 0)}",
               {"acceptance": "MET" if met_all else "NOT MET",
                "items": [{"id": i["id"], "status": i["status"]} for i in items]})
    return {"items": items, "acceptance": "MET" if met_all else "NOT MET", "plain": plain,
            "overlay_version": int(overlay.get("version") or 0)}


# ── routing a post-go-live customization ──────────────────────────────────────────────────────

#: The agent's declared-area words normalised onto change_risk's sensitive-area names — a
#: vocabulary map for what the AGENT already decided the change touches, never a classifier
#: of the customer's request (the request's words are never read here).
_AREA_WORDS = {
    "approval": "governance", "approvals": "governance", "approval_limits": "governance",
    "authentication": "auth", "authn": "auth", "login": "auth", "sign_in": "auth",
    "signin": "auth", "sso": "auth", "identity": "auth", "sessions": "auth",
    "authorization": "permissions", "authz": "permissions", "rbac": "permissions",
    "billing": "payments", "checkout": "payments", "invoicing": "payments", "payment": "payments",
    "secret": "secrets", "credentials": "secrets",
    "migration": "migrations", "schema": "migrations",
}
#: change_risk's sensitive areas: a declared touch on any of them is tier 3, the same answer
#: `gate_tier` gives for a path inside them. Derived, not restated, so the two cannot drift.
HIGH_RISK_AREAS: frozenset[str] = frozenset(DEFAULT_AREAS)


def governed_task_tier(paths: Iterable[str], areas: Iterable[str]) -> tuple[int, str]:
    """(tier, reason) for a governed code task, from the repo's one risk machinery.

    `paths` go through `change_risk.gate_tier` exactly as a build plan's do; `areas` are the
    agent's own statement of what the change touches, normalised onto the same area names.
    The floor is tier 2: a customization that could not be an overlay edit is never below the
    config-level gate, and a sensitive touch raises it to 3. Nothing lowers it.
    """
    declared = {_AREA_WORDS.get(a, a) for a in
                (str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
                 for raw in areas) if a}
    sensitive = sorted(declared & HIGH_RISK_AREAS)
    verdict = gate_tier(rigor_tier=2, paths=[str(p) for p in paths if str(p).strip()])
    tier = max(2, verdict.tier, 3 if sensitive else 0)
    if sensitive and tier == 3 and verdict.tier < 3:
        reason = (f"tier 3: the change touches {', '.join(sensitive)} — a sensitive area stays "
                  "high-risk, whatever the overlay could express.")
    elif verdict.tier == 3:
        reason = verdict.reason
    else:
        reason = "tier 2: a config-level governed change outside every sensitive area."
    return tier, reason


def route_customization(connection: Connection, settings: Any, project_id: str, *, actor: str,
                        kind: Any, title: Any = "", summary: Any = "", changes: Any = None,
                        paths: Any = None, areas: Any = None) -> dict[str, Any]:
    """Act on the agent's classification of one customization request.

    `kind` is the AGENT'S decision, made on the agent-turn path: `overlay_diff` (configuration
    the overlay can express) or `governed_code_task` (anything else). This function never
    reclassifies; it enforces and records:

    * overlay_diff → a PREVIEW (never an apply: confirmation and apply go through
      onboarding.overlay.apply). A diff the overlay interface refuses comes back with the
      governed-build road named, so "sneak it into config" fails closed.
    * governed_code_task → a `tasks` row at the tier `governed_task_tier` says, for the
      governed build pipeline (code_task_service.start_code_task reads task_id + risk_tier).
      No overlay write happens on this road, structurally: there is no call that could.

    Every classification is audited (`onboarding.customization.classified`).
    """
    kind_said = str(kind or "").strip().lower()
    title_said = str(title or "").strip() or "Customization request"
    if kind_said == "overlay_diff":
        preview = preview_overlay_change(connection, project_id, actor=actor, changes=changes)
        emit_event(connection, project_id, "onboarding.customization.classified", actor,
                   "configuration_overlay", str(preview.get("preview_id") or "refused"),
                   {"kind": "overlay_diff", "title": title_said,
                    "previewed": bool(preview.get("ok")),
                    "problems": list(preview.get("problems") or [])[:10]})
        return {"kind": "overlay_diff", **preview}
    if kind_said == "governed_code_task":
        tier, reason = governed_task_tier(
            [str(p) for p in (paths or []) if str(p or "").strip()],
            [str(a) for a in (areas or []) if str(a or "").strip()])
        task_id = make_id("tsk")
        description = "\n".join(filter(None, [
            str(summary or "").strip(),
            f"Routed by the onboarding agent as a governed code task ({reason})",
            ("Declared paths: " + ", ".join(str(p) for p in paths)) if paths else "",
            ("Declared areas: " + ", ".join(str(a) for a in areas)) if areas else "",
        ]))
        connection.execute(
            text("""INSERT INTO tasks (id, project_id, title, description, priority, risk_tier,
                                       dedupe_key)
                    VALUES (:id, :p, :title, :descr, :prio, :risk, :dedupe)"""),
            {"id": task_id, "p": project_id, "title": title_said[:200], "descr": description,
             "prio": "p1" if tier >= 3 else "p2", "risk": tier, "dedupe": task_id})
        emit_event(connection, project_id, "onboarding.customization.classified", actor,
                   "task", task_id,
                   {"kind": "governed_code_task", "title": title_said, "risk_tier": tier,
                    "reason": reason, "areas": [str(a) for a in (areas or [])][:10],
                    "paths": [str(p) for p in (paths or [])][:20]})
        return {"kind": "governed_code_task", "ok": True, "task_id": task_id,
                "risk_tier": tier, "reason": reason,
                "note": "No overlay was written. The task runs through the governed build "
                        "pipeline at this tier; tier 3 needs a person on the plan and two at "
                        "the merge."}
    return {"ok": False,
            "problems": [f"kind must be overlay_diff or governed_code_task, not {kind!r}. "
                         "Decide which this request is and call again."]}


# ── the skill executors (registered from skill_executors' tail import) ───────────────────────

def _playbook_text(context: Any, skill_id: str) -> dict[str, Any]:
    """The guided-setup playbook, read from the spec pack like every shipped SKILL.md guide."""
    from pathlib import Path

    import yaml

    root = Path(getattr(getattr(context, "settings", None), "specpack_root", "") or "")
    if not (root / "skills").is_dir():
        root = Path(__file__).resolve().parents[3] / "packages" / "specpack"
    spec = yaml.safe_load((root / "skills" / "onboarding.yaml").read_text(encoding="utf-8"))
    entry = next((s for s in spec.get("skills") or [] if s.get("id") == skill_id), None)
    rel = str(((entry or {}).get("policy") or {}).get("playbook") or "")
    if not rel or ".." in Path(rel).parts:
        raise OnboardingError(f"skill {skill_id!r} names no playbook.")
    body = (root / "skills" / rel).read_text(encoding="utf-8")
    if body.startswith("---"):
        body = body.split("---", 2)[-1].lstrip("\n")
    return {"text": f"Guide: {skill_id}. It explains how; it grants nothing.\n\n{body}"}


def _register() -> None:
    """Called from skill_executors' tail, so the executors exist wherever skills resolve."""
    from .skill_executors import register_executor

    def _who(context: Any) -> str:
        # THE AGENT IS THE ACTOR ON THE AUDIT ROW. The runtime's permission gate sets `caller`
        # to the role whose grant was cashed in (skill_runtime.invoke); the loop's own `actor`
        # is plumbing ("agent_loop", "workflow"), which is not who decided anything.
        return str(getattr(context, "caller", None) or context.actor)

    @register_executor("onboarding.guided_setup")
    def execute_guided_setup(context: Any, inputs: dict[str, Any]) -> dict[str, Any]:
        return _playbook_text(context, "onboarding.guided_setup")

    @register_executor("onboarding.overlay.preview")
    def execute_overlay_preview(context: Any, inputs: dict[str, Any]) -> dict[str, Any]:
        return preview_overlay_change(context.connection, context.project_id,
                                      actor=_who(context), changes=inputs.get("changes"))

    @register_executor("onboarding.overlay.apply")
    def execute_overlay_apply(context: Any, inputs: dict[str, Any]) -> dict[str, Any]:
        return apply_overlay_change(context.connection, context.settings, context.project_id,
                                    actor=_who(context), changes=inputs.get("changes"),
                                    preview_id=inputs.get("preview_id"),
                                    confirmed=inputs.get("confirmed"))

    @register_executor("onboarding.acceptance.run")
    def execute_acceptance_run(context: Any, inputs: dict[str, Any]) -> dict[str, Any]:
        return run_acceptance(context.connection, context.project_id, actor=_who(context))

    @register_executor("onboarding.customization.route")
    def execute_customization_route(context: Any, inputs: dict[str, Any]) -> dict[str, Any]:
        return route_customization(
            context.connection, context.settings, context.project_id, actor=_who(context),
            kind=inputs.get("kind"), title=inputs.get("title"), summary=inputs.get("summary"),
            changes=inputs.get("changes"), paths=inputs.get("paths"),
            areas=inputs.get("areas"))
