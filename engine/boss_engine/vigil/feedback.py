"""Feedback and learning (DESIGN §7 step 12, BUILD S5).

A person answers a finding or a problem of a report:

- ``confirm``       the finding is real / the problem's root cause is right;
- ``not_anomaly``   it is not an anomaly, optionally with a reason: ``expected``, ``maintenance``
                    or ``data_issue`` (and ``every: day|week`` for a recurring slot);
- ``wrong_cause``   the root cause is wrong, optionally with the correct cause.

WHAT IT CHANGES (configuration, never metric data):

- ``not_anomaly`` tunes THAT series through Vigil settings' per-series overrides (S2's
  ``series_overrides``), as a new settings version: with a reason, an EXCLUSION window over the
  finding's time (repeating daily/weekly when asked), which the validator's ``exclusions`` check
  rejects from then on; without one, a lower SENSITIVITY for the series (x``SENSITIVITY_STEP``).
- ``confirm`` on a problem with a root-cause card marks the card confirmed and writes the cause
  to the knowledge graph as a learning: a ``caused_by`` edge from each of the problem's services
  to a ``root_cause`` node whose text has no metric values and no customer names
  (``learning_text``). ``wrong_cause`` marks the card rejected; a correction a person gives is
  written as the learning instead.

EVERYTHING IS AUDITED: one ``vigil.feedback`` event per answer in the Operations project (who,
what, which run/finding/problem, what changed), and the answer is kept in the run folder
(``feedback.jsonl``) with the report it is about.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Mapping, Optional

VERDICTS = ("confirm", "not_anomaly", "wrong_cause")
REASONS = ("expected", "maintenance", "data_issue")
SENSITIVITY_STEP = 0.7
#: An exclusion window is widened this much either side of the finding.
EXCLUDE_PAD_S = 600


class FeedbackError(ValueError):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


_NUM = re.compile(r"(?<![A-Za-z_])[-+]?\d[\d,]*(?:\.\d+)?\s*(?:%|ms|s|sec|seconds|min|minutes|h|"
                  r"hours|rps|qps|req/s|kb|mb|gb|tb|x)?(?![A-Za-z_])", re.I)


def learning_text(text: str, *, names: tuple[str, ...] = (), name_hashes: tuple = (),
                  metric_names: tuple[str, ...] = ()) -> str:
    """A cause as a learning: personal data and credentials masked (``services.redaction``),
    names removed (``names`` given in clear, and the words whose salted hash the run saw on its
    tickets' requesters/customers and the skill's owners, ``name_hashes``), metric names
    (the run's signals and their metrics, and anything shaped like a metric) replaced, and
    numbers replaced by ``<n>``."""
    from ..services.redaction import redact
    from .redact import drop_names, metric_free

    # VERSIONS AND RELEASE NAMES STAY WHOLE (#549 re-test: "r2026.12" became "r2<n>"): a
    # release or version (r2026.12, v1.2.3, 1.2.3) is shielded from the masks; plain numbers
    # (5%, 420 ms) still become <n>, and metric names are still replaced.
    kept: list[str] = []

    def keep(m: "re.Match[str]") -> str:
        kept.append(m.group(0))
        return f"\u2063V{len(kept) - 1}\u2063"

    out = _VERSION.sub(keep, str(text or ""))
    out = redact(out)[0]
    out = drop_names(out, name_hashes, names)
    out = metric_free(out, metric_names)
    out = _NUM.sub("<n>", out)
    out = re.sub("\u2063V(\\d+)\u2063", lambda m: kept[int(m.group(1))], out)
    return re.sub(r"\s+", " ", out).strip()[:400]


_VERSION = re.compile(r"\b(?:[rRvV]|rel|release-?)\d+(?:\.\d+)+(?:-[A-Za-z][\w.]*)?\b"
                      r"|(?<![\d.])\b\d+\.\d+\.\d+\b(?!\.\d)")


def run_vocabulary(connection: Any, app_settings: Any, folder: Any) -> dict[str, tuple]:
    """What ``learning_text`` strips for one run: the name hashes of its ticket requesters,
    customers and skill owners (recomputed in memory, ``vigil.redact.run_name_hashes``) and
    its metric names (signal ids and the metrics their queries read)."""
    from . import pipeline as pl
    from .redact import run_name_hashes

    scope = pl.read_json(folder, "scope.json") or {}
    metrics: set[str] = set()
    for sig in scope.get("signals") or []:
        metrics.add(str(sig.get("id") or ""))
        metrics |= set(re.findall(r"\b([a-zA-Z_:][a-zA-Z0-9_:]*)\s*(?:\{|\[)",
                                  str(sig.get("query") or "")))
    return {"name_hashes": tuple(run_name_hashes(connection, app_settings, scope)),
            "metric_names": tuple(sorted(m for m in metrics if m))}


def _finding_dicts(folder: Any) -> dict[str, dict]:
    from . import pipeline as pl

    return {f["id"]: f for f in pl.read_jsonl(folder, "findings.jsonl")}


def _override_for(settings: Any, f: Mapping[str, Any], verdict_reason: Optional[str],
                  every: Optional[str], note: str) -> dict[str, Any]:
    """The per-series override a "not an anomaly" adds for one finding."""
    from .series import SeriesKey

    key = f.get("key") or {}
    match: dict[str, Any] = {"signal": key.get("signal")}
    if key.get("region"):
        match["region"] = key["region"]
    if key.get("service"):
        match["service"] = key["service"]
    labels = {str(k): str(v) for k, v in (key.get("labels") or [])} \
        if isinstance(key.get("labels"), list) else dict(key.get("labels") or {})
    if labels:
        match["labels"] = labels
    if verdict_reason:
        w = {"start": int(f["start"]) - EXCLUDE_PAD_S, "end": int(f["end"]) + EXCLUDE_PAD_S,
             "reason": verdict_reason}
        if every in ("day", "week"):
            w["every"] = every
        return {"match": match, "exclude": [w], "note": note[:200]}
    sk = SeriesKey(str(key.get("signal")), key.get("region"), key.get("service"),
                   tuple(sorted(labels.items())))
    current = settings.resolve(sk, "other").sensitivity
    return {"match": match, "sensitivity": round(max(0.1, current * SENSITIVITY_STEP), 3),
            "note": note[:200]}


def _merge_override(overrides: list[dict], new: dict) -> list[dict]:
    """Add ``new`` to the series overrides, merging into an override with the same match."""
    out = [dict(o) for o in overrides]
    for o in out:
        if o.get("match") == new["match"]:
            if "exclude" in new:
                o["exclude"] = list(o.get("exclude") or []) + new["exclude"]
            if "sensitivity" in new:
                o["sensitivity"] = new["sensitivity"]
            o["note"] = new.get("note", o.get("note", ""))
            return out
    return out + [new]


def _tune(connection: Any, org_id: str, findings: list[dict], reason: Optional[str],
          every: Optional[str], actor: str, note: str) -> dict[str, Any]:
    from . import settings_store

    org = settings_store.get_org(connection, org_id)
    current = dict(org["settings"])
    resolved = settings_store.to_settings(current)
    overrides = list(current.get("series_overrides") or [])
    added = []
    for f in findings:
        ov = _override_for(resolved, f, reason, every, note)
        overrides = _merge_override(overrides, ov)
        added.append(ov)
    current["series_overrides"] = overrides
    saved = settings_store.put_org(connection, org_id, current, actor=actor,
                                   expected_version=org["version"], check_engines=False)
    return {"settings_version": saved["version"], "overrides": added}


def _record_learning(connection: Any, project_id: str, services: list[str], cause: str,
                     confidence: float, ref: Mapping[str, Any]) -> list[dict[str, str]]:
    from ..services.knowledge_graph import KnowledgeGraphService

    kg = KnowledgeGraphService()
    key = "vigil:" + hashlib.sha256(cause.lower().encode()).hexdigest()[:16]
    out = []
    for svc in services or []:
        with connection.begin_nested():
            out.append(kg.record_root_cause(connection, project_id, svc, "root_cause", key,
                                            cause, confidence=float(confidence),
                                            evidence={k: str(v) for k, v in ref.items()}))
    return out


def give(connection: Any, app_settings: Any, org_id: str, run_id: str, *, actor: str,
         target: str, target_id: str, verdict: str, reason: Optional[str] = None,
         correction: str = "", note: str = "", every: Optional[str] = None) -> dict[str, Any]:
    """Record one answer and apply what it changes (see module doc)."""
    from ..services.core import emit_event
    from . import pipeline as pl
    from . import runs

    if target not in ("finding", "problem"):
        raise FeedbackError("feedback is on a finding or a problem")
    if verdict not in VERDICTS:
        raise FeedbackError(f"verdict is one of {', '.join(VERDICTS)}")
    if reason is not None and reason not in REASONS:
        raise FeedbackError(f"reason is one of {', '.join(REASONS)}")
    if verdict != "not_anomaly" and (reason or every):
        raise FeedbackError("a reason (and every) goes with not_anomaly only")
    if verdict == "wrong_cause" and target != "problem":
        raise FeedbackError("wrong_cause is feedback on a problem's root cause")
    row = runs.row(connection, run_id, org_id=org_id)
    if row is None:
        raise FeedbackError("no such Vigil run", 404)
    folder = runs.amend_open(connection, app_settings, run_id)
    findings = _finding_dicts(folder)
    problems = {p["id"]: p for p in (pl.read_json(folder, "problems.json") or {}).get(
        "problems") or []}
    if target == "finding" and target_id not in findings:
        raise FeedbackError("no such finding in this run", 404)
    if target == "problem" and target_id not in problems:
        raise FeedbackError("no such problem in this run", 404)
    members = ([findings[target_id]] if target == "finding"
               else [findings[i] for i in problems[target_id].get("finding_ids") or []
                     if i in findings])
    applied: dict[str, Any] = {}
    if verdict == "not_anomaly":
        applied["tuning"] = _tune(connection, org_id, members, reason, every, actor,
                                  note or f"not an anomaly ({reason or 'no reason'}), run "
                                          f"{run_id}")
    rca_path = f"rca/{pl.fs_name(target_id)}.json"
    card = pl.read_json(folder, rca_path) if target == "problem" else None
    vocab = run_vocabulary(connection, app_settings, folder)
    if target == "problem" and verdict in ("confirm", "wrong_cause"):
        if not isinstance(card, dict) or card.get("status") in (None, "failed"):
            if verdict == "wrong_cause" or correction:
                raise FeedbackError("this problem has no root cause to judge yet; investigate "
                                    "it first", 409)
        services = list(problems[target_id].get("services") or [])
        ref = {"vigil_run_id": run_id, "problem_id": target_id,
               "report_version": row.get("version")}
        if isinstance(card, dict) and card.get("status") not in (None, "failed"):
            card = {**card, "status": "confirmed" if verdict == "confirm" else "rejected",
                    "judged_by": actor, "judged_at": int(time.time())}
            text = card.get("cause") if verdict == "confirm" else correction
            if correction:
                card["correction"] = learning_text(correction, **vocab)
            folder.put(rca_path, pl.dumps(card))
            if text:
                learned = learning_text(str(text), **vocab)
                if row.get("restricted"):
                    # A RESTRICTED RUN TEACHES THE GRAPH NOTHING (#571 review): the project's
                    # knowledge graph is read by every run's agent (kg_precedent, kg_blast_radius,
                    # kg_callers), and a cause from a restricted region's run would reach runs and
                    # people without vigil:restricted_read. The card keeps the judgement.
                    applied["learning"] = {"text": learned, "edges": [],
                                           "skipped": "a restricted run's cause is kept out of "
                                                      "the knowledge graph"}
                else:
                    applied["learning"] = {"text": learned, "edges": _record_learning(
                        connection, str(row["project_id"]), services, learned,
                        float(card.get("confidence") or 0.8) if verdict == "confirm" else 0.9,
                        ref)}
    entry = {"at": int(time.time()), "actor": actor, "target": target, "id": target_id,
             "verdict": verdict, "reason": reason, "every": every, "note": note[:500],
             "correction": learning_text(correction, **vocab) if correction else "",
             "applied": {k: (v if k != "learning" else {"text": v["text"]})
                         for k, v in applied.items()}}
    prior = b""
    try:
        prior = folder.store.read(f"{folder.prefix}/feedback.jsonl")
    except Exception:  # noqa: BLE001 — the first answer starts the file
        prior = b""
    folder.put("feedback.jsonl", prior + (json.dumps(entry, sort_keys=True) + "\n").encode())
    runs.amend_close(connection, folder)
    emit_event(connection, str(row["project_id"]), "vigil.feedback", actor, "vigil_run", run_id,
               {"target": target, "id": target_id, "verdict": verdict, "reason": reason,
                "every": every,
                "settings_version": (applied.get("tuning") or {}).get("settings_version"),
                "learned": bool(applied.get("learning")),
                "card_status": (card or {}).get("status") if isinstance(card, dict) else None})
    return {"feedback": entry, **applied}
