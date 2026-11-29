"""IN-FLIGHT RUNS STAY ON THE BOSS CODE THEY STARTED ON (BOSSAPP-1518, ONE_RUN_ENGINE §3.10).

WHY THIS EXISTS
---------------
Only a run's workflow DEFINITION was pinned (`workflow_version_id`). A BOSS upgrade changed the
capability code under a running run, so a run that waited days on an approval resumed on
different behaviour and nothing said so.

WHAT IS PINNED, AND HOW
-----------------------
* Every run records `code_version` when it starts: the BOSS release (`boss_engine.__version__`),
  the release commit when the image is stamped (`BOSS_SOURCE_SHA`), and the version of the
  HANDLER every step of its definition names (`Capability.version`, default 1).
* Every step row records the handler it was claimed with (`handler`, `handler_version`) and the
  versions of everything pinning does NOT cover (`code_version`; below). The same record goes on
  the step's `workflow.step_leased` event, so a changed behaviour is traceable to its version.
* `workflows.claim_step` calls `check_claim` before it leases a step. The step's pinned handler
  version (its row's, else the run's) against the one this process runs:
    - the same: the step is claimed as before;
    - the running handler declares the old one in `compatible_with`: the step is claimed on the
      new code and `workflow.step_code_upgraded` notes it on the run's timeline;
    - anything else: NOTHING IS EXECUTED. The step stays ready, the run is held (`paused`, with
      `code_hold`), `workflow.run_held_for_code` says why, and a PERSON IS ASKED: one open
      decision per held run (`ensure_card`, in Needs you), whose options BOSS carries out when
      chosen — *resume on the new behaviour* (`accept_code_change`), *migrate* the run to the
      running code (`workflows.migrate_run(platform=True)`, rolled back newest first, the hold
      coming back with it) or *cancel*. The run page offers the same two answers beside Stop
      (workflow_run_actions). Answering needs what a platform migration needs
      (workflow_run:compensate / workflow_manage). Never a silent change of behaviour; no
      paused → running write skips the hold.
* `upgrade_receipt` (GET /v1/workflow-code/receipt) lists the runs held this way and the runs in
  flight that started on another release.

WHAT IT DOES NOT COVER (recorded, not pinned)
---------------------------------------------
The agent kernel and its recovery policy, prompts and agent instructions, model routing,
capability code that is not a versioned handler (custom steps, agent-work steps, KG and
external-agent steps, and everything a capability's implementation calls), shared libraries.
They change under a running run; `uncovered()` writes their versions into each step's record.

NOT IN THIS SLICE: shipping a handler's previous major version beside the new one, so a held run
could *resume on the old behaviour*. Until handlers keep their old code for a release, that
option is shown as unavailable on the card, with the reason; a bump without `compatible_with`
holds the run instead. A run started before this record existed (an empty `code_version`) is
pinned to v1 of every handler (every handler was v1 before the record), so a release that
bumps one incompatibly holds it too.

ALSO NOT COVERED: a step already `waiting` on async work (a build, a preview, a deploy) when BOSS
is upgraded finishes on the new handler code; its completion is not checked against the pin.
The check is at the claim. Enforcing a bump: engine/tests/test_a_capability_change_bumps_its_
version.py fails when a capability's shape or tool handler changes without a version bump.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .core import emit_event, now_utc
from .workflow_capabilities import CAPABILITIES

#: The step kinds a handler runs (the runner's kinds plus anything else a worker leases). Control
#: steps (condition, parallel, join, decision, timer, ...) are the engine's own and never leased.
CONTROL_KINDS = frozenset({"condition", "parallel", "join", "bounded_loop", "for_each",
                           "decision", "timer", "subworkflow"})
FINISHED_STEP_STATES = frozenset({"succeeded", "skipped", "failed", "deadlettered",
                                  "cancelled"})
TERMINAL_RUN_STATES = frozenset({"completed", "failed", "deadlettered", "cancelled",
                                 "compensated"})
HOLD_KIND = "code_version"
#: Bounds on what a receipt returns (it is read by a person; a list is never unbounded).
RECEIPT_LIMIT = 200

_OLD_BEHAVIOUR_UNAVAILABLE = (
    "BOSS does not keep a handler's previous version yet, so this run cannot go on with the "
    "behaviour it started with")


# ── what this process runs ──────────────────────────────────────────────────────────────────────

def _stamp() -> Optional[str]:
    value = (os.environ.get("BOSS_SOURCE_SHA") or "").strip().lower()
    return value if re.fullmatch(r"[0-9a-f]{7,40}", value) else None


def running_code() -> dict[str, Any]:
    """The BOSS this process is: its release and, when the image is stamped, its commit."""
    from .. import __version__

    return {"boss": __version__, "commit": _stamp()}


def release_label(code: Optional[Mapping[str, Any]]) -> str:
    code = code or {}
    if code.get("legacy") or not code:
        return "a release from before pinning"
    commit = str(code.get("commit") or "")
    return f"{code.get('boss') or 'unknown'}" + (f"@{commit[:12]}" if commit else "")


_UNCOVERED: Optional[dict[str, str]] = None


def _fingerprint(*parts: Path) -> str:
    digest = hashlib.sha256()
    try:
        for part in parts:
            files = sorted(part.rglob("*.py")) if part.is_dir() else [part]
            for path in files:
                digest.update(path.name.encode())
                digest.update(path.read_bytes())
    except OSError:  # an unreadable tree still answers, as "unknown"
        return "unknown"
    return digest.hexdigest()[:12]


def uncovered() -> dict[str, str]:
    """The version of every component pinning does NOT cover, as this process runs it. Computed
    once per process (a few small trees hashed; a constant-size dict kept)."""
    global _UNCOVERED
    if _UNCOVERED is None:
        root = Path(__file__).resolve().parents[1]
        release = release_label(running_code())
        _UNCOVERED = {
            "release": release,
            # The agent kernel: its loop, its policies and its recovery.
            "kernel": _fingerprint(root / "kernel"),
            # Model routing and the router.
            "model_router": _fingerprint(root / "services" / "model_router"),
            # The capability code that is not a versioned handler: what a capability's tool
            # call and the runner's own branches do (workflow_capability_runner).
            "capability_code": _fingerprint(root / "services" / "workflow_capability_runner.py"),
            # Prompts and agent instructions live across the code and the roles' rows; they are
            # not versioned on their own and change with the release.
            "prompts": release,
            # git, sandbox, egress and the rest of what handlers call.
            "shared_libs": release,
        }
    return dict(_UNCOVERED)


# ── handlers ────────────────────────────────────────────────────────────────────────────────────

def handler_of(step: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """The handler a step names, with the version this process runs. Only registry capabilities
    are versioned (`versioned`); every other step kind is version 1 and listed as uncovered."""
    step = step or {}
    kind = str(step.get("kind") or "")
    binding = step.get("binding") or {}
    if kind == "capability":
        if binding.get("agent_work"):
            name = "agent_work"
        elif binding.get("custom_step"):
            name = "custom_step"
        else:
            name = str(binding.get("capability") or "")
            capability = CAPABILITIES.get(name)
            if capability is not None:
                return {"name": name, "version": int(capability.version),
                        "compatible_with": [int(v) for v in capability.compatible_with],
                        "versioned": True}
    else:
        name = kind
    return {"name": name or kind or "unknown", "version": 1, "compatible_with": [],
            "versioned": False}


def code_version_for(spec: Mapping[str, Any]) -> dict[str, Any]:
    """What a run records when it starts: the release, and every handler its steps name."""
    handlers: dict[str, int] = {}
    for step in spec.get("steps") or []:
        if str(step.get("kind") or "") in CONTROL_KINDS:
            continue
        handler = handler_of(step)
        handlers[handler["name"]] = int(handler["version"])
    return {**running_code(), "handlers": dict(sorted(handlers.items()))}


def _json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


#: EVERY HANDLER WAS VERSION 1 BEFORE THIS RECORD EXISTED. A run started before it (an empty
#: `code_version`) is pinned to v1 of every handler — never to whatever code first claims it, or
#: a release that bumps a handler incompatibly would run it on new code silently.
LEGACY_HANDLER_VERSION = 1


def pinned_version(run: Mapping[str, Any], row: Mapping[str, Any], name: str) -> Optional[int]:
    """The handler version a step is pinned to: its row's (a step claimed before keeps the
    version it was claimed on), else the run's (recorded at start); v1 for a run from before
    the record; None for a handler a non-empty record does not name (a step a definition
    migration added after the run started)."""
    if row.get("handler") == name and row.get("handler_version") is not None:
        return int(row["handler_version"])
    recorded = _json(run.get("code_version"), {}) or {}
    if not recorded:
        return LEGACY_HANDLER_VERSION
    handlers = recorded.get("handlers") or {}
    if name in handlers and handlers[name] is not None:
        return int(handlers[name])
    return None


def legacy_record(spec: Mapping[str, Any]) -> dict[str, Any]:
    """What a run from before the record is pinned to: v1 of every handler it names."""
    names = {handler_of(s)["name"] for s in spec.get("steps") or []
             if str(s.get("kind") or "") not in CONTROL_KINDS}
    return {"boss": None, "commit": None, "legacy": True,
            "handlers": {n: LEGACY_HANDLER_VERSION for n in sorted(names)}}


def verdict(pinned: Optional[int], current: Mapping[str, Any]) -> str:
    """same | compatible | incompatible | unpinned — the one rule (a table test holds it)."""
    if pinned is None:
        return "unpinned"
    if int(pinned) == int(current["version"]):
        return "same"
    if int(pinned) in {int(v) for v in current.get("compatible_with") or ()}:
        return "compatible"
    return "incompatible"


# ── the claim ───────────────────────────────────────────────────────────────────────────────────

def check_claim(connection: Connection, run: Mapping[str, Any], row: Mapping[str, Any],
                template: Mapping[str, Any], spec: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """Called by `workflows.claim_step` with the run's row locked, before the step is leased.
    Returns the stamp to write on the leased step ({handler, handler_version, code_version}), or
    None when the run was held instead — then nothing may be leased or executed."""
    handler = handler_of(template or {"kind": row.get("step_kind")})
    pinned = pinned_version(run, row, handler["name"])
    said = verdict(pinned, handler)
    recorded = _json(run.get("code_version"), {}) or {}
    if not recorded:
        # A RUN FROM BEFORE THIS RECORD: written down as what it is, v1 of every handler.
        recorded = legacy_record(spec)
        connection.execute(text(
            "UPDATE workflow_runs SET code_version = CAST(:c AS JSONB) WHERE id = :id "
            "AND code_version = '{}'::jsonb"), {"id": run["id"], "c": json.dumps(recorded)})
        run = {**dict(run), "code_version": recorded}
    if said == "unpinned":
        # A handler the run's record does not name (a step a definition migration added after
        # the run started): pinned now, to the code that claims it, and recorded.
        repin(connection, run, {handler["name"]: int(handler["version"])})
    if said == "incompatible":
        hold(connection, run, row, spec)
        return None
    if said == "compatible":
        _emit(connection, run, "workflow.step_code_upgraded", {
            "workflow_step_run_id": row["id"], "step_id": row["step_id"],
            "handler": handler["name"], "from_version": pinned, "to_version": handler["version"],
            "note": (f"{handler['name']} moved from v{pinned} to v{handler['version']}, which "
                     f"declares it compatible; this step runs on the new code."),
        })
    return {"handler": handler["name"], "handler_version": int(handler["version"]),
            "code_version": {**uncovered(), "handler": f"{handler['name']}@{handler['version']}",
                             "handler_versioned": bool(handler["versioned"])}}


def _incompatible(connection: Connection, run: Mapping[str, Any],
                  spec: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every handler the rest of this run would reach on code it did not start on."""
    rows = connection.execute(text(
        "SELECT id, step_id, step_kind, status, handler, handler_version FROM workflow_step_runs "
        "WHERE workflow_run_id = :r"), {"r": run["id"]}).mappings().all()
    templates = {str(s.get("id")): s for s in spec.get("steps") or []}
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row["status"] in FINISHED_STEP_STATES or row["step_kind"] in CONTROL_KINDS:
            continue
        handler = handler_of(templates.get(str(row["step_id"])) or {"kind": row["step_kind"]})
        pinned = pinned_version(run, row, handler["name"])
        if verdict(pinned, handler) != "incompatible":
            continue
        entry = found.setdefault(handler["name"], {
            "handler": handler["name"], "from_version": pinned,
            "to_version": int(handler["version"]), "steps": []})
        entry["steps"].append(str(row["step_id"]))
    return sorted(found.values(), key=lambda e: e["handler"])


def hold(connection: Connection, run: Mapping[str, Any], row: Mapping[str, Any],
         spec: Mapping[str, Any]) -> dict[str, Any]:
    """Hold the run with a card. The step that tripped it is put back as ready (a lapsed lease
    from before the upgrade is released, never run), the run is paused, and the card says what
    changed and what a person can do."""
    started = _json(run.get("code_version"), {}) or {}
    changes = _incompatible(connection, run, spec) or [{
        "handler": handler_of({"kind": row.get("step_kind")})["name"], "steps": [row["step_id"]]}]
    first = changes[0]
    sentence = (
        f"Held: BOSS was upgraded while this run was in flight, and {first['handler']} changed "
        f"from v{first.get('from_version')} to v{first.get('to_version')} in a way it does not "
        f"declare compatible. Nothing has run on the new code. Review the change, then resume "
        f"on the new behaviour, migrate the run to {release_label(running_code())}, or cancel it.")
    card = {
        "kind": HOLD_KIND,
        "held_at": now_utc().isoformat(),
        "step_id": str(row["step_id"]),
        "workflow_step_run_id": str(row["id"]),
        "started_on": release_label(started),
        "running": release_label(running_code()),
        "changes": changes,
        "sentence": sentence,
        "options": [
            {"key": "resume_on_old", "label": "Resume on the old behaviour", "enabled": False,
             "reason": _OLD_BEHAVIOUR_UNAVAILABLE},
            {"key": "accept_code_change", "label": "Resume on the new behaviour",
             "enabled": True, "route": "POST /v1/workflow-runs/{run_id}/code-hold/accept"},
            {"key": "migrate_platform", "label": "Migrate to the running code", "enabled": True,
             "route": "POST /v1/workflow-runs/{run_id}/migrate (platform: true)"},
            {"key": "stop", "label": "Cancel this run", "enabled": True,
             "route": "POST /v1/workflow-runs/{run_id}/cancel"},
        ],
    }
    card["decision_id"] = ensure_card(connection, run, card)
    if row.get("status") in ("leased", "running"):
        connection.execute(text(
            "UPDATE workflow_step_runs SET status = 'ready', lease_owner = NULL, "
            "lease_expires_at = NULL, heartbeat_at = NULL, attempt_timeout_at = NULL, "
            "updated_at = now() WHERE id = :id"), {"id": row["id"]})
    connection.execute(text(
        "UPDATE workflow_runs SET status = 'paused', paused_at = now(), "
        "code_hold = CAST(:card AS JSONB), blocked_reason = :sentence, updated_at = now() "
        "WHERE id = :id AND status IN ('running', 'waiting')"),
        {"id": run["id"], "card": json.dumps(card), "sentence": sentence[:1000]})
    _emit(connection, run, "workflow.run_held_for_code", {
        "workflow_step_run_id": str(row["id"]), "step_id": str(row["step_id"]),
        "changes": changes, "started_on": card["started_on"], "running": card["running"],
        "sentence": sentence})
    return card


def _card_question(connection: Connection, run: Mapping[str, Any], card: Mapping[str, Any]) -> str:
    name = connection.execute(text(
        "SELECT d.name FROM workflow_definitions d JOIN workflow_runs r "
        "ON r.workflow_definition_id = d.id WHERE r.id = :r"), {"r": run["id"]}).scalar()
    first = (card.get("changes") or [{}])[0]
    # The run's id ends the question: two runs held for the same change are two cards, never one
    # (create_blocking_decision folds an open card with the same words into it).
    return (f"{name or 'A workflow'}: BOSS changed {first.get('handler')} "
            f"(v{first.get('from_version')} → v{first.get('to_version')}) under this run. "
            f"How should it go on? · {str(run['id'])[-8:]}")[:500]


def ensure_card(connection: Connection, run: Mapping[str, Any], card: Mapping[str, Any]) -> str:
    """THE PERSON'S CARD for a held run: one open decision per run (deduped), in Needs you, whose
    options are exactly the answers — resume on the new behaviour, migrate to the running code,
    cancel — each carried out by BOSS when chosen (decision_options, SYSTEM_EFFECT_TYPES).
    Returns its id."""
    from . import decision_options

    from sqlalchemy import bindparam

    from .decision_actions import OPEN_STATUSES

    open_card = connection.execute(text(
        "SELECT id FROM decisions WHERE project_id = :p AND status IN :open "
        "AND recommendation->>'held_run_id' = :r ORDER BY created_at DESC LIMIT 1"
    ).bindparams(bindparam("open", expanding=True)),
        {"p": run["project_id"], "r": run["id"], "open": sorted(OPEN_STATUSES)}).scalar()
    if open_card:
        return str(open_card)
    changes = card.get("changes") or []
    words = "; ".join(f"{c.get('handler')} v{c.get('from_version')} → v{c.get('to_version')} "
                      f"(steps {', '.join(c.get('steps') or [])})" for c in changes)
    running = card.get("running")

    def option(oid: str, label: str, detail: str) -> dict[str, Any]:
        return {"id": oid, "label": label, "detail": detail,
                "effects": [{"type": "workflow_code_hold", "run_id": run["id"], "choice": oid}]}

    offered = decision_options.offer(
        connection, project_id=str(run["project_id"]), question=_card_question(connection, run, card),
        asker="boss", work_item_id=run.get("work_item_id"), risk_tier=2, system=True,
        context=(f"BOSS was upgraded to {running} while this run was in flight. What changed: "
                 f"{words}. Nothing has run on the new code. "
                 f"Resuming on the old behaviour is not possible: {_OLD_BEHAVIOUR_UNAVAILABLE}."),
        options=[
            option("accept", "Resume on the new behaviour",
                   f"You reviewed the change ({words}); the rest of the run uses it."),
            option("migrate", "Migrate to the running code",
                   f"Moves the whole run to {running}: every handler it names. Recorded as a "
                   "migration, and it can be rolled back."),
            option("cancel", "Cancel this run",
                   "Stops the run and the work it started. Start the workflow again on the new "
                   "code if it is still wanted."),
        ],
        extra={"held_run_id": run["id"], "step_id": card.get("step_id"),
               "code_hold": {"changes": changes, "started_on": card.get("started_on"),
                             "running": running}})
    return str(offered["decision_id"])


def close_card(connection: Connection, run: Mapping[str, Any], *, why: str, actor: str) -> None:
    """The run's hold was answered some other way (the run page, the API): its open card goes."""
    from . import run_decisions

    for decision in run_decisions._decisions_of(connection, str(run["project_id"]),
                                                str(run["id"])):
        rec = run_decisions._recommendation(decision)
        if rec.get("held_run_id") == run["id"]:
            run_decisions._withdraw(connection, decision, str(run["id"]), why=why, actor=actor)


def rehold(connection: Connection, run: Mapping[str, Any], card: Mapping[str, Any]) -> None:
    """Put a hold back as it was (a platform migration rolled back), with an open card."""
    card = {**dict(card)}
    card["decision_id"] = ensure_card(connection, run, card)
    connection.execute(text(
        "UPDATE workflow_runs SET code_hold = CAST(:c AS JSONB), blocked_reason = :s, "
        "updated_at = now() WHERE id = :id"),
        {"id": run["id"], "c": json.dumps(card), "s": str(card.get("sentence") or "")[:1000]})


def _emit(connection: Connection, run: Mapping[str, Any], kind: str, data: dict) -> None:
    emit_event(connection, run["project_id"], kind, run.get("actor") or "workflow",
               "workflow_run", run["id"], data)


# ── a person's answer ───────────────────────────────────────────────────────────────────────────

def repin(connection: Connection, run: Mapping[str, Any], handlers: Mapping[str, int]) -> dict:
    """Move the run's pins for `handlers` to the given versions, on the run and on every step row
    that has not finished. Returns the run's new code_version."""
    recorded = dict(_json(run.get("code_version"), {}) or {})
    pins = dict(recorded.get("handlers") or {})
    pins.update({str(k): int(v) for k, v in handlers.items()})
    recorded["handlers"] = dict(sorted(pins.items()))
    connection.execute(text(
        "UPDATE workflow_runs SET code_version = CAST(:c AS JSONB), updated_at = now() "
        "WHERE id = :id"), {"id": run["id"], "c": json.dumps(recorded)})
    for name, version in handlers.items():
        connection.execute(text(
            "UPDATE workflow_step_runs SET handler_version = :v, updated_at = now() "
            "WHERE workflow_run_id = :r AND handler = :n "
            "AND status NOT IN ('succeeded','skipped','failed','deadlettered','cancelled')"),
            {"r": run["id"], "n": str(name), "v": int(version)})
    return recorded


def accept_code_change(connection: Connection, *, project_id: str, run_id: str, actor: str,
                       reason: str) -> dict[str, Any]:
    """RESUME ON THE NEW BEHAVIOUR, after a person reviewed the change: the held handlers are
    re-pinned to the running versions, the acceptance is recorded on the run and its timeline,
    and the run resumes."""
    from . import workflows

    reason = str(reason or "").strip()
    if not reason:
        raise workflows.WorkflowValidationError(
            "reason is required: say what you reviewed before the run goes on on new code.")
    run = workflows._run_row(connection, run_id, lock=True)
    if run["project_id"] != project_id:
        raise workflows.WorkflowNotFoundError("Workflow run not found.")
    from . import workflow_run_actions

    workflow_run_actions.require(connection, project_id, run_id, "accept_code_change")
    card = _json(run.get("code_hold"), None)
    spec = workflows._run_spec(connection, run_id)
    changes = _incompatible(connection, run, spec)
    moved = {c["handler"]: int(c["to_version"]) for c in changes}
    recorded = repin(connection, run, moved)
    accepted = list(recorded.get("accepted") or [])[-19:]
    accepted.append({"by": actor, "at": now_utc().isoformat(), "reason": reason[:500],
                     "running": release_label(running_code()),
                     "handlers": [{"handler": c["handler"], "from_version": c["from_version"],
                                   "to_version": c["to_version"]} for c in changes]})
    recorded["accepted"] = accepted
    connection.execute(text(
        "UPDATE workflow_runs SET code_version = CAST(:c AS JSONB), code_hold = NULL, "
        "blocked_reason = CASE WHEN blocked_reason = :s THEN NULL ELSE blocked_reason END, "
        "updated_at = now() WHERE id = :id"),
        {"id": run_id, "c": json.dumps(recorded), "s": str(card.get("sentence") or "")[:1000]})
    emit_event(connection, project_id, "workflow.run_code_change_accepted", actor,
               "workflow_run", run_id, {"changes": changes, "reason": reason[:500],
                                        "running": release_label(running_code())})
    close_card(connection, run, why=f"{actor} resumed the run on the new behaviour", actor=actor)
    return workflows.resume_run(connection, project_id, run_id, actor)


# ── the card's answers (decision_options carries them out) ─────────────────────────────────────

#: Who may answer a held run: the same as a platform migration (it re-pins what code runs).
REVIEW_PERMISSION = "workflow_run:compensate"
REVIEW_MEMBER_PERMISSION = "workflow_manage"


def _may_review(connection: Connection, project_id: str, actor: str) -> Optional[str]:
    from ..identity import approvals, claim

    ctx = approvals.deciding_context()
    try:
        enforced = ctx is not None and claim.is_claimed(connection, ctx.principal.org_id)
    except Exception:  # noqa: BLE001 — an install without the identity tables: member rules
        enforced = False
    if enforced:
        from ..identity import authz
        from ..identity.scope import ResolvedScope

        allowed = authz.check(ctx, REVIEW_PERMISSION,
                              ResolvedScope.in_project(ctx.principal.org_id, project_id),
                              db=connection).allowed
        return None if allowed else (
            f"Answering a held run re-pins the code it runs, which needs {REVIEW_PERMISSION} "
            "(Owner or Admin). Hand this card to someone who has it.")
    from ..config import get_settings
    from .members import (MemberDirectoryService, ProjectMemberNotFoundError,
                          ProjectMemberPermissionError)

    try:
        MemberDirectoryService(get_settings()).require_member(
            connection, project_id, actor, permission=REVIEW_MEMBER_PERMISSION)
    except (ProjectMemberNotFoundError, ProjectMemberPermissionError):
        return (f"Answering a held run re-pins the code it runs, which needs the "
                f"{REVIEW_MEMBER_PERMISSION} permission. Hand this card to someone who has it.")
    return None


#: Which run action each of the card's answers is (workflow_run_actions decides each).
CHOICE_ACTIONS = {"accept": "accept_code_change", "migrate": "migrate_to_running_code",
                  "cancel": "stop"}


def refusal_to_choose(connection: Connection, project_id: str, run_id: str, actor: str, *,
                      decision_id: str, choice: str = "") -> Optional[str]:
    """Why this card's answer must not be carried out — or None. Checked BEFORE the approval is
    recorded, with the answer's own preconditions: what the run page would refuse (the run's
    actions), and a migration while a step of the run is still executing (a parallel sibling
    holds a live lease), which migrate_run refuses."""
    row = connection.execute(text(
        "SELECT status, code_hold FROM workflow_runs WHERE id = :r AND project_id = :p"),
        {"r": run_id, "p": project_id}).mappings().first()
    card = _json(row["code_hold"], None) if row else None
    if not row or not card or row["status"] != "paused":
        return "This run is no longer held for a BOSS code change, so there is nothing to answer."
    if card.get("decision_id") and card["decision_id"] != decision_id:
        return "This run's hold has a newer card; answer that one."
    key = CHOICE_ACTIONS.get(choice)
    if key:
        from . import workflow_run_actions

        loaded = workflow_run_actions.load_runs(connection, project_id, [run_id]).get(run_id)
        if loaded is not None:
            said = workflow_run_actions.decide(loaded[0], loaded[1], {}, key, None)
            if said["state"] != workflow_run_actions.ENABLED:
                return str(said.get("reason") or "This answer is not available on this run now.")
    if choice == "migrate":
        live = connection.execute(text(
            "SELECT step_id FROM workflow_step_runs WHERE workflow_run_id = :r "
            "AND status IN ('leased', 'running') ORDER BY step_id"), {"r": run_id}).scalars().all()
        if live:
            return (f"{', '.join(live)} of this run {'is' if len(live) == 1 else 'are'} still "
                    "executing, and a run cannot be migrated while a step runs. Answer again "
                    "once it has finished; the card stays open.")
    return _may_review(connection, project_id, actor)


def carry_out_choice(connection: Connection, *, project_id: str, run_id: str, choice: str,
                     actor: str, decision_id: str) -> dict[str, Any]:
    from . import workflows

    why = f"chosen on decision {decision_id}"
    if choice == "accept":
        accept_code_change(connection, project_id=project_id, run_id=run_id, actor=actor,
                           reason=f"Resumed on the new behaviour ({why}).")
        return {"run_id": run_id, "resumed": "new behaviour"}
    if choice == "migrate":
        workflows.migrate_run(connection, project_id=project_id, run_id=run_id,
                              target_version_id=None, actor=actor, platform=True,
                              reason=f"Migrated to the running code ({why}).")
        workflows.resume_run(connection, project_id, run_id, actor)
        return {"run_id": run_id, "migrated_to": release_label(running_code())}
    if choice == "cancel":
        workflows.cancel_run(connection, project_id, run_id, actor,
                             reason=f"Cancelled instead of running on changed code ({why}).")
        return {"run_id": run_id, "cancelled": True}
    raise ValueError(f"unknown choice {choice}")


def migrate_to_running_code(connection: Connection, run: Mapping[str, Any],
                            spec: Mapping[str, Any]) -> tuple[dict, dict]:
    """The platform half of `workflows.migrate_run(platform=True)`: the run's whole record moves
    to the running release and handlers. Returns (old code_version, new code_version)."""
    old = dict(_json(run.get("code_version"), {}) or {})
    fresh = code_version_for(spec)
    close_card(connection, run, why="the run was migrated to the running code",
               actor="workflow")
    new = {**fresh, "migrated_from": release_label(old) if old else None}
    connection.execute(text(
        "UPDATE workflow_runs SET code_version = CAST(:c AS JSONB), code_hold = NULL, "
        "updated_at = now() WHERE id = :id"), {"id": run["id"], "c": json.dumps(new)})
    for name, version in fresh["handlers"].items():
        connection.execute(text(
            "UPDATE workflow_step_runs SET handler_version = :v, updated_at = now() "
            "WHERE workflow_run_id = :r AND handler = :n "
            "AND status NOT IN ('succeeded','skipped','failed','deadlettered','cancelled')"),
            {"r": run["id"], "n": name, "v": int(version)})
    return old, new


# ── the receipt ─────────────────────────────────────────────────────────────────────────────────

def upgrade_receipt(connection: Connection, project_id: str) -> dict[str, Any]:
    """What an upgrade left in flight, for one project: the runs held for a code change (with
    their cards), and the live runs that started on another release (pinned to it)."""
    running = running_code()
    rows = connection.execute(text(
        "SELECT r.id, r.status, r.code_version, r.code_hold, r.created_at, r.work_item_id, "
        "d.workflow_key, d.name AS workflow_name FROM workflow_runs r "
        "JOIN workflow_definitions d ON d.id = r.workflow_definition_id "
        "WHERE r.project_id = :p AND r.status NOT IN "
        "('completed','failed','deadlettered','cancelled','compensated') "
        "AND (r.code_hold IS NOT NULL OR r.code_version <> '{}'::jsonb) "
        "ORDER BY r.created_at DESC LIMIT :n"), {"p": project_id, "n": RECEIPT_LIMIT * 2}
    ).mappings().all()
    held, older = [], []
    for row in rows:
        code = _json(row["code_version"], {}) or {}
        item = {"run_id": row["id"], "workflow_key": row["workflow_key"],
                "workflow_name": row["workflow_name"], "status": row["status"],
                "work_item_id": row["work_item_id"],
                "started_on": release_label(code) if code else None,
                "created_at": row["created_at"].isoformat() if row["created_at"] else None}
        card = _json(row["code_hold"], None)
        if card:
            held.append({**item, "hold": card})
        elif code and (code.get("boss") != running["boss"]
                       or (code.get("commit") or None) != (running["commit"] or None)):
            older.append(item)
    unpinned = connection.execute(text(
        "SELECT count(*) FROM workflow_runs WHERE project_id = :p AND code_version = '{}'::jsonb "
        "AND status NOT IN ('completed','failed','deadlettered','cancelled','compensated')"),
        {"p": project_id}).scalar_one()
    return {"project_id": project_id, "running": release_label(running), "running_code": running,
            "held": held[:RECEIPT_LIMIT], "pinned_to_older": older[:RECEIPT_LIMIT],
            "unpinned_in_flight": int(unpinned),
            "not_covered": sorted(k for k in uncovered() if k != "release")}


__all__ = ["CONTROL_KINDS", "HOLD_KIND", "LEGACY_HANDLER_VERSION", "accept_code_change",
           "carry_out_choice", "close_card", "ensure_card", "legacy_record", "refusal_to_choose",
           "rehold", "check_claim", "code_version_for",
           "handler_of", "hold", "migrate_to_running_code", "pinned_version", "release_label",
           "repin", "running_code", "uncovered", "upgrade_receipt", "verdict"]
