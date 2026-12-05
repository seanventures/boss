"""NOBODY APPROVES A DEPLOY THAT CANNOT RUN: a deploy step's target is checked BEFORE its card.

WHY. AMEX video 2 practice run (wfr_1e86613cedad4cdcaa6d, laptop, 2026-12-03): "Onboard a config
file" reached Production, waited about ten hours for its tier-3 card, and two different people
approved it. Only then did the promotion look for the production config target, fail three times
and deadletter: "Northgate gateway config has no production config target. Config targets here:
Northgate gateway config (staging). create_config_target makes one." The project only ever had a
staging target. Nothing had checked, and the panel said it in a tool's name.

THE RULE, ONE CHECK FOR EVERY DOOR:

  * `missing_for_step(...)`: does a usable target exist for the environment AND the kind of
    thing this deploy step ships? A config step (config_deploy, promote_config) needs a config
    folder target for its app in that environment, found exactly as the deploy will find it
    (config_deploy.find_target: the app, else the project's one config target there). An app
    deploy that NAMES its target (`target_id`) needs that target. An app deploy that names none
    is not held: it places the app where it can (a verified host, or "this machine", which a
    local install makes on the spot: deployment_fleet.ensure_local_host), so "no target yet" is
    not "cannot deploy" there.
  * BEFORE THE CARD (`hold_step`, called by the runner's gate loop for every ready deploy step,
    gated or not): a missing target raises ONE environment blocker (environment_blockers,
    cause `no_deploy_target`, the #440 path) and holds the step `ready` with its wake in the
    future: no approval card, no attempt spent. The run says "Waiting on a production target for
    <app> · since … · No production target for <app>. Fix: Infra › Fleet › + Add › App target ›
    Config folder, or `boss targets add config …`." The Command Center shows the one banner.
  * WHEN THE RUN STARTS (`announce_for_run`): the same check over every deploy step of the spec,
    so the blocker is raised while the build is still running, not ten hours later. Nothing is
    held then; the step is held when it reaches its card.
  * IT CLEARS ITSELF: a target added (`target_added`, called where targets are made), the
    watcher's probe (environment_blockers._probe_target), or the gate loop finding it there,
    resolves the blocker; `resolve` wakes the held step and the card opens on the next pass.

A missing target is a person's configuration, not a flaky environment: the hold is not counted
against the blockers' park cap (environment_blockers.park_refusal) — it waits, like a pending
approval, until someone adds the target or cancels the run.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from . import environment_blockers as eb

#: The deploy steps whose target is checked before their card.
CONFIG_STEPS = frozenset({"config_deploy", "promote_config"})
APP_STEPS = frozenset({"deploy"})
CHECKED = CONFIG_STEPS | APP_STEPS

#: What the blocker calls the two kinds of target.
CONFIG = "config"
APP = "app"

#: Where a person adds a target, in the console and on the command line (plain words: never a
#: tool's name on a panel or a card).
CONSOLE_PATH = "Infra › Fleet › + Add › App target"
CONFIG_CONSOLE_PATH = f"{CONSOLE_PATH} › Config folder"


def config_fix(app: Optional[str], environment: str) -> str:
    """The fix for a missing config target, as a person does it."""
    name = f'"{app}"' if app else '"<app>"'
    return (f"Fix: {CONFIG_CONSOLE_PATH}, or run `boss targets add config --app {name} "
            f"--env {environment} --dir <path> --health-url <url>`. "
            "The run goes on by itself once it exists.")


def app_fix(environment: str) -> str:
    return (f"Fix: {CONSOLE_PATH} (environment {environment}), or point the step at a target "
            "listed in Infra › Fleet (`boss targets list`). The run goes on by itself once it "
            "exists.")


def _env(value: Any) -> str:
    return str(value or "").strip().lower()


def _literal(value: Any, run_input: Mapping[str, Any]) -> str:
    """A step input's value when it is known before the step runs: a literal, or the run's own
    input it is wired from. Anything wired from another step is not known yet: ''."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict) and value.get("from_input"):
        return str(run_input.get(str(value["from_input"])) or "").strip()
    return ""


def _config_targets(connection: Connection, project_id: str, environment: Optional[str] = None
                    ) -> list[dict[str, Any]]:
    from .config_deploy import TARGET_KIND

    rows = connection.execute(text(
        "SELECT id, app_name, environment FROM deployment_targets WHERE project_id = :p "
        "AND target_kind = :k AND status <> 'retired' "
        "AND (CAST(:e AS TEXT) IS NULL OR lower(environment) = :e) ORDER BY created_at"),
        {"p": project_id, "k": TARGET_KIND, "e": _env(environment) or None}).mappings().all()
    return [dict(r) for r in rows]


def _staged_app(connection: Connection, project_id: str, spec_step: Mapping[str, Any],
                context: Mapping[str, Any]) -> str:
    """The app a promotion ships: the app of the deployment its staging step made (what
    config_deploy.promote reads), else, before staging ran, the app of the project's one staging
    config target (the target the staging step will use)."""
    inputs = ((spec_step.get("binding") or {}).get("inputs") or {})
    wired = inputs.get("deployment_id")
    steps = context.get("steps") or {}
    if isinstance(wired, dict) and wired.get("from_step"):
        produced = steps.get(str(wired["from_step"]))
        dep = str((produced or {}).get(str(wired.get("field") or "deployment_id")) or "").strip() \
            if isinstance(produced, dict) else ""
        if dep:
            app = connection.execute(text(
                "SELECT app_name FROM deployment_runs WHERE id = :i AND project_id = :p"),
                {"i": dep, "p": project_id}).scalar()
            if app:
                return str(app)
    source = _env(_literal(inputs.get("from_environment"), context.get("input") or {})) or "staging"
    lower = _config_targets(connection, project_id, source)
    return str(lower[0]["app_name"]) if len(lower) == 1 else ""


def _config_missing(connection: Connection, project_id: str, environment: str,
                    app: str) -> bool:
    rows = _config_targets(connection, project_id, environment)
    if app:
        return not any(str(r["app_name"]).strip().lower() == app.lower() for r in rows)
    # No app named: the deploy takes the project's ONE config target there. None is missing;
    # several is a different question (which one), which the deploy itself asks.
    return not rows


def _named_missing(connection: Connection, project_id: str, target_id: str) -> bool:
    """The target a step names by id is not there (or was retired)."""
    return not connection.execute(text(
        "SELECT 1 FROM deployment_targets WHERE id = :i AND project_id = :p "
        "AND status <> 'retired'"), {"i": target_id, "p": project_id}).first()


def blocker_for(project_id: str, kind: str, environment: str, app: str = "",
                target_id: str = "") -> eb.Blocker:
    """The one blocker for "no <environment> target for <app>"."""
    who = app or ("this project's config" if kind == CONFIG else "this app")
    scope = f"target:{project_id}:{kind}:{environment}:{(target_id or app or '*').lower()}"
    if kind == CONFIG:
        fix = config_fix(app or None, environment)
    else:
        fix = app_fix(environment)
    return eb.Blocker(eb.NO_DEPLOY_TARGET, scope, f"No {environment} target for {who}.", fix,
                      f"a {environment} target for {who}",
                      extra={"project_id": project_id, "kind": kind, "environment": environment,
                             "app_name": app, "target_id": target_id})


def missing_for_step(connection: Connection, project_id: str, spec_step: Mapping[str, Any],
                     context: Mapping[str, Any]) -> Optional[eb.Blocker]:
    """The blocker this deploy step would meet for want of a target, or None (there is one, or
    this is not a deploy step the check knows)."""
    binding = spec_step.get("binding") or {}
    capability = str(binding.get("capability") or "")
    if spec_step.get("kind", "capability") != "capability" or binding.get("custom_step") \
            or capability not in CHECKED:
        return None
    from .deploy_policy import step_environment

    run_input = context.get("input") or {}
    run_input = run_input if isinstance(run_input, dict) else {}
    inputs = binding.get("inputs") or {}
    default = "production" if capability == "promote_config" else None
    environment = _env(_literal(inputs.get("environment"), run_input)) or _env(default) \
        or _env(step_environment(dict(spec_step), run_input))
    target_id = _literal(inputs.get("target_id"), run_input)
    if capability in CONFIG_STEPS:
        if target_id:
            return blocker_for(project_id, CONFIG, environment, target_id=target_id) \
                if _named_missing(connection, project_id, target_id) else None
        app = _literal(inputs.get("app_name"), run_input)
        if not app and capability == "promote_config":
            app = _staged_app(connection, project_id, spec_step, context)
        return blocker_for(project_id, CONFIG, environment, app) \
            if _config_missing(connection, project_id, environment, app) else None
    target_id = target_id or str(run_input.get("target_id") or "").strip()
    if not target_id:
        return None
    return blocker_for(project_id, APP, environment, target_id=target_id) \
        if _named_missing(connection, project_id, target_id) else None


def _anyone_waits(connection: Connection, entry: Mapping[str, Any]) -> bool:
    """A live run still waits on this blocker: a held step, or a run it was raised for at its
    start. A blocker whose runs all ended (cancelled, say) is not anybody's any more."""
    steps, runs = [], []
    for what in entry.get("waiting") or []:
        kind, _, ident = str(what).partition(":")
        (steps if kind == "step" else runs if kind == "run" else []).append(ident)
    if not steps and not runs:
        return True
    return bool(connection.execute(text(
        "SELECT 1 FROM workflow_runs r WHERE r.status NOT IN ('completed', 'failed', 'deadlettered', "
        "'cancelled', 'compensated') "
        "AND (r.id = ANY(:runs) OR r.id IN (SELECT workflow_run_id FROM workflow_step_runs "
        "WHERE id = ANY(:steps))) LIMIT 1"), {"runs": runs or [""], "steps": steps or [""]}).first())


def still_missing(connection: Connection, entry: Mapping[str, Any]) -> bool:
    """The blocker's target is still not there and a live run still needs it (the probe)."""
    extra = entry.get("extra") or {}
    project_id = str(extra.get("project_id") or entry.get("project_id") or "")
    environment = _env(extra.get("environment"))
    if not project_id or not environment or not _anyone_waits(connection, entry):
        return False
    target_id = str(extra.get("target_id") or "")
    if target_id:
        return _named_missing(connection, project_id, target_id)
    return _config_missing(connection, project_id, environment, str(extra.get("app_name") or ""))


def _held_key(row: Mapping[str, Any]) -> str:
    output = row.get("output")
    if isinstance(output, str):
        try:
            output = json.loads(output)
        except ValueError:
            output = {}
    held = (output or {}).get("env_blocker") if isinstance(output, dict) else None
    if isinstance(held, dict) and held.get("cause") == eb.NO_DEPLOY_TARGET:
        return str(held.get("key") or "")
    return ""


def hold_step(connection: Connection, *, project_id: str, run_id: str, row: Mapping[str, Any],
              spec_step: Mapping[str, Any], context: Mapping[str, Any]
              ) -> Optional[dict[str, Any]]:
    """BEFORE THE CARD: hold a ready deploy step whose target is missing, or None to go on (and
    clear the hold this step had, which wakes it). The step stays `ready`, its attempt untouched,
    its wake SAFETY_NET_SECONDS away (renewed each pass while the target is missing)."""
    blocker = missing_for_step(connection, project_id, spec_step, context)
    held = _held_key(row)
    if blocker is None:
        if held:
            eb.resolve(connection, held, by="target found before the card", project_id=project_id)
        return None
    if held and held != blocker.key:
        # The step now waits on another target (its app became known): the old one is not it.
        eb.resolve(connection, held, by="superseded", project_id=project_id)
    entry = eb.raise_blocker(connection, blocker, project_id=project_id, what=f"step:{row['id']}")
    sentence = eb.banner(entry)
    wake = eb._now() + timedelta(seconds=eb.SAFETY_NET_SECONDS)
    record = {"key": blocker.key, "cause": blocker.cause, "label": blocker.label,
              "headline": blocker.headline, "fix": blocker.fix, "since": entry["since"],
              "sentence": sentence, "before_card": True}
    waiting = {"kind": f"{eb.WAIT_CODE_PREFIX}:{blocker.cause}", "reason": blocker.headline,
               "until": wake.isoformat(), "sentence": sentence, "blocker": blocker.key}
    connection.execute(text(
        "UPDATE workflow_step_runs SET run_after = :wake, "
        "output = COALESCE(output, '{}'::jsonb) || CAST(:o AS JSONB), updated_at = now() "
        "WHERE id = :id AND status = 'ready'"),
        {"id": row["id"], "wake": wake,
         "o": json.dumps({"env_blocker": record, "waiting": waiting})})
    connection.execute(text(
        "UPDATE workflow_runs SET status = 'waiting', blocked_reason = :s, updated_at = now() "
        "WHERE id = :id AND status IN ('running', 'waiting')"), {"id": run_id, "s": sentence[:1000]})
    if held != blocker.key:
        eb._emit(connection, project_id, "workflow.step_waiting_on_environment", run_id,
                 {"step_id": row["step_id"], "cause": blocker.cause, "key": blocker.key,
                  "sentence": sentence, "until": wake.isoformat(), "before_card": True},
                 entity_type="workflow_run")
    return {"run_id": run_id, "step_id": row["step_id"], "outcome": "waiting_on_environment",
            "cause": blocker.cause, "key": blocker.key, "sentence": sentence}


def announce_for_run(connection: Connection, *, project_id: str, run_id: str,
                     spec: Mapping[str, Any], input_data: Mapping[str, Any]) -> list[str]:
    """WHEN THE RUN STARTS: raise the blocker for every deploy step of `spec` whose target is
    missing, so it is fixed while the run works rather than found at its card. Holds nothing.
    Returns the blocker keys. Never raises."""
    keys: list[str] = []
    context = {"input": dict(input_data or {}), "steps": {}}
    for step in spec.get("steps") or []:
        if not isinstance(step, dict):
            continue
        point = connection.begin_nested()
        try:
            blocker = missing_for_step(connection, project_id, step, context)
            if blocker is not None and blocker.key not in keys:
                eb.raise_blocker(connection, blocker, project_id=project_id, what=f"run:{run_id}")
                keys.append(blocker.key)
            point.commit()
        except Exception:  # noqa: BLE001 — a start never fails for a pre-check
            point.rollback()
    return keys


#: A card raised for a deploy that failed for want of a target, in the words the deploy said it
#: in (config_deploy.find_target, before and after this module): "<app> has no production config
#: target." / "No production target for <app>." Laptop, 2026-12-04: dec_8db8c3ca's "Done — retry"
#: card advising `boss doctor` stayed pending after the production target was added.
_MISSING_TARGET = re.compile(
    r"has no (?P<env1>[\w-]+) config target|No (?P<env2>[\w-]+) target for ", re.I)


def withdraw_stale_cards(connection: Connection, project_id: str) -> list[str]:
    """Withdraw every pending card of `project_id` that asked about a deploy failing for want of
    a target, once that environment has a target (any config target there counts: the card's
    run is retried on its own Retry, and finds it). Never raises."""
    withdrawn: list[str] = []
    point = connection.begin_nested()
    try:
        from .run_decisions import _withdraw_with_note

        rows = connection.execute(text(
            "SELECT id, question, recommendation FROM decisions WHERE project_id = :p "
            "AND status IN ('pending', 'delegated') AND (question ~* :rx "
            "OR recommendation->>'cause' ~* :rx)"),
            {"p": project_id, "rx": r"(has no [a-z_-]+ config target|no [a-z_-]+ target for )"}
        ).mappings().all()
        for row in rows:
            rec = row["recommendation"] if isinstance(row["recommendation"], dict) else {}
            said = str(rec.get("cause") or row["question"] or "")
            found = _MISSING_TARGET.search(said) or _MISSING_TARGET.search(str(row["question"] or ""))
            if not found:
                continue
            env = _env(found.group("env1") or found.group("env2"))
            if not _config_targets(connection, project_id, env):
                continue
            if _withdraw_with_note(
                    connection, str(row["id"]), project_id,
                    f"A {env} target was added, so this no longer needs you. Retry the run "
                    "from its page to deploy.", actor="boss",
                    why={"cause": "deploy_target_added", "environment": env}):
                withdrawn.append(str(row["id"]))
        point.commit()
    except Exception:  # noqa: BLE001 — a card left open is a small problem
        point.rollback()
        eb._log.debug("stale target cards of %s not withdrawn", project_id, exc_info=True)
        return []
    return withdrawn


def target_added(connection: Connection, project_id: str) -> list[str]:
    """A target was made in `project_id`: resolve every `no_deploy_target` blocker of the project
    whose target is there now (which wakes the steps held on it), and withdraw the cards a
    deploy that failed for want of it raised. Never raises."""
    withdraw_stale_cards(connection, project_id)
    resolved: list[str] = []
    try:
        for entry in eb.active(connection):
            extra = entry.get("extra") or {}
            if entry.get("cause") != eb.NO_DEPLOY_TARGET or str(extra.get("project_id")) != project_id:
                continue
            if not still_missing(connection, entry):
                eb.resolve(connection, str(entry["key"]), by="target added", project_id=project_id)
                resolved.append(str(entry["key"]))
    except Exception:  # noqa: BLE001 — the watcher's probe clears it either way
        eb._log.debug("target_added(%s) did not resolve", project_id, exc_info=True)
    return resolved


__all__ = ["CHECKED", "CONFIG_CONSOLE_PATH", "CONSOLE_PATH", "announce_for_run", "app_fix",
           "blocker_for", "config_fix", "hold_step", "missing_for_step", "still_missing",
           "target_added"]
