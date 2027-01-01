"""Gap analysis: a new or changed obligation set → a deterministic, auditable gap list.

Given two versions of a rulebook's obligation set and the control library mapped to it
(``model.Register``), every obligation that was ADDED or CHANGED is checked against the controls
mapped to it, and every REMOVED one against the controls it alone justified:

    outcome     when                                                      decided by
    missing     no control in the library is mapped to it (or the mapping  the code (rule
                names a control the library does not have) — also for an    ``no_mapped_control``)
                UNCHANGED obligation: a standing hole the review surfaces
    impacted    a mapped control, or the code implementing it, must change  the Control Assessor
                to meet the new wording                                     agent, held to the
    satisfied   a mapped control already meets it                           text (assessor.py)
    retired     a removed obligation was the only reason for a control      the code (rule
                (informational: nothing to build)                           ``only_removed``)

``missing`` and ``impacted`` are GAPS; each is remediated as a governed BOSS build
(remediation.py). Unchanged obligations need nothing and are counted, not listed.

Deterministic and auditable: the analysis stores the register snapshot it read (its
``inputs_digest``) and every result with its evidence, reasoning and judge; the ids are derived
from the inputs, and the list's ``gap_list_digest`` is taken over the results in a fixed order.
The same inputs in the same project return the SAME analysis — the model is never asked twice
for one analysis, so a replay reads what was decided rather than re-deciding it.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Protocol

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .model import (
    Control,
    Obligation,
    Register,
    RegisterRefused,
    SnapshotRegister,
    canonical,
    controls_only_for,
    digest,
)

GAP_OUTCOMES = ("missing", "impacted")
OUTCOMES = ("missing", "impacted", "satisfied", "retired")
CHANGES = ("added", "changed", "removed")
#: An unchanged obligation is listed only when nothing covers it (a standing hole).
RESULT_CHANGES = CHANGES + ("unchanged",)
#: Categories whose changes stay high risk (docs/packs/ROADMAP.md: auth, approvals, payments).
HIGH_RISK_CATEGORIES = frozenset({"authentication", "access_control", "approvals", "payments"})
DEFAULT_BUDGET_USD = 2.00


class AnalysisRefused(ValueError):
    """The analysis cannot run, for a reason the person asking has to change."""

    def __init__(self, reason: str):
        super().__init__(reason)
        #: The user-facing words, written at raise time (what an API answer carries).
        self.reason = str(reason)


class Assessor(Protocol):
    def assess(self, obligation: Obligation, version: str, previous: Optional[Obligation],
               control: Control) -> Any: ...


@dataclass
class Result:
    id: str
    obligation_id: str
    obligation_version: str
    control_id: Optional[str]
    change: str
    outcome: str
    reasoning: str
    evidence: list[dict[str, Any]]
    judged_by: dict[str, Any]
    change_brief: str = ""
    affected: list[str] = field(default_factory=list)
    repo: Optional[str] = None
    risk_tier: Optional[int] = None
    risk_reason: str = ""

    @property
    def is_gap(self) -> bool:
        return self.outcome in GAP_OUTCOMES

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "obligation_id": self.obligation_id,
                "obligation_version": self.obligation_version, "control_id": self.control_id,
                "change": self.change, "outcome": self.outcome, "is_gap": self.is_gap,
                "reasoning": self.reasoning, "evidence": self.evidence,
                "judged_by": self.judged_by, "change_brief": self.change_brief,
                "affected": self.affected, "repo": self.repo, "risk_tier": self.risk_tier,
                "risk_reason": self.risk_reason}


def diff(register: Register, from_version: str, to_version: str) -> dict[str, list[str]]:
    """{added, changed, removed, unchanged}: obligation ids, sorted."""
    old = register.obligation_set(from_version).by_id()
    new = register.obligation_set(to_version).by_id()
    return {
        "added": sorted(set(new) - set(old)),
        "removed": sorted(set(old) - set(new)),
        "changed": sorted(i for i in set(new) & set(old)
                          if new[i].fingerprint() != old[i].fingerprint()),
        "unchanged": sorted(i for i in set(new) & set(old)
                            if new[i].fingerprint() == old[i].fingerprint()),
    }


def risk_tier_for(obligation: Obligation, control: Optional[Control]) -> tuple[int, str]:
    """The remediation's risk tier and why. A regulatory remediation is never below tier 2 (it
    runs the full review panel); auth, approvals and payments — or a high-severity obligation —
    are tier 3, the high-risk lane with a person's sign-off."""
    touches = {str(t).lower() for t in (obligation.attrs.get("touches") or [])
               if isinstance(t, str)}
    if control is not None and control.sensitive:
        return 3, f"control {control.id} is marked sensitive"
    if control is not None and control.category in HIGH_RISK_CATEGORIES:
        return 3, f"control {control.id} is a {control.category} control"
    if touches & {"auth", "authentication", "approvals", "payments"}:
        return 3, f"obligation {obligation.id} touches {', '.join(sorted(touches))}"
    if obligation.severity == "high":
        return 3, f"obligation {obligation.id} is high severity"
    return 2, "a regulatory remediation runs at least the standard review tier"


def _rid(project_id: str, inputs_digest: str, obligation_id: str,
         control_id: Optional[str]) -> str:
    key = f"{project_id}|{inputs_digest}|{obligation_id}|{control_id or '-'}"
    return "rgap_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]


def _hint_repo(obligation: Obligation) -> Optional[str]:
    repo = obligation.attrs.get("repo")
    return str(repo).strip() or None if isinstance(repo, str) else None


def analyse(register: Register, from_version: str, to_version: str, assessor: Assessor, *,
            project_id: str) -> dict[str, Any]:
    """The gap list for one version change, computed (not stored): {inputs, inputs_digest,
    diff, results, gap_list_digest, summary}. `assessor` judges (obligation, control) pairs."""
    if from_version == to_version:
        raise AnalysisRefused("Name two different versions to compare (from_version and "
                              "to_version are the same).")
    try:
        old = register.obligation_set(from_version).by_id()
        new_set = register.obligation_set(to_version)
    except RegisterRefused as refused:
        raise AnalysisRefused(refused.reason) from refused
    new = new_set.by_id()
    inputs = register.snapshot(from_version, to_version)
    inputs_digest = digest(inputs)
    changes = diff(register, from_version, to_version)
    results: list[Result] = []
    for change in ("added", "changed", "unchanged"):
        for oid in changes[change]:
            ob = new[oid]
            previous = old.get(oid) if change == "changed" else None
            mapped = register.mapped_controls(oid)
            if change == "unchanged" and any(register.control(c) for c in mapped):
                continue   # unchanged and covered: nothing to judge (counted, not listed)
            controls = [c for c in (register.control(cid) for cid in mapped) if c is not None]
            unknown = [cid for cid in mapped if register.control(cid) is None]
            if not controls:
                tier, why = risk_tier_for(ob, None)
                words = ("No control in the library is mapped to this obligation"
                         + (f" (the mapping names {', '.join(unknown)}, which the library does "
                            "not have)" if unknown else "")
                         + ", so nothing meets it yet: a new control is needed."
                         + (" It did not change in this version: a standing hole the change "
                            "review surfaced." if change == "unchanged" else ""))
                results.append(Result(
                    _rid(project_id, inputs_digest, oid, None), oid, to_version, None, change,
                    "missing", words,
                    [{"type": "obligation", "id": oid, "version": to_version,
                      "citation": ob.citation, "fingerprint": ob.fingerprint()},
                     {"type": "mapping", "obligation_id": oid, "mapped_controls": mapped,
                      "in_library": []}],
                    {"kind": "rule", "rule": "no_mapped_control"},
                    change_brief=(f"Establish a control that meets {oid} ({ob.title}): "
                                  f"{ob.text[:300]}"),
                    repo=_hint_repo(ob), risk_tier=tier, risk_reason=why))
                continue
            for control in sorted(controls, key=lambda c: c.id):
                j = assessor.assess(ob, to_version, previous, control)
                verdict = j.verdict if j.verdict in ("satisfied", "impacted") else "impacted"
                tier, why = risk_tier_for(ob, control)
                repos = control.repos()
                results.append(Result(
                    _rid(project_id, inputs_digest, oid, control.id), oid, to_version,
                    control.id, change, verdict, j.reasoning, j.evidence, j.judged_by,
                    change_brief=j.change_brief, affected=list(j.affected),
                    repo=(repos[0] if repos else _hint_repo(ob)),
                    risk_tier=tier if verdict == "impacted" else None,
                    risk_reason=why if verdict == "impacted" else ""))
    retiring = controls_only_for(register, changes["removed"], new.keys())
    for cid in sorted(retiring):
        for oid in retiring[cid]:
            results.append(Result(
                _rid(project_id, inputs_digest, oid, cid), oid, from_version, cid, "removed",
                "retired", f"{oid} was removed in {to_version} and was the only obligation "
                f"mapped to {cid}: the control may be retired (a person decides; nothing is "
                "built).",
                [{"type": "obligation_removed", "id": oid, "last_version": from_version,
                  "fingerprint": old[oid].fingerprint()},
                 {"type": "mapping", "obligation_id": oid, "control_id": cid}],
                {"kind": "rule", "rule": "only_removed"}))
    results.sort(key=lambda r: (r.obligation_id, r.control_id or ""))
    listed = [r.as_dict() for r in results]
    summary = {o: sum(1 for r in results if r.outcome == o) for o in OUTCOMES}
    summary.update({"gaps": sum(1 for r in results if r.is_gap),
                    "unchanged": len(changes["unchanged"]),
                    **{f"{k}_obligations": len(changes[k]) for k in CHANGES}})
    return {"regime": register.regime, "from_version": from_version, "to_version": to_version,
            "inputs": inputs, "inputs_digest": inputs_digest, "diff": changes,
            "results": listed, "gap_list_digest": digest(listed), "summary": summary}


# ── Persisting and reading an analysis ───────────────────────────────────────────────────────

def analysis_id_for(project_id: str, inputs_digest: str) -> str:
    return "rcan_" + hashlib.sha256(f"{project_id}|{inputs_digest}".encode()).hexdigest()[:20]


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def stored(connection: Connection, project_id: str, analysis_id: str) -> Optional[dict[str, Any]]:
    row = connection.execute(text(
        "SELECT id, regime, from_version, to_version, inputs_digest, gap_list_digest, summary, "
        "created_by, created_at FROM reg_change_analyses WHERE project_id = :p AND id = :a"),
        {"p": project_id, "a": analysis_id}).mappings().first()
    if row is None:
        return None
    out = dict(row)
    out["summary"] = _json(out["summary"])
    out["created_at"] = out["created_at"].isoformat() if out.get("created_at") else None
    out["results"] = list_results(connection, project_id, analysis_id=analysis_id)
    out["gaps"] = [r for r in out["results"] if r["outcome"] in GAP_OUTCOMES]
    return out


_RESULT_COLUMNS = ("id, analysis_id, obligation_id, obligation_version, control_id, change, "
                   "outcome, reasoning, evidence, judged_by, change_brief, affected, repo, "
                   "risk_tier, risk_reason, status, code_task_run_id, remediation, created_at, "
                   "updated_at")


def _result_row(row: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for key in ("evidence", "judged_by", "affected", "remediation"):
        out[key] = _json(out.get(key))
    for key in ("created_at", "updated_at"):
        if out.get(key) is not None and hasattr(out[key], "isoformat"):
            out[key] = out[key].isoformat()
    out["is_gap"] = out["outcome"] in GAP_OUTCOMES
    return out


def list_results(connection: Connection, project_id: str, *, analysis_id: Optional[str] = None,
                 obligation_id: Optional[str] = None, gaps_only: bool = False,
                 ) -> list[dict[str, Any]]:
    where = ["project_id = :p"]
    params: dict[str, Any] = {"p": project_id}
    if analysis_id:
        where.append("analysis_id = :a")
        params["a"] = analysis_id
    if obligation_id:
        where.append("obligation_id = :o")
        params["o"] = obligation_id
    if gaps_only:
        where.append("outcome IN ('missing', 'impacted')")
    rows = connection.execute(text(
        f"SELECT {_RESULT_COLUMNS} FROM reg_change_gaps WHERE {' AND '.join(where)} "
        "ORDER BY obligation_id, COALESCE(control_id, ''), created_at"), params).mappings().all()
    return [_result_row(r) for r in rows]


def get_result(connection: Connection, project_id: str, gap_id: str) -> Optional[dict[str, Any]]:
    row = connection.execute(text(
        f"SELECT {_RESULT_COLUMNS} FROM reg_change_gaps WHERE project_id = :p AND id = :g"),
        {"p": project_id, "g": gap_id}).mappings().first()
    return _result_row(row) if row else None


def list_analyses(connection: Connection, project_id: str, *, limit: int = 25
                  ) -> list[dict[str, Any]]:
    rows = connection.execute(text(
        "SELECT id, regime, from_version, to_version, inputs_digest, gap_list_digest, summary, "
        "created_by, created_at FROM reg_change_analyses WHERE project_id = :p "
        "ORDER BY created_at DESC LIMIT :n"),
        {"p": project_id, "n": max(1, min(int(limit), 200))}).mappings().all()
    return [{**dict(r), "summary": _json(r["summary"]),
             "created_at": r["created_at"].isoformat() if r["created_at"] else None}
            for r in rows]


def run_analysis(connection: Connection, settings: Any, project_id: str, register_document: Any,
                 *, from_version: str, to_version: str, actor: str,
                 budget_usd: Optional[float] = None, assessor: Optional[Assessor] = None,
                 run_id: str = "") -> dict[str, Any]:
    """Analyse a register's version change and store the gap list; the SAME inputs return the
    stored analysis (``reused: true``) without asking the assessor again."""
    from ..core import emit_event

    try:
        register = (register_document if hasattr(register_document, "obligation_set")
                    else SnapshotRegister(register_document))
        inputs_digest = digest(register.snapshot(from_version, to_version))
    except RegisterRefused as refused:
        raise AnalysisRefused(refused.reason) from refused
    analysis_id = analysis_id_for(project_id, inputs_digest)
    existing = stored(connection, project_id, analysis_id)
    if existing is not None:
        return {**existing, "reused": True}
    if assessor is None:
        from .assessor import AgentAssessor

        budget = float(budget_usd if budget_usd is not None else DEFAULT_BUDGET_USD)
        assessor = AgentAssessor(connection, settings, project_id, ref=analysis_id,
                                 budget_usd_micros=int(round(budget * 1_000_000)),
                                 run_id=run_id)
    result = analyse(register, from_version, to_version, assessor, project_id=project_id)
    spend = {"assessor_calls": int(getattr(assessor, "calls", 0) or 0),
             "cost_usd_micros": int(getattr(assessor, "spent", 0) or 0)}
    summary = {**result["summary"], **spend}
    inserted = connection.execute(text(
        "INSERT INTO reg_change_analyses (id, project_id, regime, from_version, to_version, "
        "inputs, inputs_digest, gap_list_digest, summary, created_by) VALUES (:i, :p, :r, :f, "
        ":t, CAST(:inputs AS JSONB), :d, :g, CAST(:s AS JSONB), :a) "
        "ON CONFLICT (project_id, inputs_digest) DO NOTHING RETURNING id"),
        {"i": analysis_id, "p": project_id, "r": result["regime"], "f": from_version,
         "t": to_version, "inputs": canonical(result["inputs"]), "d": inputs_digest,
         "g": result["gap_list_digest"], "s": canonical(summary), "a": actor}).first()
    if inserted is None:  # another request stored the same analysis first: read theirs
        return {**(stored(connection, project_id, analysis_id) or {}), "reused": True}
    for r in result["results"]:
        status = "open" if r["is_gap"] else "no_action"
        connection.execute(text(
            "INSERT INTO reg_change_gaps (id, analysis_id, project_id, obligation_id, "
            "obligation_version, control_id, change, outcome, reasoning, evidence, judged_by, "
            "change_brief, affected, repo, risk_tier, risk_reason, status) VALUES (:id, :a, :p, "
            ":o, :v, :c, :ch, :out, :why, CAST(:ev AS JSONB), CAST(:jb AS JSONB), :brief, "
            "CAST(:aff AS JSONB), :repo, :tier, :tier_why, :st)"),
            {"id": r["id"], "a": analysis_id, "p": project_id, "o": r["obligation_id"],
             "v": r["obligation_version"], "c": r["control_id"], "ch": r["change"],
             "out": r["outcome"], "why": r["reasoning"], "ev": canonical(r["evidence"]),
             "jb": canonical(r["judged_by"]), "brief": r["change_brief"],
             "aff": canonical(r["affected"]), "repo": r["repo"], "tier": r["risk_tier"],
             "tier_why": r["risk_reason"], "st": status})
    emit_event(connection, project_id, "reg_change.gap_list_computed", actor,
               "reg_change_analysis", analysis_id,
               {"regime": result["regime"], "from_version": from_version,
                "to_version": to_version, "inputs_digest": inputs_digest,
                "gap_list_digest": result["gap_list_digest"], "summary": summary})
    return {**(stored(connection, project_id, analysis_id) or {}), "reused": False,
            "diff": result["diff"]}
