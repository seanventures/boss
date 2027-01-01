"""Evidence back to the obligation, and the queryable chain obligation → gap → task → PR → approval.

``on_merge_recorded`` runs where BOSS writes a REAL merge onto a build (``pr_merge.record``, the
one place a merge becomes true: BOSS's merge job, or GitHub's own state observed). When the build
is a regulatory remediation (``finalize_ctx.reg_change``), it records one evidence row for the
gap: the change (pull request, merged commit, what changed), the tests (what ran, whether they
passed) and the approval (the merge card, who approved it and when), sealed with the SHA-256 of
its canonical JSON. The gap becomes ``remediated``. Nothing here un-ships a merge: a failure to
record is swallowed by the caller and ``sync`` records it later.

``chain`` answers "what happened to this obligation" (or this gap, or this build) from the rows,
never from what anyone remembers.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Optional

from sqlalchemy import text
from sqlalchemy.engine import Connection

from .gaps import get_result, list_results
from .model import canonical

FCTX_KEY = "reg_change"


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return {}
    return value if value is not None else {}


def _iso(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _run(connection: Connection, run_id: str) -> Optional[dict[str, Any]]:
    row = connection.execute(text(
        "SELECT id, project_id, status, phase, title, spec, state, finalize_ctx, "
        "pull_request_url, pull_request_number, decision_id, created_at, updated_at "
        "FROM code_task_runs WHERE id = :i"), {"i": run_id}).mappings().first()
    if row is None:
        return None
    out = dict(row)
    for key in ("spec", "state", "finalize_ctx"):
        out[key] = _json(out.get(key))
    return out


def _approval(connection: Connection, decision_id: Optional[str]) -> dict[str, Any]:
    if not decision_id:
        return {}
    row = connection.execute(text(
        "SELECT id, status, risk_tier, approved_by, approved_at, executed_by, executed_at, "
        "question FROM decisions WHERE id = :d"), {"d": decision_id}).mappings().first()
    if row is None:
        return {"decision_id": decision_id}
    return {"decision_id": row["id"], "status": row["status"], "risk_tier": row["risk_tier"],
            "approved_by": row["approved_by"], "approved_at": _iso(row["approved_at"]),
            "executed_by": row["executed_by"], "executed_at": _iso(row["executed_at"]),
            "question": str(row["question"] or "")[:300]}


def _tests(run: Mapping[str, Any]) -> dict[str, Any]:
    state = run.get("state") or {}
    spec = run.get("spec") or {}
    results = []
    for t in state.get("tests") or []:
        if isinstance(t, Mapping):
            results.append({k: t.get(k) for k in ("command", "ok", "exit_code") if k in t})
    return {"commands": list(spec.get("test_commands") or []),
            "passed": state.get("tests_passed"), "results": results[:50]}


def _change(run: Mapping[str, Any], sha: str) -> dict[str, Any]:
    state = run.get("state") or {}
    fctx = run.get("finalize_ctx") or {}
    spec = run.get("spec") or {}
    files = state.get("impl_files") or state.get("changed_files") or []
    return {"pull_request_url": run.get("pull_request_url"),
            "pull_request_number": run.get("pull_request_number"),
            "merged_sha": sha, "merge": fctx.get("merge") or {},
            "repository": f"{spec.get('owner') or ''}/{spec.get('repo') or ''}".strip("/"),
            "diff_summary": str(state.get("diff_summary") or "")[:2000],
            "files": [str(f) for f in files][:100]}


def _gap_for_run(connection: Connection, run: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    link = (run.get("finalize_ctx") or {}).get(FCTX_KEY)
    if isinstance(link, Mapping) and link.get("gap_id"):
        gap = get_result(connection, str(run["project_id"]), str(link["gap_id"]))
        if gap is not None:
            return gap
    row = connection.execute(text(
        "SELECT id FROM reg_change_gaps WHERE project_id = :p AND code_task_run_id = :r"),
        {"p": run["project_id"], "r": run["id"]}).scalar()
    return get_result(connection, str(run["project_id"]), str(row)) if row else None


def on_merge_recorded(connection: Connection, run_id: str, sha: str) -> Optional[dict[str, Any]]:
    """Record a remediation's evidence when its merge is recorded; None for any other build."""
    if not run_id or not sha:
        return None
    if connection.execute(text("SELECT to_regclass('reg_change_gaps')")).scalar() is None:
        return None
    run = _run(connection, run_id)
    if run is None:
        return None
    gap = _gap_for_run(connection, run)
    if gap is None:
        return None
    from ..core import emit_event, make_id

    record = {"gap_id": gap["id"], "obligation_id": gap["obligation_id"],
              "obligation_version": gap["obligation_version"],
              "control_id": gap.get("control_id"), "outcome": gap["outcome"],
              "run_id": run_id, "change": _change(run, sha), "tests": _tests(run),
              "approval": _approval(connection, run.get("decision_id"))}
    content_hash = hashlib.sha256(canonical(record).encode("utf-8")).hexdigest()
    evidence_id = make_id("rgev")
    inserted = connection.execute(text(
        "INSERT INTO reg_change_evidence (id, project_id, gap_id, obligation_id, run_id, "
        "pull_request_url, merged_sha, record, content_hash) VALUES (:i, :p, :g, :o, :r, :u, "
        ":s, CAST(:rec AS JSONB), :h) ON CONFLICT (gap_id, run_id) DO NOTHING RETURNING id"),
        {"i": evidence_id, "p": run["project_id"], "g": gap["id"], "o": gap["obligation_id"],
         "r": run_id, "u": run.get("pull_request_url"), "s": sha, "rec": canonical(record),
         "h": content_hash}).scalar()
    if inserted is None:
        return None
    connection.execute(text(
        "UPDATE reg_change_gaps SET status = 'remediated', updated_at = now() "
        "WHERE project_id = :p AND id = :g"), {"p": run["project_id"], "g": gap["id"]})
    emit_event(connection, str(run["project_id"]), "reg_change.evidence_linked", "boss",
               "reg_change_gap", gap["id"],
               {"evidence_id": evidence_id, "obligation_id": gap["obligation_id"],
                "run_id": run_id, "merged_sha": sha, "content_hash": content_hash,
                "pull_request_url": run.get("pull_request_url")})
    return {"evidence_id": evidence_id, "content_hash": content_hash, **record}


def sync(connection: Connection, project_id: str) -> list[dict[str, Any]]:
    """Record the evidence of every remediating gap whose build merged but whose evidence is not
    on record yet (a merge recorded while the hook could not run). Returns what it recorded."""
    from ..pr_merge import merged_on_record

    out = []
    for gap in list_results(connection, project_id, gaps_only=True):
        if gap["status"] != "remediating" or not gap.get("code_task_run_id"):
            continue
        sha = merged_on_record(connection, project_id, str(gap["code_task_run_id"]))
        if sha:
            made = on_merge_recorded(connection, str(gap["code_task_run_id"]), sha)
            if made:
                out.append(made)
    return out


def evidence_of(connection: Connection, project_id: str, gap_id: str) -> list[dict[str, Any]]:
    rows = connection.execute(text(
        "SELECT id, run_id, pull_request_url, merged_sha, record, content_hash, recorded_at "
        "FROM reg_change_evidence WHERE project_id = :p AND gap_id = :g ORDER BY recorded_at"),
        {"p": project_id, "g": gap_id}).mappings().all()
    return [{**dict(r), "record": _json(r["record"]), "recorded_at": _iso(r["recorded_at"])}
            for r in rows]


def verify(entry: Mapping[str, Any]) -> bool:
    """The stored content hash is the hash of the stored record (nothing was edited after)."""
    record = entry.get("record") or {}
    return hashlib.sha256(canonical(record).encode("utf-8")).hexdigest() == entry.get(
        "content_hash")


def _task(connection: Connection, project_id: str, run_id: Optional[str]) -> dict[str, Any]:
    if not run_id:
        return {}
    run = _run(connection, run_id)
    if run is None:
        return {"run_id": run_id, "status": "unknown"}
    from ..pr_merge import merged_on_record

    sha = merged_on_record(connection, project_id, run_id)
    spec = run.get("spec") or {}
    return {
        "task": {"run_id": run_id, "status": run["status"], "phase": run["phase"],
                 "title": run["title"], "risk_tier": spec.get("risk_tier"),
                 "repository": f"{spec.get('owner') or ''}/{spec.get('repo') or ''}".strip("/"),
                 "link": (run.get("finalize_ctx") or {}).get(FCTX_KEY)},
        "pull_request": ({"url": run.get("pull_request_url"),
                          "number": run.get("pull_request_number"),
                          "merged": bool(sha), "merged_sha": sha or None}
                         if run.get("pull_request_url") else None),
        "approval": _approval(connection, run.get("decision_id")) or None,
    }


def chain(connection: Connection, project_id: str, *, obligation_id: Optional[str] = None,
          gap_id: Optional[str] = None, run_id: Optional[str] = None) -> dict[str, Any]:
    """{links: [...]}: for each gap (of the obligation, the one gap, or the build's gap), the
    obligation, the gap with its evidence and reasoning, its build, the pull request, the
    approval and the recorded evidence (each with ``verified``)."""
    if run_id and not gap_id:
        run = _run(connection, run_id)
        gap = _gap_for_run(connection, run) if run and run["project_id"] == project_id else None
        gap_id = gap["id"] if gap else None
        if gap_id is None:
            return {"links": []}
    if gap_id:
        one = get_result(connection, project_id, gap_id)
        gaps = [one] if one else []
    else:
        gaps = list_results(connection, project_id, obligation_id=obligation_id)
    links = []
    for gap in gaps:
        inputs = _json(connection.execute(text(
            "SELECT inputs FROM reg_change_analyses WHERE id = :a"),
            {"a": gap["analysis_id"]}).scalar())
        obligation = next((dict(o) for v in inputs.get("versions") or []
                           if str(v.get("version")) == gap["obligation_version"]
                           for o in v.get("obligations") or [] if o.get("id") ==
                           gap["obligation_id"]), {"id": gap["obligation_id"]})
        evidence = evidence_of(connection, project_id, gap["id"])
        links.append({
            "obligation": {**obligation, "version": gap["obligation_version"],
                           "regime": inputs.get("regime")},
            "gap": gap,
            **_task(connection, project_id, gap.get("code_task_run_id")),
            "evidence": [{**e, "verified": verify(e)} for e in evidence],
        })
    return {"links": links}


# ── The shapes the attestation stream reads (packs/regulatory-change reg_attest/interface.py) ─

def gap_record(gap: Mapping[str, Any], evidence_ids: Optional[list[str]] = None) -> dict[str, Any]:
    """A gap row as the attestation/report interface's ``Gap`` record."""
    return {"id": gap["id"], "obligation_id": gap["obligation_id"], "kind": gap["outcome"],
            "summary": gap.get("reasoning") or "", "control_id": gap.get("control_id"),
            "status": gap.get("status") or "open",
            "remediation_build": gap.get("code_task_run_id"),
            "evidence_ids": tuple(evidence_ids or ())}


def evidence_record(entry: Mapping[str, Any]) -> dict[str, Any]:
    """An evidence row as the attestation/report interface's ``Evidence`` record."""
    record = entry.get("record") or {}
    change = record.get("change") or {}
    return {"id": entry["id"], "control_id": record.get("control_id"),
            "kind": "remediation_merge",
            "uri": change.get("pull_request_url") or f"boss://code-tasks/{entry.get('run_id')}",
            "title": f"Remediation of {record.get('obligation_id')} merged "
                     f"({str(change.get('merged_sha') or '')[:12]})",
            "captured_at": entry.get("recorded_at"), "source": "reg_change",
            "obligation_ids": (record.get("obligation_id"),)}
