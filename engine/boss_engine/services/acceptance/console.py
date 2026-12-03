"""THE ACCEPTANCE CONSOLE'S READS AND ACTIONS (BOSSAPP-1224 AA-I, BOSSAPP-1226 AA-K; LLD §8).

One service behind every surface that shows or moves an acceptance check or a findings-ledger
row: the run page's verdict and flow, the exec drawer, the Findings page, its waive / file
actions, "Check again" and a decision card's "Send back". The API routes
(apps/api/app/routers/acceptance_console.py) and the MCP tools (tools/acceptance_tools.py) are thin
clients of these functions, so a person in the console and an agent over MCP read and act on the
same thing (one agent path).

Nothing here calls a model or adds a table: it reads `acceptance_checks`, `findings`,
`finding_observations` and the tracker bindings the ledger and filing already write, and moves
rows only through `ledger.transition`, `filing` and the runner's `send_acceptance_back`.

Out of scope (noted): dual control for waiving a BLOCKER under the strict profile (LLD §5.1) is
not enforced here; a waiver needs a signed-in person and a reason on every profile.
"""
from __future__ import annotations

import functools
import json
import logging
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import bindparam, text

from . import checks as _checks
from . import ledger as _ledger
from . import report as _report

_log = logging.getLogger(__name__)

#: Status groups the Findings page filters by (`status=`), each a set of ledger statuses.
STATUS_GROUPS: dict[str, tuple[str, ...]] = {
    "open": ("open",),
    "in_followup": ("in_progress",),
    "live": ("open", "in_progress"),
    "fixed": ("fixed",),
    "waived": ("waived", "wont_fix"),
    "merged": ("duplicate",),
    "all": ("open", "in_progress", "fixed", "waived", "wont_fix", "duplicate", "superseded"),
}
#: Who found a row, by the stage of its observations: (label, two-letter badge).
FINDER_WORDS: dict[str, tuple[str, str]] = {
    "acceptance_step": ("Acceptance", "AC"),
    "acceptance_check": ("Inner check", "IN"),
    "review_code": ("Code review", "CO"),
    "security_check": ("Security", "SE"),
    "consistency_check": ("Consistency", "CN"),
    "readiness": ("Readiness", "RD"),
}
_SOURCE_WORDS = {"ticket": None, "prd": "PRD", "brief": "brief", "criteria": "criteria",
                 "template": "template", "operator": "operator",
                 # A config remediation's own sources (remediation_contract).
                 "checker": "checker", "contract_tests": "contract tests",
                 "partner_file": "partner's file"}
_LIVE_RUN = ("queued", "running")
_CMD_KEYS = ("id", "cmd", "kind", "exit", "status", "duration_ms", "replay", "refused",
             "timed_out", "method", "url")
_OUTPUT_CAP = 8000
_E_REF = re.compile(r"\bE(\d+)\b")
_ROLE_FILE = (Path(__file__).resolve().parents[4] / "packages" / "specpack" / "roles"
              / "acceptance_agent.yaml")


class SendBackRefused(Exception):
    """A decision that cannot be sent back now (answered, not an acceptance card, nothing open)."""


# ── small helpers ────────────────────────────────────────────────────────────────────────────

@functools.lru_cache(maxsize=1)
def agent_name() -> str:
    """The Acceptance Agent's callsign from its role spec ("Assay"); its title when unreadable."""
    try:
        import yaml

        spec = yaml.safe_load(_ROLE_FILE.read_text(encoding="utf-8")) or {}
        name = str(((spec.get("persona") or {}).get("callsign")) or "").strip()
        return name or "Acceptance Agent"
    except Exception:  # noqa: BLE001 — a name is decoration; never fail a read on it
        return "Acceptance Agent"


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def finder_of(stage: str) -> dict[str, str]:
    stage = str(stage or "")
    label, short = FINDER_WORDS.get(stage, (None, None))
    if label is None:
        label = stage.replace("_", " ").strip().title() or "Unknown"
        short = (re.sub(r"[^A-Za-z]", "", label)[:2] or "??").upper()
    return {"stage": stage, "label": label, "short": short}


def _sev_rank(sev: Any) -> int:
    s = str(sev or "").lower()
    return _ledger.SEVERITIES.index(s) if s in _ledger.SEVERITIES else 1


def _floor(severity: Optional[str]) -> list[str]:
    lo = _sev_rank(severity or "nit")
    return [s for s in _ledger.SEVERITIES if _ledger.SEVERITIES.index(s) >= lo]


def _short_id(run_id: str) -> str:
    return run_id if len(run_id) <= 10 else run_id[:9] + "…"


def _pr_label(pr_url: str) -> str:
    m = re.search(r"/pull/(\d+)", pr_url or "")
    return f"PR #{m.group(1)}" if m else "Change"


def _project_org(connection: Any, project_id: str) -> Optional[str]:
    return connection.execute(text(
        "SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
        "WHERE p.id = :p"), {"p": project_id}).scalar()


def _audit(connection: Any, project_id: str, event_type: str, *, actor: str,
           target_type: str, target_id: str, details: Mapping[str, Any]) -> None:
    """The hash-chained identity audit for a person's ledger move. Never raises: the product
    event the ledger emits is the record pages read; this is the security log's."""
    try:
        from ...identity import audit, lineage

        org = _project_org(connection, project_id)
        if not org:
            return
        ctx = lineage.current_context()
        with connection.begin_nested():
            if ctx is not None and str(getattr(ctx.principal, "id", "")) == str(actor):
                event = audit.SecurityEvent.from_context(
                    ctx, event_type, audit.Outcome.SUCCESS, target_type=target_type,
                    target_id=target_id, scope=f"project:{project_id}", details=dict(details))
            else:
                kind = "user" if str(actor).startswith("usr_") else "system"
                event = audit.SecurityEvent(
                    org_id=org, event_type=event_type, outcome=audit.Outcome.SUCCESS,
                    actor_principal_id=str(actor) or None, actor_kind=kind,
                    target_type=target_type, target_id=target_id,
                    scope=f"project:{project_id}", details=dict(details))
            audit.record(event, db=connection)
    except Exception as error:  # noqa: BLE001
        _log.warning("acceptance audit %s not written: %s", event_type, error)


def _emit(connection: Any, project_id: str, event: str, actor: str, entity: str,
          entity_id: str, data: Mapping[str, Any]) -> None:
    from ..core import emit_event

    try:
        with connection.begin_nested():
            emit_event(connection, project_id, event, actor, entity, entity_id, dict(data))
    except Exception:  # noqa: BLE001 — the change is the record; the event is a courtesy
        _log.warning("event %s not emitted", event)


# ── finding rows, shaped once ────────────────────────────────────────────────────────────────

def _finders_of(connection: Any, ids: list[str]) -> dict[str, list[dict[str, str]]]:
    if not ids:
        return {}
    rows = connection.execute(text(
        "SELECT finding_id, stage, min(at) AS first, min(id) AS seq FROM finding_observations "
        "WHERE finding_id IN :ids GROUP BY finding_id, stage ORDER BY first, seq"
    ).bindparams(bindparam("ids", expanding=True)), {"ids": ids}).mappings().all()
    out: dict[str, list[dict[str, str]]] = {}
    for r in rows:
        if r["stage"]:
            out.setdefault(str(r["finding_id"]), []).append(finder_of(r["stage"]))
    return out


def _run_status(connection: Any, run_ids: Iterable[str]) -> dict[str, str]:
    ids = sorted({str(r) for r in run_ids if r})
    if not ids:
        return {}
    rows = connection.execute(text(
        "SELECT id, status FROM code_task_runs WHERE id IN :ids"
    ).bindparams(bindparam("ids", expanding=True)), {"ids": ids}).all()
    return {str(r[0]): str(r[1]) for r in rows}


def _keys_of(connection: Any, ids: Iterable[str]) -> dict[str, str]:
    ids = sorted({str(i) for i in ids if i})
    if not ids:
        return {}
    rows = connection.execute(text(
        "SELECT id, number FROM findings WHERE id IN :ids"
    ).bindparams(bindparam("ids", expanding=True)), {"ids": ids}).all()
    return {str(r[0]): f"F-{r[1]}" for r in rows}


def shape_rows(connection: Any, project_id: str,
               rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Ledger rows as every console surface reads them (the Findings page, the run's open gaps,
    the MCP tools): finders, ticket, follow-up status and the merged-into key resolved."""
    raw = [r for r in (dict(x) for x in rows or []) if r.get("id")]
    if not raw:
        return []
    raw = _report.enrich_ledger_rows(connection, project_id, raw)
    ids = [str(r["id"]) for r in raw]
    finders = _finders_of(connection, ids)
    statuses = _run_status(connection, (r.get("followup_run_id") for r in raw))
    dup_keys = _keys_of(connection, (r.get("duplicate_of") for r in raw))
    out = []
    for r in raw:
        tk = r.get("ticket") if isinstance(r.get("ticket"), Mapping) else None
        fu = str(r.get("followup_run_id") or "") or None
        out.append({
            "id": r["id"], "key": r.get("key") or _ledger.human_key(r),
            "number": r.get("number"), "kind": r.get("kind"), "severity": r.get("severity"),
            "title": r.get("title"), "body": r.get("body") or "", "status": r.get("status"),
            "contract_item_id": r.get("contract_item_id"),
            "seen_count": int(r.get("seen_count") or 0),
            "reopened_count": int(r.get("reopened_count") or 0),
            "finders": finders.get(str(r["id"]), []),
            "ticket": ({"provider": tk.get("provider"), "key": tk.get("key"),
                        "url": tk.get("url"), "state": tk.get("state")}
                       if tk and tk.get("key") else None),
            "followup_run_id": fu, "followup_status": statuses.get(fu) if fu else None,
            "resolved_check_id": r.get("resolved_check_id"),
            "duplicate_of": r.get("duplicate_of"),
            "duplicate_of_key": dup_keys.get(str(r.get("duplicate_of") or "")),
            "pr_url": r.get("pr_url"), "lineage_root_run_id": r.get("lineage_root_run_id"),
            "waived_by": r.get("waived_by"), "waive_reason": r.get("waive_reason"),
            "created_at": _iso(r.get("created_at")), "updated_at": _iso(r.get("updated_at")),
            "last_seen_at": _iso(r.get("last_seen_at")),
            "path": r.get("path"), "line": r.get("line"),
        })
    return out


# ── the run page: verdict, flow, open gaps ───────────────────────────────────────────────────

def _commands_summary(commands: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [{k: c.get(k) for k in _CMD_KEYS} for c in commands or [] if isinstance(c, Mapping)]


def _evidence_refs(item: Mapping[str, Any], known: set[str]) -> list[str]:
    refs: list[str] = []
    for r in item.get("evidence_refs") or []:
        r = str(r if not isinstance(r, Mapping) else r.get("ref") or r.get("id") or "")
        if r in known and r not in refs:
            refs.append(r)
    for m in _E_REF.finditer(str(item.get("evidence") or "")):
        r = f"E{m.group(1)}"
        if r in known and r not in refs:
            refs.append(r)
    return refs


def _sources_label(contract: Optional[Mapping[str, Any]]) -> str:
    bits: list[str] = []
    for s in (contract or {}).get("sources") or []:
        if not isinstance(s, Mapping):
            continue
        word = _SOURCE_WORDS.get(str(s.get("kind")), str(s.get("kind") or ""))
        word = word or str(s.get("ref") or "ticket")
        if word and word not in bits:
            bits.append(word)
    return " + ".join(bits)


def _shape_check(check: Mapping[str, Any]) -> dict[str, Any]:
    commands = list(check.get("commands") or [])
    known = {str(c.get("id")) for c in commands if isinstance(c, Mapping) and c.get("id")}
    raw_by_id = {str(i.get("id")): i for i in check.get("items") or [] if isinstance(i, Mapping)}
    items = []
    for it in check.get("ordered_items") or _report.ordered_items(check):
        raw = raw_by_id.get(str(it.get("id")), {})
        items.append({**it, "evidence_refs": _evidence_refs({**raw, **it}, known)})
    contract = check.get("contract") if isinstance(check.get("contract"), Mapping) else None
    return {
        "id": check.get("id"), "verdict": check.get("verdict"), "status": check.get("status"),
        "layer": check.get("layer"), "mode": check.get("mode"),
        "head_sha": check.get("head_sha"), "pr_url": check.get("pr_url"),
        "created_at": _iso(check.get("created_at")),
        "duration_ms": int(check.get("duration_ms") or 0),
        "cost_usd": round(int(check.get("cost_usd_micros") or 0) / 1_000_000, 4),
        "engine": check.get("engine"), "model": check.get("model"), "why": check.get("why") or "",
        "agent": {"role": "acceptance_agent", "name": agent_name()},
        "banner": check.get("banner") or _report.verdict_banner(check),
        "contract": ({"id": contract.get("id"), "version": contract.get("version"),
                      "items_count": contract.get("items_count"),
                      "sources": [{"kind": s.get("kind"), "ref": s.get("ref"), "url": s.get("url")}
                                  for s in contract.get("sources") or [] if isinstance(s, Mapping)]}
                     if contract else None),
        "items": items, "diff": dict(check.get("diff") or {}),
        "commands": _commands_summary(commands),
    }


def _lineage_counts(connection: Any, project_id: str, lineage: str) -> tuple[int, int]:
    """(rows of the lineage with a tracker ticket, rows merged into another)."""
    row = connection.execute(text(
        "SELECT count(*) FILTER (WHERE EXISTS (SELECT 1 FROM work_tracker_bindings b "
        "  WHERE b.work_item_id = f.work_item_id AND b.external_key IS NOT NULL)) AS filed, "
        "count(*) FILTER (WHERE f.status = 'duplicate') AS merged "
        "FROM findings f WHERE f.project_id = :p AND f.lineage_root_run_id = :l"),
        {"p": project_id, "l": lineage}).mappings().first()
    return int(row["filed"] or 0), int(row["merged"] or 0)


def _lineage_followup(connection: Any, project_id: str, lineage: str
                      ) -> Optional[dict[str, Any]]:
    run_id = connection.execute(text(
        "SELECT followup_run_id FROM findings WHERE project_id = :p "
        "AND lineage_root_run_id = :l AND followup_run_id IS NOT NULL "
        "ORDER BY held_at DESC NULLS LAST, updated_at DESC LIMIT 1"),
        {"p": project_id, "l": lineage}).scalar()
    if not run_id:
        run_id = connection.execute(text(
            "SELECT id FROM code_task_runs WHERE project_id = :p "
            "AND finalize_ctx->>'root_run_id' = :l AND finalize_ctx->>'is_followup' = 'true' "
            "ORDER BY created_at DESC LIMIT 1"), {"p": project_id, "l": lineage}).scalar()
    if not run_id:
        return None
    return {"run_id": str(run_id),
            "status": _run_status(connection, [str(run_id)]).get(str(run_id), "unknown")}


def _flow(check: Optional[Mapping[str, Any]], pending: Optional[Mapping[str, Any]],
          filed: int, merged: int, followup: Optional[Mapping[str, Any]]) -> list[dict[str, Any]]:
    contract = (check or {}).get("contract") if isinstance((check or {}).get("contract"),
                                                          Mapping) else None
    nodes: list[dict[str, Any]] = []
    if contract:
        label = _sources_label(contract)
        n = contract.get("items_count") or len((check or {}).get("items") or [])
        nodes.append({"key": "contract", "label": "Contract",
                      "detail": f"{n} items" + (f" · {label}" if label else ""), "state": "done"})
    else:
        n = len((check or {}).get("items") or [])
        nodes.append({"key": "contract", "label": "Contract",
                      "detail": f"{n} items" if n else ("no contract" if check else
                                                         "no contract yet"),
                      "state": "done" if n else ("bad" if check else "todo")})
    cmds = [c for c in (check or {}).get("commands") or [] if isinstance(c, Mapping)]
    http = sum(1 for c in cmds if c.get("kind") == "http")
    execs = len(cmds) - http
    if pending and not check:
        ran = {"detail": "running now", "state": "now"}
    elif cmds:
        ran = {"detail": f"{execs} command{'s' if execs != 1 else ''} · {http} HTTP",
               "state": "done"}
    elif check and not contract and not (check.get("items") or []):
        ran = {"detail": "nothing to check", "state": "todo"}
    elif check:
        ran = {"detail": "read the tree" if check.get("mode") == "static" else "nothing ran",
               "state": "done" if check.get("mode") == "static" else "todo"}
    else:
        ran = {"detail": "not run yet", "state": "todo"}
    nodes.append({"key": "ran", "label": "Ran it", **ran})
    banner = (check or {}).get("banner") or {}
    if pending:
        verdict = {"detail": "checking…", "state": "now"}
    elif not check:
        verdict = {"detail": "not checked", "state": "todo"}
    elif banner.get("accepted"):
        verdict = {"detail": "accepted", "state": "done"}
    elif banner.get("verdict") == "no_contract":
        verdict = {"detail": "couldn't check: no contract", "state": "bad"}
    elif banner.get("verdict") == "not_run":
        verdict = {"detail": "not checked", "state": "bad"}
    else:
        verdict = {"detail": "not accepted", "state": "bad"}
    nodes.append({"key": "verdict", "label": "Verdict", **verdict})
    nodes.append({"key": "tickets", "label": "Tickets",
                  "detail": f"{filed} filed · {merged} merged",
                  "state": "done" if filed or merged else "todo"})
    if followup:
        st = str(followup.get("status") or "")
        state = ("now" if st in _LIVE_RUN else "done" if st in ("completed", "succeeded")
                 else "bad" if st in ("failed", "cancelled", "blocked") else "todo")
        nodes.append({"key": "followup", "label": "Follow-up", "run_id": followup["run_id"],
                      "detail": f"{_short_id(str(followup['run_id']))} {st or 'queued'}",
                      "state": state})
    else:
        nodes.append({"key": "followup", "label": "Follow-up", "run_id": None,
                      "detail": "none", "state": "todo"})
    return nodes


def run_view(connection: Any, project_id: str, workflow_run_id: str) -> dict[str, Any]:
    """The run's acceptance: its latest completed check (verdict first), the check's flow,
    the lineage's open ledger rows and the checks before it. Raises LookupError for a run
    that is not this project's."""
    if connection.execute(text("SELECT 1 FROM workflow_runs WHERE id = :w AND project_id = :p"),
                          {"w": workflow_run_id, "p": project_id}).first() is None:
        raise LookupError(f"no workflow run {workflow_run_id}")
    newest = connection.execute(text(
        "SELECT id, status, lineage_root_run_id, code_task_run_id, pr_url FROM acceptance_checks "
        "WHERE project_id = :p AND workflow_run_id = :w ORDER BY created_at DESC, id DESC LIMIT 1"),
        {"p": project_id, "w": workflow_run_id}).mappings().first()
    out: dict[str, Any] = {"ok": True, "run_id": workflow_run_id, "project_id": project_id,
                           "check": None, "history": [], "flow": [], "open_rows": [],
                           "totals": {"tickets_filed": 0, "merged": 0, "followup": None}}
    if newest is None:
        out["flow"] = _flow(None, None, 0, 0, None)
        return out
    lineage = str(newest["lineage_root_run_id"])
    pending_row = connection.execute(text(
        "SELECT id, status FROM acceptance_checks WHERE project_id = :p "
        "AND (lineage_root_run_id = :l OR workflow_run_id = :w) AND status IN ('queued', 'running') "
        "ORDER BY created_at DESC LIMIT 1"),
        {"p": project_id, "l": lineage, "w": workflow_run_id}).mappings().first()
    pending = {"id": pending_row["id"], "status": pending_row["status"]} if pending_row else None
    latest = _report.latest_for_run(connection, project_id, workflow_run_id,
                                    build_run_id=newest["code_task_run_id"],
                                    pr_url=newest["pr_url"])
    check = _shape_check(latest) if latest else None
    rows = shape_rows(connection, project_id, (latest or {}).get("open_rows") or
                      _ledger.open_for(connection, project_id=project_id, lineage=lineage,
                                       min_severity="minor"))
    hist = connection.execute(text(
        "SELECT id, verdict, layer, mode, head_sha, created_at, counts FROM acceptance_checks "
        "WHERE project_id = :p AND lineage_root_run_id = :l AND status = 'completed' "
        "ORDER BY created_at DESC, id DESC LIMIT 10"), {"p": project_id, "l": lineage}
    ).mappings().all()
    filed, merged = _lineage_counts(connection, project_id, lineage)
    followup = _lineage_followup(connection, project_id, lineage)
    out.update({
        "check": check,
        "history": [{"id": h["id"], "verdict": h["verdict"], "layer": h["layer"],
                     "mode": h["mode"], "head_sha": h["head_sha"],
                     "created_at": _iso(h["created_at"]),
                     "counts": _checks._j(h["counts"], {})} for h in hist],  # noqa: SLF001
        "flow": _flow(check, pending, filed, merged, followup),
        "open_rows": rows,
        "totals": {"tickets_filed": filed, "merged": merged, "followup": followup},
    })
    if pending:
        out["pending"] = pending
    return out


def check_detail(connection: Any, check_id: str, command_id: Optional[str] = None
                 ) -> dict[str, Any]:
    """One check, whole: its commands WITH what they printed (each stream capped), for the
    exec drawer. With `command_id` only that command. LookupError when either is missing."""
    check = _checks.get(connection, check_id)
    if check is None:
        raise LookupError(f"no acceptance check {check_id}")
    commands = []
    for c in check.get("commands") or []:
        if not isinstance(c, Mapping):
            continue
        cmd = {**{k: c.get(k) for k in _CMD_KEYS},
               "stdout": str(c.get("stdout") or "")[:_OUTPUT_CAP],
               "stderr": str(c.get("stderr") or "")[:_OUTPUT_CAP],
               "cwd": c.get("cwd"), "tree_dirty": c.get("tree_dirty"), "plain": c.get("plain")}
        commands.append(cmd)
    shaped = {k: v for k, v in check.items() if k not in ("commands",)}
    for k in ("created_at",):
        shaped[k] = _iso(shaped.get(k))
    shaped["cost_usd"] = round(int(check.get("cost_usd_micros") or 0) / 1_000_000, 4)
    shaped["commands"] = commands
    shaped["agent"] = {"role": "acceptance_agent", "name": agent_name()}
    out: dict[str, Any] = {"ok": True, "check": shaped}
    if command_id:
        hit = next((c for c in commands if str(c.get("id")) == str(command_id)), None)
        if hit is None:
            raise LookupError(f"no command {command_id} in {check_id}")
        out = {"ok": True, "check_id": check_id, "command": hit}
    return out


# ── the Findings page ────────────────────────────────────────────────────────────────────────

def _filters(project_id: str, *, severity: Optional[str], pr: Optional[str],
             lineage: Optional[str], kind: Optional[str], finder_stage: Optional[str],
             q: Optional[str]) -> tuple[str, dict[str, Any]]:
    where = ["f.project_id = :p", "f.severity IN :sev"]
    params: dict[str, Any] = {"p": project_id, "sev": _floor(severity)}
    if pr:
        where.append("f.pr_url = :pr")
        params["pr"] = pr
    if lineage:
        where.append("f.lineage_root_run_id = :lin")
        params["lin"] = lineage
    if kind:
        where.append("f.kind = :kind")
        params["kind"] = kind
    if finder_stage:
        where.append("EXISTS (SELECT 1 FROM finding_observations o WHERE o.finding_id = f.id "
                     "AND o.stage = :stage)")
        params["stage"] = finder_stage
    if q and q.strip():
        m = re.fullmatch(r"(?i)\s*F-(\d+)\s*", q)
        if m:
            where.append("f.number = :num")
            params["num"] = int(m.group(1))
        else:
            where.append("(f.title ILIKE :q OR f.body ILIKE :q OR f.contract_item_id ILIKE :q "
                         "OR COALESCE(f.path, '') ILIKE :q)")
            params["q"] = f"%{q.strip()}%"
    return " AND ".join(where), params


def list_findings(connection: Any, project_id: str, *, status: str = "live",
                  severity: Optional[str] = "minor", pr: Optional[str] = None,
                  lineage: Optional[str] = None, kind: Optional[str] = None,
                  finder: Optional[str] = None, q: Optional[str] = None, limit: int = 50,
                  offset: int = 0) -> dict[str, Any]:
    """The project's ledger, filtered: counts per status group (same filters), the page of rows,
    the pull requests and finders to filter by, and how many open gaps have no ticket yet."""
    group = status if status in STATUS_GROUPS else "live"
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    where, params = _filters(project_id, severity=severity, pr=pr, lineage=lineage, kind=kind,
                             finder_stage=finder, q=q)
    by_status = {str(r[0]): int(r[1]) for r in connection.execute(text(
        f"SELECT f.status, count(*) FROM findings f WHERE {where} GROUP BY f.status"
    ).bindparams(bindparam("sev", expanding=True)), params).all()}
    counts = {g: sum(by_status.get(s, 0) for s in STATUS_GROUPS[g])
              for g in ("open", "in_followup", "fixed", "waived", "merged")}
    counts["total"] = sum(by_status.values())
    order = ("(f.kind <> 'security'), CASE f.severity WHEN 'blocker' THEN 0 WHEN 'major' THEN 1 "
             "WHEN 'minor' THEN 2 ELSE 3 END, (f.kind <> 'acceptance_gap'), f.number"
             if group in ("live", "open", "in_followup")
             else "f.updated_at DESC, f.number DESC")
    rows = connection.execute(text(
        f"SELECT f.* FROM findings f WHERE {where} AND f.status IN :st "
        f"ORDER BY {order} LIMIT :lim OFFSET :off"
    ).bindparams(bindparam("sev", expanding=True), bindparam("st", expanding=True)),
        {**params, "st": list(STATUS_GROUPS[group]), "lim": limit, "off": offset}
    ).mappings().all()
    total = sum(by_status.get(s, 0) for s in STATUS_GROUPS[group])
    items = shape_rows(connection, project_id, (_ledger._row(r) for r in rows))  # noqa: SLF001
    prs = [{"pr_url": r["pr_url"], "number": (int(m.group(1)) if (m := re.search(
                r"/pull/(\d+)", r["pr_url"] or "")) else None),
            "lineage": r["lineage"], "label": _pr_label(r["pr_url"])}
           for r in connection.execute(text(
               "SELECT pr_url, min(lineage_root_run_id) AS lineage, max(updated_at) AS at "
               "FROM findings WHERE project_id = :p AND pr_url IS NOT NULL "
               "GROUP BY pr_url ORDER BY at DESC LIMIT 50"), {"p": project_id}).mappings().all()]
    finders = [finder_of(r[0]) for r in connection.execute(text(
        "SELECT DISTINCT o.stage FROM finding_observations o JOIN findings f ON f.id = o.finding_id "
        "WHERE f.project_id = :p ORDER BY o.stage"), {"p": project_id}).all() if r[0]]
    unfiled = connection.execute(text(
        "SELECT count(*) FROM findings f WHERE f.project_id = :p "
        "AND f.status IN ('open', 'in_progress') "
        "AND (f.severity IN ('major', 'blocker') OR f.kind = 'acceptance_gap') "
        "AND (CAST(:pr AS TEXT) IS NULL OR f.pr_url = :pr) "
        "AND (CAST(:lin AS TEXT) IS NULL OR f.lineage_root_run_id = :lin) "
        "AND NOT EXISTS (SELECT 1 FROM work_tracker_bindings b WHERE b.work_item_id = f.work_item_id "
        "AND b.external_key IS NOT NULL)"),
        {"p": project_id, "pr": pr, "lin": lineage}).scalar()
    return {"ok": True, "status": group, "counts": counts, "total": total, "items": items,
            "prs": prs, "finders": finders, "unfiled_gaps": int(unfiled or 0),
            "limit": limit, "offset": offset}


def _get_row(connection: Any, finding_id: str, project_id: Optional[str] = None
             ) -> dict[str, Any]:
    """A row by id, or by its key (`F-3`) when a project is given (the MCP tools take either)."""
    row = _ledger.get(connection, finding_id)
    if row is None and project_id:
        row = _ledger.by_key(connection, project_id, finding_id)
    if row is None or (project_id and str(row["project_id"]) != str(project_id)):
        raise LookupError(f"no finding {finding_id}")
    return row


def finding_detail(connection: Any, finding_id: str, *, project_id: Optional[str] = None
                   ) -> dict[str, Any]:
    """One row, its observations and its life: found → merged → filed → follow-up → proven
    fixed (or waived)."""
    row = _get_row(connection, finding_id, project_id)
    shaped = shape_rows(connection, row["project_id"], [row])[0]
    obs = _ledger.observations(connection, row["id"])
    observations = [{"stage": o.get("stage"), "label": finder_of(o.get("stage") or "")["label"],
                     "status_seen": o.get("status_seen"), "run_id": o.get("run_id"),
                     "check_id": o.get("check_id"), "at": _iso(o.get("at"))} for o in obs]
    life: list[dict[str, Any]] = []
    first = next((o for o in observations if o["status_seen"] == "open"),
                 observations[0] if observations else None)
    life.append({"key": "found", "label": "Found",
                 "detail": (f"{first['label']} · round 1" if first else "by BOSS"),
                 "state": "done", "at": first["at"] if first else shaped["created_at"]})
    merged_in = connection.execute(text(
        "SELECT number, contract_item_id FROM findings WHERE duplicate_of = :i ORDER BY number"),
        {"i": row["id"]}).mappings().all()
    if shaped["status"] == "duplicate" and shaped["duplicate_of_key"]:
        life.append({"key": "merged", "label": "Merged",
                     "detail": f"into {shaped['duplicate_of_key']}", "state": "done",
                     "at": shaped["updated_at"]})
    elif merged_in:
        what = ", ".join(str(m["contract_item_id"] or f"F-{m['number']}") for m in merged_in)
        life.append({"key": "merged", "label": "Merged",
                     "detail": f"with {what} by {agent_name()}", "state": "done", "at": None})
    tk = shaped.get("ticket")
    life.append({"key": "filed", "label": "Filed",
                 "detail": (str(tk["key"]) if tk else "BOSS work item only"),
                 "state": "done" if tk else "todo", "at": None})
    fu, fst = shaped.get("followup_run_id"), shaped.get("followup_status")
    life.append({"key": "followup", "label": "Follow-up",
                 "detail": f"{_short_id(fu)} {fst or 'queued'}" if fu else "none yet",
                 "state": ("now" if fst in _LIVE_RUN else "done" if fu else "todo"),
                 "at": None, "run_id": fu})
    if shaped["status"] in ("waived", "wont_fix"):
        life.append({"key": "waived", "label": "Waived" if shaped["status"] == "waived"
                     else "Won't fix", "detail": shaped.get("waive_reason") or "",
                     "state": "done", "at": shaped["updated_at"], "by": shaped.get("waived_by")})
    fixed = shaped["status"] == "fixed"
    life.append({"key": "fixed", "label": "Proven fixed",
                 "detail": f"check {shaped['resolved_check_id']}" if fixed and
                 shaped.get("resolved_check_id") else ("proven" if fixed else "next check"),
                 "state": "done" if fixed else "todo", "at": shaped["updated_at"] if fixed else None})
    return {"ok": True, "finding": shaped, "observations": observations, "life": life}


# ── a person's moves ─────────────────────────────────────────────────────────────────────────

def waive(connection: Any, finding_id: str, *, actor: str, reason: str, to: str = "waived",
          project_id: Optional[str] = None) -> dict[str, Any]:
    """Close a row by a person's word: waived or won't fix, with the reason kept on the row,
    the ledger's `finding.waived` event and the identity audit. ValueError without a reason,
    PermissionError when the actor is not a person."""
    if to not in _ledger.CLOSED_BY_PERSON:
        raise ValueError(f"a finding is waived or won't fix, not {to}")
    row = _get_row(connection, finding_id, project_id)
    if row["status"] not in _ledger.LIVE:
        raise ValueError(f"{row['key']} is {row['status']}: only an open finding is waived")
    moved = _ledger.transition(connection, row["id"], to, actor=actor, reason=reason)
    _audit(connection, row["project_id"], "finding.waived", actor=actor,
           target_type="finding", target_id=row["id"],
           details={"key": row["key"], "to": to, "severity": row.get("severity"),
                    "reason": str(reason)[:500]})
    return {"ok": True, "finding": shape_rows(connection, row["project_id"], [moved])[0]}


def reopen(connection: Any, finding_id: str, *, actor: str,
           project_id: Optional[str] = None) -> dict[str, Any]:
    """Undo a waiver: the row is open again (a live row of the same problem refuses it)."""
    row = _get_row(connection, finding_id, project_id)
    if row["status"] not in _ledger.CLOSED_BY_PERSON:
        raise ValueError(f"{row['key']} is {row['status']}: only a waived finding is re-opened")
    if not str(actor or "").startswith(("usr_", "person:")):
        raise PermissionError("only a person re-opens a finding")
    live = connection.execute(text(
        "SELECT number FROM findings WHERE project_id = :p AND lineage_root_run_id = :l "
        "AND fingerprint = :f AND status IN ('open', 'in_progress') AND id <> :i"),
        {"p": row["project_id"], "l": row["lineage_root_run_id"], "f": row["fingerprint"],
         "i": row["id"]}).scalar()
    if live is not None:
        raise ValueError(f"F-{live} already tracks this problem")
    moved = _ledger.transition(connection, row["id"], "open", actor=actor)
    _ledger._emit(connection, row["project_id"], "finding.reopened", moved,  # noqa: SLF001
                  {"by": actor, "reason": "re-opened by a person"})
    _audit(connection, row["project_id"], "finding.reopened", actor=actor,
           target_type="finding", target_id=row["id"], details={"key": row["key"]})
    return {"ok": True, "finding": shape_rows(connection, row["project_id"], [moved])[0]}


def _source_ticket(connection: Any, row: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    from . import contract as _contract

    try:
        with connection.begin_nested():
            c = _contract.latest(connection, root_run_id=str(row["lineage_root_run_id"]),
                                 project_id=str(row["project_id"]))
    except Exception:  # noqa: BLE001
        return None
    for s in (c or {}).get("sources") or []:
        if isinstance(s, Mapping) and s.get("kind") == "ticket" and s.get("ref"):
            return {"key": s.get("ref"), "url": s.get("url")}
    return None


def file_one(connection: Any, settings: Any, finding_id: str, *, actor: str,
             project_id: Optional[str] = None) -> dict[str, Any]:
    """File ONE row's ticket now, in the project's tracker (the Findings page's "File ticket").
    A person's click files whatever the project's auto-file setting says, unless acceptance
    filing is switched off. With no tracker connected the row stays a BOSS work item."""
    from ...connectors.tickets import get_ticket_adapter
    from .. import ticket_sync
    from . import filing as _filing
    from . import policy as _policy

    row = _get_row(connection, finding_id, project_id)
    pid = str(row["project_id"])
    if row["status"] not in _ledger.LIVE:
        raise ValueError(f"{row['key']} is {row['status']}: only an open finding is filed")
    work_item_id = _filing._ensure_work_item(connection, row)  # noqa: SLF001
    pol = _policy.for_run(connection, pid, settings=settings)
    if pol.file == "off":
        return {"ok": True, "mode": "disabled", "work_item_id": work_item_id,
                "said": "Acceptance filing is switched off for this project."}
    local = {"ok": True, "mode": "boss_work_items_only", "work_item_id": work_item_id,
             "said": f"No ticket system is connected: {row['key']} is tracked as a BOSS work item."}
    provider_row = _filing._default_provider_row(connection, pid)  # noqa: SLF001
    if provider_row is None:
        return local
    existing = _filing._binding_for_work_item(  # noqa: SLF001
        connection, pid, work_item_id, str(provider_row["id"]))
    if existing and existing.get("external_key"):
        tk = {"provider": provider_row["provider_key"], "key": existing["external_key"],
              "url": existing.get("external_url"), "state": existing.get("external_state")}
        return {"ok": True, "mode": "already_filed", "ticket": tk, "work_item_id": work_item_id,
                "said": f"{row['key']} is already filed as {tk['key']}."}
    conn = ticket_sync.open_connection(
        connection, pid, connection_id=str(provider_row["id"]),
        provider=str(provider_row["provider_key"]), app_settings=settings)
    if conn is None:
        return local
    ticket_sync._apply_status_map(conn)  # noqa: SLF001
    adapter = get_ticket_adapter(conn.provider)
    if not adapter.can("create"):
        return local
    source = _source_ticket(connection, row)
    sev = str(row.get("severity") or "major").lower()
    res = _filing.FilingResult(provider=conn.provider)
    created = _filing._create_external_ticket(  # noqa: SLF001
        connection, conn=conn, adapter=adapter, provider_row=provider_row, project_id=pid,
        lineage=str(row["lineage_root_run_id"]), work_item_id=work_item_id,
        key_part=row["fingerprint"], title=f"[{sev.upper()}] {row['title']}",
        body_md=_filing.ticket_body(row, pr_url=row.get("pr_url"), source_ticket=source),
        labels=["boss-acceptance", sev], source_ticket=source, res=res)
    if not created:
        why = "; ".join(str(e.get("error") or e) for e in res.errors) or "the tracker refused it"
        return {"ok": False, "mode": "failed", "work_item_id": work_item_id,
                "said": f"{row['key']} could not be filed: {why}"[:500]}
    tk = {"provider": conn.provider, "key": created["key"], "url": created.get("url"),
          "state": "todo"}
    _emit(connection, pid, "finding.filed", actor, "finding", row["id"],
          {"finding_key": row["key"], "provider": conn.provider, "ticket_key": created["key"],
           "ticket_url": created.get("url"), "by": actor})
    _audit(connection, pid, "finding.filed", actor=actor, target_type="finding",
           target_id=row["id"], details={"key": row["key"], "ticket": created["key"]})
    return {"ok": True, "mode": "filed", "ticket": tk, "work_item_id": work_item_id,
            "said": f"Filed {row['key']} as {created['key']}."}


def file_open(connection: Any, settings: Any, project_id: str, *, actor: str,
              pr: Optional[str] = None, lineage: Optional[str] = None) -> dict[str, Any]:
    """File every open gap that has no ticket yet ("File N open gaps"), lineage by lineage,
    through the same filing pass a check runs (severity routing, minor batching, the cap)."""
    from . import filing as _filing
    from . import policy as _policy

    lineages = [str(r[0]) for r in connection.execute(text(
        "SELECT DISTINCT lineage_root_run_id FROM findings WHERE project_id = :p "
        "AND status IN ('open', 'in_progress') "
        "AND (CAST(:pr AS TEXT) IS NULL OR pr_url = :pr) "
        "AND (CAST(:lin AS TEXT) IS NULL OR lineage_root_run_id = :lin)"),
        {"p": project_id, "pr": pr, "lin": lineage}).all()]
    base = _policy.for_run(connection, project_id, settings=settings)
    if base.file == "off":
        return {"ok": True, "filed": 0, "mode": "disabled", "results": [],
                "said": "Acceptance filing is switched off for this project."}
    pol = _policy.AcceptancePolicy.from_mapping({**base.to_dict(), "file": "on"},
                                                profile=base.profile)
    results, filed, modes = [], 0, []
    for lin in lineages:
        res = _filing.file_and_sync(connection, settings, project_id=project_id, lineage=lin,
                                    policy=pol, pr_url=pr)
        n = len(res.filed) + len(res.batched_minors) + (1 if res.digest_ticket else 0)
        filed += len(res.filed)
        modes.append(res.mode)
        results.append({"lineage": lin, "mode": res.mode, "filed": res.filed,
                        "batched_minors": res.batched_minors, "digest_ticket": res.digest_ticket,
                        "errors": res.errors, "count": n})
    mode = "synced" if "synced" in modes else (modes[0] if modes else "nothing_to_file")
    if filed:
        _audit(connection, project_id, "finding.filed", actor=actor, target_type="project",
               target_id=project_id, details={"filed": filed, "lineages": len(lineages)})
    said = (f"Filed {filed} ticket{'s' if filed != 1 else ''}." if mode == "synced"
            else "No ticket system is connected: open gaps are tracked as BOSS work items."
            if mode == "boss_work_items_only" else "Nothing to file.")
    return {"ok": True, "filed": filed, "mode": mode, "results": results, "said": said}


def recheck(connection: Any, settings: Any, workflow_run_id: str, *, actor: str,
            project_id: Optional[str] = None) -> dict[str, Any]:
    """"Check again": a fresh acceptance check of the run's lineage at its current head, as a
    job (no step waits on it; the run's report refreshes when it lands). Idempotent: a check
    already queued or running for the lineage is returned instead of a second one."""
    from .. import jobs as _jobs
    from . import contract as _contract
    from . import policy as _policy

    latest = connection.execute(text(
        "SELECT * FROM acceptance_checks WHERE workflow_run_id = :w "
        "AND (CAST(:p AS TEXT) IS NULL OR project_id = :p) "
        "ORDER BY created_at DESC, id DESC LIMIT 1"), {"w": workflow_run_id, "p": project_id}
    ).mappings().first()
    if latest is None:
        raise LookupError(f"run {workflow_run_id} has no acceptance check to repeat")
    pid, lineage = str(latest["project_id"]), str(latest["lineage_root_run_id"])
    live = connection.execute(text(
        "SELECT id FROM acceptance_checks WHERE project_id = :p AND lineage_root_run_id = :l "
        "AND status IN ('queued', 'running') ORDER BY created_at DESC LIMIT 1"),
        {"p": pid, "l": lineage}).scalar()
    if live:
        return {"ok": True, "acceptance_check_id": str(live), "existing": True}
    run_id = latest["code_task_run_id"]
    head_sha, pr_url = latest["head_sha"], latest["pr_url"]
    if run_id:
        cur = connection.execute(text(
            "SELECT state->>'head_sha' AS sha, pull_request_url FROM code_task_runs WHERE id = :r"),
            {"r": run_id}).mappings().first()
        if cur:
            head_sha = cur["sha"] or head_sha
            pr_url = cur["pull_request_url"] or pr_url
    pol = _policy.for_run(connection, pid, settings=settings)
    contract_row = _contract.latest(connection, root_run_id=lineage, project_id=pid)
    pending = _checks.create_pending(
        connection, project_id=pid, lineage_root_run_id=lineage, layer="step",
        mode=str(latest["mode"] or "exercise"), contract_id=(contract_row or {}).get("id"),
        code_task_run_id=run_id, workflow_run_id=workflow_run_id, step_id=None,
        head_sha=head_sha, pr_url=pr_url,
        budget={"limit_usd": pol.usd, "limit_minutes": pol.minutes})
    acc_id = str(pending["id"])
    _jobs.enqueue_job(connection, pid, "acceptance.check", {
        "acceptance_check_id": acc_id, "project_id": pid, "run_id": run_id,
        "lineage_root_run_id": lineage, "workflow_run_id": workflow_run_id, "step_id": None,
        "mode": str(latest["mode"] or "exercise"), "deployed_url": None, "deployment_id": None,
        "preview_url": None, "profile": pol.profile, "policy": pol.to_dict(),
        "pr_url": pr_url, "head_sha": head_sha, "requested_by": actor,
    })
    _emit(connection, pid, "acceptance.recheck_requested", actor, "acceptance_check", acc_id,
          {"workflow_run_id": workflow_run_id, "lineage_root_run_id": lineage, "by": actor})
    return {"ok": True, "acceptance_check_id": acc_id, "existing": False}


def is_acceptance_decision(recommendation: Any) -> bool:
    rec = recommendation
    if isinstance(rec, str):
        try:
            rec = json.loads(rec)
        except ValueError:
            rec = {}
    if not isinstance(rec, Mapping):
        return False
    opts = rec.get("decision_options") if isinstance(rec.get("decision_options"), Mapping) else {}
    return rec.get("capability") == "acceptance" or str(opts.get("kind") or "").startswith(
        "acceptance_")


def send_back(connection: Any, decision_id: str, *, actor: str,
              project_id: Optional[str] = None, ctx: Any = None) -> dict[str, Any]:
    """"Send back" on a not-accepted card: the lineage's open ledger rows go to a follow-up
    build, the acceptance step waits on it and re-checks when it lands, and the card is
    answered (resolved, by this person). SendBackRefused when it cannot be sent now."""
    from .. import workflow_capability_runner as _runner

    dec = connection.execute(text(
        "SELECT id, project_id, status, recommendation FROM decisions WHERE id = :d "
        "AND (CAST(:p AS TEXT) IS NULL OR project_id = :p) FOR UPDATE"),
        {"d": decision_id, "p": project_id}).mappings().first()
    if dec is None:
        raise LookupError(f"no decision {decision_id}")
    if not is_acceptance_decision(dec["recommendation"]):
        raise SendBackRefused("this decision is not an acceptance check's")
    if dec["status"] not in ("pending", "delegated"):
        raise SendBackRefused(f"this decision is already {dec['status']}")
    step = connection.execute(text(
        "SELECT id, step_id, workflow_run_id, output FROM workflow_step_runs "
        "WHERE decision_id = :d AND status = 'waiting' ORDER BY iteration DESC LIMIT 1"),
        {"d": decision_id}).mappings().first()
    if step is None:
        raise SendBackRefused("the acceptance step is no longer waiting on this decision")
    out = _checks._j(step["output"], {})  # noqa: SLF001
    # The card itself names its check and build when the step's output does not (a step parked
    # before it recorded them): the same check the person was shown.
    rec = _checks._j(dec["recommendation"], {})  # noqa: SLF001
    card = rec.get("acceptance") if isinstance(rec.get("acceptance"), dict) else {}
    check = _checks.get(connection, str(out.get("acceptance_check_id") or card.get("check_id") or "")) or {}
    code_task_run_id = (check.get("code_task_run_id") or out.get("code_task_run_id")
                        or rec.get("code_task_run_id"))
    lineage = str(check.get("lineage_root_run_id") or out.get("lineage_root_run_id") or "")
    if not lineage and code_task_run_id:
        lineage = str((_ledger.lineage_of(connection, str(code_task_run_id)) or {}).get(
            "lineage") or code_task_run_id)
    pid = str(dec["project_id"])
    followup = _runner.send_acceptance_back(
        connection, ctx, project_id=pid, run_id=str(step["workflow_run_id"]),
        step_run_id=str(step["id"]), step_id=str(step["step_id"]), lineage=lineage,
        code_task_run_id=code_task_run_id,
        auto_rounds_done=int(out.get("auto_rounds_done") or 0),
        note="Sent back by a person: follow-up {followup} started")
    if not followup:
        raise SendBackRefused("no open finding is left to send back")
    connection.execute(text("UPDATE workflow_step_runs SET decision_id = NULL, updated_at = now() "
                            "WHERE id = :i"), {"i": step["id"]})
    note = f"Sent back: follow-up {followup} fixes the open findings, then BOSS checks again."
    connection.execute(text(
        "UPDATE decisions SET status = 'resolved', revision_requested_by = :a, "
        "revision_requested_at = now(), resolution_note = :n, updated_at = now() "
        "WHERE id = :d AND status IN ('pending', 'delegated')"),
        {"a": actor, "n": note, "d": decision_id})
    _emit(connection, pid, "acceptance.sent_back", actor, "decision", decision_id,
          {"followup_run_id": followup, "workflow_run_id": step["workflow_run_id"],
           "step_id": step["step_id"], "lineage_root_run_id": lineage, "by": actor})
    _audit(connection, pid, "acceptance.sent_back", actor=actor, target_type="decision",
           target_id=decision_id, details={"followup_run_id": followup})
    return {"ok": True, "decision_id": decision_id, "followup_run_id": followup,
            "workflow_run_id": step["workflow_run_id"], "said": note}


__all__ = [
    "FINDER_WORDS", "STATUS_GROUPS", "SendBackRefused", "agent_name", "check_detail",
    "file_one", "file_open", "finding_detail", "finder_of", "is_acceptance_decision",
    "list_findings", "recheck", "reopen", "run_view", "send_back", "shape_rows", "waive",
]
