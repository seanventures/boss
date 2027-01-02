"""A PULL REQUEST IS MERGED ONLY WHEN IT WAS MERGED.

THE CASE (HelpDesk AI recording run, 2026-10-16). The Factory said "#229 merged" while GitHub
still had PR #229 open. The merge question had been APPROVED, and the approval recorded
`blocked_manual_merge_required` (decisions._create_merge_gate_block: BOSS does not merge in
this setup, a person merges in GitHub). Every reader took the decision's `approved` status for
"merged" — the Factory's build state, its PR chip, its app rows and the scorecards — and the
deploy step after it shipped the pull request's head with nothing saying it was unmerged.

THE RULE. Merged comes from a real merge and nothing else:
  * a merge sha BOSS recorded — its own merge job (software_factory.merge_pull_request writes a
    `merge_result` artifact and the run's `finalize_ctx.merge`), or
  * GitHub's own state, observed (`observe`) and recorded on the run the same way.
An approval with no merge behind it is `merge_pending` ("approved, not merged"); a manual merge
the gate asked for is said as such (`manual_merge_pending`).
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import text

log = logging.getLogger(__name__)

#: Where a run's merge is recorded: finalize_ctx.merge = {"sha", "at", "source"}.
RECORD_KEY = "merge"
MERGED = "merged"
CLOSED = "closed"
OPEN = "open"
#: The merge was approved, and nothing has merged it yet.
MERGE_PENDING = "merge_pending"
#: The decision's statuses that mean "a person said yes", which is not a merge.
_APPROVED = frozenset({"approved", "executed", "merged"})
_CLOSED = frozenset({"rejected", "cancelled"})
MANUAL_GATE_STATUS = "blocked_manual_merge_required"


def _json(value: Any) -> Any:
    if isinstance(value, str):
        import json

        try:
            return json.loads(value)
        except ValueError:
            return {}
    return value


def recorded_sha(run: Optional[Mapping[str, Any]],
                 decision: Optional[Mapping[str, Any]] = None) -> str:
    """The merge sha on record for this build, or "" — the run's own record first, then the
    one BOSS's merge job left on the decision (`merged_sha`, from `merged_shas`)."""
    fctx = _json((run or {}).get("finalize_ctx")) or {}
    merge = fctx.get(RECORD_KEY) if isinstance(fctx, Mapping) else None
    if isinstance(merge, Mapping) and str(merge.get("sha") or "").strip():
        return str(merge["sha"]).strip()
    return str((decision or {}).get("merged_sha") or "").strip()


def state(run: Optional[Mapping[str, Any]],
          decision: Optional[Mapping[str, Any]] = None) -> Optional[str]:
    """merged | closed | merge_pending | open — None for a build with no pull request."""
    if not run or not (run.get("pull_request_number") or run.get("pull_request_url")):
        return None
    if recorded_sha(run, decision):
        return MERGED
    status = str((decision or {}).get("status") or "")
    if status in _CLOSED:
        return CLOSED
    if status in _APPROVED:
        return MERGE_PENDING
    return OPEN


def merged_shas(connection: Any, project_id: str,
                decision_ids: Iterable[str]) -> dict[str, str]:
    """{decision id: merged sha} for the merges BOSS's merge job performed (its `merge_result`
    artifacts) — one query for any number of decisions."""
    ids = sorted({str(d) for d in decision_ids if d})
    if not ids:
        return {}
    try:
        with connection.begin_nested():
            rows = connection.execute(
                text("SELECT content->>'decision_id' AS d, content->>'merged_sha' AS sha "
                     "FROM artifacts WHERE project_id = :p AND artifact_type = 'merge_result' "
                     "AND content->>'decision_id' = ANY(:ids) "
                     "AND COALESCE(content->>'merged', 'true') <> 'false' "
                     "AND COALESCE(content->>'merged_sha', '') <> ''"),
                {"p": project_id, "ids": ids}).mappings().all()
    except Exception:  # noqa: BLE001 — unread, nothing is claimed merged
        return {}
    return {str(r["d"]): str(r["sha"]) for r in rows}


def merged_shas_by_project(connection: Any, asked: dict[str, Iterable[str]]
                           ) -> dict[str, dict[str, str]]:
    """`merged_shas` for many projects in ONE query: {project id: {decision id: merged sha}}.
    A decision counts only under the project it was asked for, as `merged_shas` scopes it."""
    want = {str(p): {str(d) for d in ds if d} for p, ds in asked.items()}
    want = {p: ds for p, ds in want.items() if ds}
    out: dict[str, dict[str, str]] = {p: {} for p in asked}
    if not want:
        return out
    try:
        with connection.begin_nested():
            rows = connection.execute(
                text("SELECT project_id AS p, content->>'decision_id' AS d, "
                     "content->>'merged_sha' AS sha "
                     "FROM artifacts WHERE project_id = ANY(:ps) AND artifact_type = 'merge_result' "
                     "AND content->>'decision_id' = ANY(:ids) "
                     "AND COALESCE(content->>'merged', 'true') <> 'false' "
                     "AND COALESCE(content->>'merged_sha', '') <> ''"),
                {"ps": sorted(want), "ids": sorted({d for ds in want.values() for d in ds})}
            ).mappings().all()
    except Exception:  # noqa: BLE001 — unread, nothing is claimed merged
        return out
    for r in rows:
        p, d = str(r["p"]), str(r["d"])
        if d in want.get(p, ()):
            out.setdefault(p, {})[d] = str(r["sha"])
    return out


def manual_merge_pending(connection: Any, project_id: str, decision_id: Optional[str]) -> bool:
    """Whether the approval of this merge question asked a person to merge by hand."""
    if not decision_id:
        return False
    try:
        with connection.begin_nested():
            return bool(connection.execute(
                text("SELECT 1 FROM artifacts WHERE project_id = :p AND "
                     "artifact_type = 'merge_gate' AND content->>'approved_review_decision_id' "
                     "= :d AND content->>'status' = :s LIMIT 1"),
                {"p": project_id, "d": decision_id, "s": MANUAL_GATE_STATUS}).scalar())
    except Exception:  # noqa: BLE001
        return False


def record(connection: Any, run_id: str, sha: str, *, source: str) -> None:
    """Write a REAL merge onto the build: its sha, when, and who saw it (boss | github)."""
    if not run_id or not sha:
        return
    import json

    from .core import now_utc

    connection.execute(
        text("UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) || "
             "jsonb_build_object(CAST(:k AS TEXT), CAST(:m AS JSONB)), updated_at = now() "
             "WHERE id = :i"),
        {"i": run_id, "k": RECORD_KEY,
         "m": json.dumps({"sha": sha, "at": now_utc().isoformat(), "source": source})})
    # A merged pull request answers its own merge question, and any question its failed
    # effects raised (cleared_causes): withdrawn, with an event, never left in Needs you.
    from .cleared_causes import on_pull_request_settled

    on_pull_request_settled(connection, run_id, MERGED)
    # A REGULATORY REMEDIATION'S MERGE IS ITS EVIDENCE: the change, its tests and its approval
    # are recorded against the obligation the build remediates (reg_change.evidence). Every
    # other build is untouched, and a failure here never un-records the merge (sync retries).
    try:
        with connection.begin_nested():
            from .reg_change.evidence import on_merge_recorded

            on_merge_recorded(connection, run_id, sha)
    except Exception:  # noqa: BLE001 — a merge is recorded whatever the evidence write does
        log.warning("reg_change evidence for %s not recorded; sync records it later", run_id)
    # The dossier is re-read on every merge (screen 06): the repository's index is due now.
    try:
        with connection.begin_nested():
            from .knowledge.repo_index import mark_merged

            row = connection.execute(text(
                "SELECT project_id, finalize_ctx->>'repository' AS repo FROM code_task_runs "
                "WHERE id = :i"), {"i": run_id}).mappings().first()
            if row:
                mark_merged(connection, str(row["project_id"]), repo=row["repo"] or None)
    except Exception:  # noqa: BLE001 — a merge is recorded whatever the index does
        pass


def record_for_pull_request(connection: Any, project_id: str, pull_request_url: str, sha: str,
                            *, source: str, merged_head_sha: Optional[str] = None,
                            decision_id: Optional[str] = None) -> None:
    """Write a real merge onto EVERY build attempt that carries this pull request (a lineage's
    attempts share one PR, and the branch names only the root)."""
    if not pull_request_url or not sha:
        return
    rows = connection.execute(
        text("SELECT id, pull_request_url, finalize_ctx, decision_id FROM code_task_runs "
             "WHERE project_id = :p AND pull_request_url = :u"),
        {"p": project_id, "u": pull_request_url}).mappings().all()
    merge = {"merged_sha": sha, "merged_head_sha": merged_head_sha or "",
             "decision_id": decision_id or "", "pull_request_url": pull_request_url}
    for row in rows:
        # Only an attempt whose commits the merge holds (`covers`): a follow-up already on the
        # branch with later commits is not merged by it.
        if (merged_head_sha or decision_id) and not covers(dict(row), merge):
            continue
        record(connection, str(row["id"]), sha, source=source)


#: A pull request merged BEFORE this build's commits were on it: a follow-up on the same branch
#: and pull request, spawned after the merge. Its commits are not in the merge; it is not merged.
MERGED_BEFORE = "merged_before_its_commits"


def _head_of_build(run: Mapping[str, Any]) -> str:
    fctx = _json(run.get("finalize_ctx")) or {}
    return str((fctx.get("final_head_sha") if isinstance(fctx, Mapping) else "") or "").strip()


def _contains(pull_request_url: str, older: str, newer: str) -> bool:
    """`older` is `newer` or an ancestor of it, where BOSS can read the repository's history
    (a repository on this machine). Elsewhere only equality is known."""
    if not older or not newer:
        return False
    if older == newer or newer.startswith(older) or older.startswith(newer):
        return True
    try:
        from . import local_repo
        from .ci_gate import parse_pr_url

        repo = (parse_pr_url(pull_request_url) or (None, None))[0]
        if not repo or "/" not in repo:
            return False
        owner, name = repo.split("/", 1)
        if not local_repo.is_local_owner(owner) or not local_repo.exists(owner, name):
            return False
        return local_repo.is_ancestor(local_repo.bare_path(owner, name), older, newer)
    except Exception:  # noqa: BLE001 — unknown history: not contained
        return False


def covers(run: Mapping[str, Any], merge: Mapping[str, Any]) -> bool:
    """Does this merge hold THIS build's work? Its recorded head (`finalize_ctx.final_head_sha`)
    is the merged commit, the merged branch head, or an ancestor of either — or the merge was
    of this build's own merge card. Review of PR #443: a
    follow-up committed on the same branch and pull request after the merge was read "Merged"
    by URL alone."""
    # ITS OWN MERGE CARD, merged: the card was raised for this build's head (a squash or a
    # restack rewrites the commits, so ancestry alone would miss it).
    own = str(run.get("decision_id") or "")
    if own and own == str(merge.get("decision_id") or ""):
        return True
    head = _head_of_build(run)
    url = str(run.get("pull_request_url") or merge.get("pull_request_url") or "")
    return bool(head) and any(_contains(url, head, str(merge.get(k) or "").strip())
                              for k in ("merged_head_sha", "merged_sha"))


def merged_on_record(connection: Any, project_id: str, run_id: str) -> str:
    """THE ONE "IS IT MERGED ON RECORD" (video 2, laptop run 5, 2026-12-03): the build's own
    merge record, else a merge BOSS's merge job made of its pull request (a `merge_result`
    artifact) THAT HOLDS THIS BUILD'S COMMITS (`covers`) — which is then written onto the build.

    Change #35 was merged by BOSS (`merge_result` ecfff6e, 04:32:27) while its build was still
    finishing; the merge job's write of the build's own record did not land, and the merge step
    read only that record — "approved but not merged yet" for twenty minutes. "" when not
    merged (or merged before this build's commits)."""
    if not run_id:
        return ""
    try:
        with connection.begin_nested():
            run = connection.execute(
                text("SELECT pull_request_url, finalize_ctx, decision_id FROM code_task_runs "
                     "WHERE id = :i"), {"i": run_id}).mappings().first()
    except Exception:  # noqa: BLE001 — unread: nothing is claimed merged
        return ""
    if not run:
        return ""
    sha = recorded_sha(dict(run))
    if sha or not run["pull_request_url"]:
        return sha
    try:
        with connection.begin_nested():
            merges = connection.execute(
                text("SELECT content FROM artifacts WHERE project_id = :p "
                     "AND artifact_type = 'merge_result' "
                     "AND content->>'pull_request_url' = :u "
                     "AND COALESCE(content->>'merged', 'true') <> 'false' "
                     "AND COALESCE(content->>'merged_sha', '') <> '' "
                     "ORDER BY created_at DESC LIMIT 10"),
                {"p": project_id, "u": str(run["pull_request_url"])}).scalars().all()
    except Exception:  # noqa: BLE001
        return ""
    for merge in merges:
        merge = _json(merge) or {}
        if isinstance(merge, Mapping) and covers(dict(run), merge):
            sha = str(merge.get("merged_sha") or "")
            break
    if sha:
        try:
            with connection.begin_nested():
                record(connection, run_id, sha, source="boss")
        except Exception:  # noqa: BLE001 — the artifact is the record; this is a copy
            log.debug("merge record backfill failed for %s", run_id, exc_info=True)
    return sha


class AskTimedOut(Exception):
    """GitHub did not answer a page read's ask within its bound."""


def _ask_bounded(engine: Any, settings: Any, project_id: str, repo: Any, number: int,
                 seconds: float) -> dict[str, Any]:
    """One pull request read for a PAGE READ, off the request's connection and within `seconds`.

    The token lookup and the read run on a thread of their own with a connection of their own,
    so a GitHub that hangs holds neither the request's database connection nor its thread past
    the bound (the HTTP clients' own timeouts are 10 s and more). On time-out the thread is left
    to finish on its own connection; its answer is dropped and the record stands."""
    box: dict[str, Any] = {}

    def _run() -> None:
        try:
            from . import ci_gate

            with engine.begin() as own:
                reader = ci_gate.reader_for_project(own, settings, project_id, repo)
            box["pr"] = reader.pull_request(number) or {}
        except BaseException as error:  # noqa: BLE001 — handed to the caller
            box["error"] = error

    worker = threading.Thread(target=_run, name="pr-merge-ask", daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise AskTimedOut(f"GitHub did not answer within {seconds:g} s")
    if "error" in box:
        raise box["error"]
    return box["pr"]


def observe(connection: Any, settings: Any, project_id: str, run_id: str, *,
            reader: Any = None, ask_timeout: Optional[float] = None) -> dict[str, Any]:
    """This build's pull request as GitHub has it now, recorded on the run when it merged.

    Returns {"state", "number", "sha"?, "manual"?, "unread"?}: `state` is merged, closed,
    merge_pending or open; `unread` says why GitHub could not be asked (the recorded state
    stands). Never raises."""
    try:
        with connection.begin_nested():
            run = connection.execute(
                text("SELECT id, pull_request_number, pull_request_url, finalize_ctx, "
                     "decision_id, spec->>'repo' AS repo FROM code_task_runs WHERE id = :i"),
                {"i": run_id}).mappings().first()
    except Exception as error:  # noqa: BLE001
        return {"state": None, "unread": str(error)[:200]}
    if not run or not run["pull_request_number"]:
        return {"state": None}
    run = dict(run)
    decision: dict[str, Any] = {}
    if run.get("decision_id"):
        try:
            with connection.begin_nested():
                status = connection.execute(
                    text("SELECT status FROM decisions WHERE id = :d"),
                    {"d": run["decision_id"]}).scalar()
            decision = {"status": status,
                        "merged_sha": merged_shas(connection, project_id,
                                                  [run["decision_id"]]).get(
                                                      str(run["decision_id"]), "")}
        except Exception:  # noqa: BLE001
            decision = {}
    number = int(run["pull_request_number"])
    out: dict[str, Any] = {"number": number}
    on_record = merged_on_record(connection, project_id, run_id)
    if on_record:
        run["finalize_ctx"] = {**(_json(run.get("finalize_ctx")) or {}),
                               RECORD_KEY: {"sha": on_record}}
    if not recorded_sha(run, decision):
        try:
            if reader is None:
                from . import ci_gate

                repo = (ci_gate.parse_pr_url(str(run.get("pull_request_url") or "")) or
                        (None, None))[0] or run.get("repo")
                if ask_timeout is not None:
                    pr = _ask_bounded(connection.engine, settings, project_id, repo, number,
                                      ask_timeout)
                else:
                    reader = ci_gate.reader_for_project(connection, settings, project_id, repo)
                    pr = reader.pull_request(number) or {}
            else:
                pr = reader.pull_request(number) or {}
            merged_github = bool(pr.get("merged") or pr.get("merged_at"))
            if merged_github and not covers(run, {
                    "merged_sha": pr.get("merge_commit_sha"),
                    "merged_head_sha": (pr.get("head") or {}).get("sha"),
                    "pull_request_url": run.get("pull_request_url")}) and _head_of_build(run):
                # MERGED BEFORE THIS BUILD'S COMMITS (a follow-up on the same pull request):
                # its commits are not in that merge, so it is not merged.
                out["github"] = MERGED_BEFORE
            elif merged_github:
                sha = str(pr.get("merge_commit_sha") or (pr.get("head") or {}).get("sha")
                          or "merged")
                record(connection, run_id, sha, source="github")
                run["finalize_ctx"] = {**(_json(run.get("finalize_ctx")) or {}),
                                       RECORD_KEY: {"sha": sha}}
            elif str(pr.get("state") or "") == "closed":
                out["github"] = CLOSED
                from .cleared_causes import on_pull_request_settled

                on_pull_request_settled(connection, run_id, CLOSED)
            elif pr:
                out["github"] = OPEN
        except Exception as error:  # noqa: BLE001 — GitHub unreachable: the record stands
            out["unread"] = f"{type(error).__name__}: {error}"[:200]
    st = state(run, decision)
    if out.get("github") == CLOSED and st != MERGED:
        st = CLOSED
    if out.get("github") == MERGED_BEFORE and st != MERGED:
        st = MERGED_BEFORE
    if st != MERGED and _head_of_build(run) and _merged_before(connection, project_id, run):
        st = MERGED_BEFORE
    out["state"] = st
    sha = recorded_sha(run, decision)
    if sha:
        out["sha"] = sha
    if st == MERGE_PENDING:
        out["manual"] = manual_merge_pending(connection, project_id, run.get("decision_id"))
    return out


def _merged_before(connection: Any, project_id: str, run: Mapping[str, Any]) -> bool:
    """BOSS merged this build's pull request, but not this build's commits."""
    try:
        with connection.begin_nested():
            return bool(connection.execute(
                text("SELECT 1 FROM artifacts WHERE project_id = :p "
                     "AND artifact_type = 'merge_result' AND content->>'pull_request_url' = :u "
                     "AND COALESCE(content->>'merged', 'true') <> 'false' LIMIT 1"),
                {"p": project_id, "u": str(run.get("pull_request_url") or "")}).scalar())
    except Exception:  # noqa: BLE001
        return False


#: An open pull request is asked of GitHub at most this often from a page read. A merge that
#: was recorded is not asked again (the sha is on the run). Keyed by (project, run), for the
#: whole install (shared_state, BOSSAPP-1641): every API worker process's page reads share it.
_ASK_SECONDS = 60.0
_ASK_KEY = "pr_merge.asked:"


#: A page read asks GitHub for this long at most, then draws from the record; the runs it did not
#: reach are asked by the next read. The list read walked up to 25 pull requests one after another
#: (a token and a read each), seconds per page, holding the request's database connection.
_ASK_BUDGET_SECONDS = 2.0
#: And one ask never holds the read longer than this (observe's ask_timeout): a GitHub that
#: hangs costs the page this much, never the HTTP clients' 10 s and more.
_ASK_TIMEOUT_SECONDS = 3.0


def _claim_ask(key: tuple[str, str], now: float) -> bool:
    """Claim this run's ask BEFORE asking: concurrent reads of the same page (four console tabs,
    the server render and the client, any API process) each walked every pull request, because
    the throttle was written only after the ask came back. False when someone asked (or is
    asking) within _ASK_SECONDS. Its own short transaction, so every other read sees it at once."""
    from .. import shared_state

    try:
        # Quick: this read holds its request's connection; a claim that cannot be had within
        # QUICK_POOL_TIMEOUT_S fails open at once (asked, as with no throttle), never seconds.
        return shared_state.turn(f"{_ASK_KEY}{key[0]}:{key[1]}", _ASK_SECONDS, quick=True)
    except Exception:  # noqa: BLE001 — no claim can be written: ask, as with no throttle
        return True


def _forget_ask(key: tuple[str, str]) -> None:
    from .. import shared_state

    try:
        shared_state.forget(f"{_ASK_KEY}{key[0]}:{key[1]}")
    except Exception:  # noqa: BLE001 — it expires on its own
        pass


def notice_github_merges(connection: Any, project_id: str, *, run_id: Optional[str] = None,
                         ) -> None:
    """Record a merge GitHub already made, before a page says the pull request is still open.

    The work drawer and the build cockpit read the record. A merge done on GitHub stayed
    "Ready to merge" until a worker tick noticed it (or never, when the tick did not). Asks
    only runs whose merge sha is still empty. Without `run_id`, only a pull request whose
    merge question is still open — an unmerged one is asked at most once a minute. Never
    raises, and a host that cannot be read leaves the record as it was."""
    now = time.monotonic()
    params: dict[str, Any] = {"p": project_id}
    sql = ("SELECT c.id FROM code_task_runs c "
           "WHERE c.project_id = :p AND c.pull_request_number IS NOT NULL "
           "AND COALESCE(c.finalize_ctx->'merge'->>'sha', '') = '' ")
    if run_id:
        sql += "AND c.id = :i "
        params["i"] = run_id
    else:
        sql += ("AND EXISTS (SELECT 1 FROM decisions d WHERE d.id = c.decision_id "
                "AND d.status IN ('pending', 'delegated')) ")
    sql += "ORDER BY c.updated_at DESC NULLS LAST LIMIT 25"
    try:
        ids = [str(i) for i in connection.execute(text(sql), params).scalars().all()]
    except Exception:  # noqa: BLE001 — the page still draws from the record
        log.debug("pr_merge_notice_unread", exc_info=True)
        return
    settings = None
    for rid in ids:
        if time.monotonic() - now >= _ASK_BUDGET_SECONDS:
            break                       # the rest are asked by the next read
        key = (str(project_id), rid)
        if not _claim_ask(key, now):
            continue
        if settings is None:
            try:
                from ..config import get_settings

                settings = get_settings()
            except Exception:  # noqa: BLE001
                log.debug("pr_merge_notice_no_settings", exc_info=True)
                return
        try:
            out = observe(connection, settings, project_id, rid,
                          ask_timeout=_ASK_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 — claimed: asked again in _ASK_SECONDS
            log.debug("pr_merge_notice_failed", exc_info=True)
            continue
        # A sha written here lives in this transaction. Keep the claim only for the asks that
        # found nothing, so a rolled-back merge is asked again and an open pull request is not
        # asked on every poll.
        if out.get("sha"):
            _forget_ask(key)


def sentence(observed: Mapping[str, Any]) -> str:
    """What the deploy step says about the merge, plainly, when it is not merged; "" if it is."""
    n = observed.get("number")
    pr = f"PR #{n}" if n else "The pull request"
    st = observed.get("state")
    if st == MERGED or st is None:
        return ""
    if st == MERGE_PENDING and observed.get("manual"):
        why = ("its merge was approved, but BOSS does not merge here: a MANUAL MERGE IS "
               "PENDING in GitHub")
    elif st == MERGE_PENDING:
        why = "its merge was approved and has not happened yet"
    elif st == CLOSED:
        why = "it was closed without merging"
    elif st == MERGED_BEFORE:
        why = "it was merged before this build's commits, which are not in that merge"
    else:
        why = "it is still open"
    unread = " (GitHub could not be read just now; this is BOSS's record)" \
        if observed.get("unread") else ""
    return (f"{pr} is NOT merged — {why}{unread}. This deploys the pull request's head, "
            "not the merged default branch.")


__all__ = ["CLOSED", "MERGED", "MERGED_BEFORE", "MERGE_PENDING", "OPEN", "RECORD_KEY", "covers",
           "manual_merge_pending", "merged_on_record", "merged_shas", "observe", "record", "record_for_pull_request", "recorded_sha", "sentence", "state"]
