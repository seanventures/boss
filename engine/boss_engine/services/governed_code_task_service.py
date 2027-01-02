"""Governed coding pipeline — the runtime that executes a code task through
role-separated stages instead of a single agent.

    reserve budget
      -> provision ONE sandbox (clone the repo)
      -> STAGE: qa authors tests        (isolated agent invocation; tests only, no impl)
      -> STAGE: SE implements           (isolated agent invocation; impl only, tests are frozen)
      -> BOSS re-runs the tests          (authoritative pass/fail)
      -> STAGE: adversarial review       (isolated agent invocation; fresh context, refute-first)
      -> QualityGate                     (FAIL-CLOSED: missing evidence = fail)
      -> propose_pull_request            (only if the gate passes)        <-- reused
      -> teardown

The point is separation of judgment: the test author, the implementer, and the reviewer are
three *different* isolated agent invocations with no shared session state, and the implementer
is forbidden from editing the tests it must satisfy. The agent is resolved via the model-
agnostic CodeAgent seam (make_code_agent: claude_code | native OpenAI/Azure) — the role prompt
is the guidance, the model impersonates the role. See docs/product/GOVERNED_CODING_PIPELINE.md.
"""
from __future__ import annotations

import contextlib
import logging
import os
import time

import hashlib
import json
import re
import stat
import threading
from pathlib import Path
import tempfile
from types import SimpleNamespace
from typing import Any, Callable, Optional, Sequence

from . import build_budget as _build_budget
from . import change_risk as _change_risk
from . import lineage_cap as _lineage_cap
from . import brief_items as _brief_items
from . import stage_prompt_budget as _prompt_budget
from . import brief_tests as _brief_tests
from . import input_fidelity as _input_fidelity
from .work_hold import PauseAtCheckpoint as _PauseAtCheckpoint
from . import repair_findings
from . import parallel_build as _parallel_build
from . import pr_integrity_review
from .monitoring_guard import KEEP_MONITORING_RULE as _KEEP_MONITORING
from .review_seats import run_seats as _run_seats
from .run_terminal import on_status_written
from ..config import Settings
from ..ports import sql
from ..schemas import FileChange
from ..templates import run_env as _run_env
from . import agent_acts, baseline_verify, ci_gate, design_prompts, plane_sync, review_comments, verification_target
from . import red_first, repair_review_scope, review_input, review_panel, review_tools
from . import approved_prd_design
from . import start_profile as _start_profile
from .checks_failing import wait_for_person as _checks_failing_wait
from . import quality_bar as _quality_bar
from . import plan_coverage as _plan_coverage
from . import build_coverage as _build_coverage
from . import deploy_manifest_gate as _deploy_manifest_gate
from . import fix_rounds as _fix_rounds
from . import acceptance_gate as _acceptance_gate
from . import seat_policy as _seat_policy
from .knowledge import learning_context, learning_writeback  # learning while executing (BOSSAPP-768)
from .bakeoff import (
    fixture_for_run as bakeoff_fixture_for_run,
    stage_fixture as stage_bakeoff_fixture,
)
from .code_agent import make_code_agent
from .engine_contract import SESSION_PREFIX, capabilities_of
from .model_rate_limiter import get_rate_limiter, provider_of, is_rate_limit_error
from .code_task_service import (
    _fail,
    refused_reservation,
    _engine_ports,
    _persist_sandbox_id,
    _release,
    _transaction,
    load_code_task_run,
    WorkflowRunEnded as _WorkflowRunEnded,
)
from .core import create_blocking_decision, emit_event, make_id, record_policy_eval
from .github_app_adapter import GitHubAppAdapter
from .iac_verify import IacVerifyResult, detect_iac_files, is_iac_task, run_iac_verify_lane
from .llm_telemetry import clear_llm_context, get_llm_context, record_llm_call, set_llm_context

logger = logging.getLogger(__name__)

from .crash_frames import log_caught as _log_caught  # noqa: E402 — every caught exception keeps its traceback
from .crash_frames import record_swallowed as _record_swallowed  # noqa: E402
from .pipeline_profile_service import resolve_for_run
from .project_settings import effective_review_lanes, effective_review_rounds
from .factory_quality_loop import (
    bind_test_outcomes,
    bind_verify_log_to_jtbd,
    collect_workspace_evidence_from_root,
    merge_official_jtbd,
    quality_improve_prompt,
    quality_pass_record,
    should_run_quality_pass,
)
from .pipeline_profiles import (
    apply_budget_pressure,
    materialize_route,
    plan_gate_explanation,
    route_for_step,
)
# LocalSubprocessProvider stays importable here: the factory's default answer is
# that provider, and tests patch its acquire through this module. The PIPELINE
# never constructs it directly any more — make_governed_sandbox_provider is the
# one seam (BOSSAPP-824), and a test enforces that.
from .sandbox_provider import (
    LocalSubprocessProvider,  # noqa: F401 — tests patch acquire via this module
    MicroVMProvider,
    make_governed_sandbox_provider,
)
from .software_factory import SoftwareFactoryService, commit_change, with_deletions
from .workspace_perms import write_text as _ws_write
from .workspace_perms import (read_text_or_none as _bytes_read_text,
                              restore_files as _bytes_restore,
                              snapshot_files as _bytes_snapshot,
                              snapshot_texts as _bytes_texts)

_DEFAULT_TEST_CMD = "python3 -m unittest discover -v"



def _command_cannot_run(command: str, root: Any, cwd: Any, use_microvm: bool = False) -> bool:
    """A recorded npm command with no package.json where it ran can never have been `ok`
    (a Go app recorded `npm install && npm run build` as passing, AR-54)."""
    if use_microvm or not str(command or "").startswith("npm "):
        return False       # a micro-VM's tree is in its guest; nothing to look at here
    if any(verification_target.names_its_directory(c.strip())
           for c in str(command).split("&&")):
        return False       # `npm --prefix app …` runs where it names, not at the verify cwd
    try:
        where = Path(root) / (cwd if cwd and cwd != "." else "")
        return not (where / "package.json").is_file()
    except Exception:  # noqa: BLE001
        return False


def _resolve_use_microvm(settings, spec: dict) -> bool:
    """Substrate selection for the working stages. A per-run `spec.substrate` override wins —
    it's how the retry fallback moves a run OFF a broken micro-VM path (degraded mode) without
    a config change; else the project-level setting applies."""
    spec_substrate = str((spec or {}).get("substrate") or "").lower()
    if spec_substrate in ("local", "subprocess", "local_subprocess"):
        return False
    if spec_substrate in ("microvm", "firecracker"):
        return True
    # COMMITTED CHOICE (evidence-based): the in-container local_subprocess sandbox is the default.
    # It has actually delivered validated working apps (FitDefence); the micro-VM has not, and its
    # guest is not observable from here (no sandbox_task_id / console logs surfaced), so we can't
    # debug it. The in-container failures were caused by CONCURRENCY (>1 build) + api redeploys mid-
    # build, NOT the substrate itself. Operating rule: ONE build at a time, no deploy while a build
    # runs. Opt into the micro-VM only via an explicit governed_sandbox_provider=microvm.
    return (settings.governed_sandbox_provider or "local").lower() in ("microvm", "firecracker")


#: How long an auto-preview's app may take to answer before the preview is recorded failed.
#: The operator's Run preview button keeps the full window (a Java build's 600 s); a preview
#: nobody asked for does not hold a sandbox and a worker's attention that long.
AUTO_PREVIEW_READY_SECONDS = 180.0


def auto_preview_after_pr(engine, settings: Settings, *, project_id: str, run_id: str,
                          accumulated: Optional[list[str]] = None) -> Optional[threading.Thread]:
    """Start a browsable app's preview once its PR is recorded — in a background thread, so it
    never holds the build's job. Returns the thread (None when nothing was started).

    AUTO-PREVIEW FOR APPS. Operator: previews matter for an APP — a service can be exercised by
    its tests or a container deploy in CI/CD instead. A browsable app whose PR just opened should
    already be running when the operator looks at it, rather than requiring a click and a
    ~1 minute build first.

    The distinction is made from what the run BUILT, not from the task's wording: only a build
    whose files include something a browser opens (.html/.jsx/.tsx/.vue/.svelte) is previewed.

    A PREVIEW NEVER HOLDS THE BUILD. This ran inline on the code.task job: crun_16c5e245 was
    written `completed` at 19:31:42 and its job stayed "running" until 19:41:48 while the
    preview polled an app answering 404 at `/` — the build's settle, its follow-up task and,
    behind its worker slot, other work all waited for a page nobody had asked for. The preview
    now runs on its own thread, bounded by AUTO_PREVIEW_READY_SECONDS; its outcome, failure
    included, is recorded (app_previews row, app_preview.failed, code_task.auto_preview) and
    nothing about the build waits for it.
    """
    if not getattr(settings, "auto_preview_apps", True):
        return None
    from . import build_host as _build_host

    if _build_host.in_child():
        # A BUILD HOST ENDS WITH ITS BUILD (build_host, Phase 0b-A): a preview started on its
        # thread died with it, and one in the build runner's container is not where the preview
        # origin serves from. The control plane starts it once the build answers
        # (start_handed_off_preview, called by the step endpoint).
        try:
            with _transaction(engine) as c:
                c.execute(sql(
                    "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb)"
                    " || jsonb_build_object('auto_preview_handoff', CAST(:a AS jsonb)) "
                    "WHERE id = :id"),
                    {"a": json.dumps({"accumulated": list(accumulated or [])}), "id": run_id})
        except Exception as exc:  # noqa: BLE001 — never let a preview affect the PR
            _log_caught(logger)
            _record_auto_preview_failure(engine, project_id, run_id, exc)
        return None
    try:
        # Ask the SAME source the preview resolver uses, not a different one. This first read
        # `accumulated`, which on the local substrate holds only what _checkpoint pushed — test
        # files — so a stock trading app with web-stock/index.html was classified a service and
        # never previewed. Its state.impl_files had the html all along.
        from .preview_service import lineage_impl_files as _lineage_files
        try:
            with _transaction(engine) as _c:
                _row = _c.execute(sql(
                    "SELECT state, finalize_ctx, id FROM code_task_runs WHERE id=:i"),
                    {"i": run_id}).mappings().first()
            _built = _lineage_files(engine, dict(_row)) if _row else []
        except Exception:  # noqa: BLE001
            _log_caught(logger)
            _built = []
        if not _built:
            _built = [pth for pth in (accumulated or []) if not _is_test_path(pth)]
        from .preview_service import builds_a_browsable_app as _browsable

        if not _browsable(_built):
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.auto_preview_skipped", "boss",
                           "code_task_run", run_id,
                           {"why": "service/library build — no browsable entrypoint; "
                                   "exercise it via tests or a container deploy in CI/CD"})
            return None
    except Exception as exc:  # noqa: BLE001 — never let a preview affect the PR
        _log_caught(logger)
        _record_auto_preview_failure(engine, project_id, run_id, exc)
        return None

    def _preview() -> None:
        try:
            from . import heavy_slot as _heavy_slot
            from .preview_service import start_preview_for_run

            # Installing and starting the app works the machine: under the build's heavy slot
            # while the build is still tracked here (a no-op once it has ended).
            with _heavy_slot.heavy(run_id):
                _pv = start_preview_for_run(engine, settings, run_id, ttl_minutes=120,
                                            ready_timeout=AUTO_PREVIEW_READY_SECONDS)
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.auto_preview", "boss", "code_task_run",
                           run_id, {"status": _pv.get("status"), "url": _pv.get("url"),
                                    "preview_id": _pv.get("id"),
                                    **({"error": str(_pv.get("error"))[:300]}
                                       if _pv.get("error") else {})})
        except Exception as exc:  # noqa: BLE001 — a thread's exception reaches nobody else
            _log_caught(logger)
            _record_auto_preview_failure(engine, project_id, run_id, exc)

    import contextvars

    thread = threading.Thread(target=contextvars.copy_context().run, args=(_preview,),
                              name=f"boss-auto-preview-{run_id[-12:]}", daemon=True)
    thread.start()
    return thread


def start_handed_off_preview(engine, settings: Settings, run_id: str) -> Optional[threading.Thread]:
    """The auto-preview a build host handed back (auto_preview_after_pr): taken once, atomically,
    and started HERE, in the control plane's container, where previews are served."""
    with _transaction(engine) as c:
        row = c.execute(sql(
            "WITH taken AS (SELECT id, finalize_ctx->'auto_preview_handoff' AS handoff "
            "FROM code_task_runs WHERE id = :id AND finalize_ctx ? 'auto_preview_handoff' "
            "FOR UPDATE) "
            "UPDATE code_task_runs r SET finalize_ctx = r.finalize_ctx - 'auto_preview_handoff' "
            "FROM taken WHERE r.id = taken.id RETURNING r.project_id, taken.handoff"),
            {"id": run_id}).mappings().first()
    if row is None:
        return None
    handoff = row["handoff"] if isinstance(row["handoff"], dict) else {}
    return auto_preview_after_pr(engine, settings, project_id=row["project_id"], run_id=run_id,
                                 accumulated=list(handoff.get("accumulated") or []))


def _record_auto_preview_failure(engine, project_id: str, run_id: str, exc: BaseException) -> None:
    try:
        with _transaction(engine) as c:
            emit_event(c, project_id, "code_task.auto_preview_failed", "boss",
                       "code_task_run", run_id, {"error": f"{type(exc).__name__}: {exc}"[:200]})
    except Exception:  # noqa: BLE001
        _log_caught(logger)
        logger.warning("auto-preview failure not recorded for %s", run_id, exc_info=True)


def repair_tests_gap(feedback_history: Any, instructions: str, *, resumed: bool,
                     named_tests: Optional[list[str]] = None) -> str:
    """What the test author of a continuation is sent to close: the last round's fix note, the
    brief's ITERATION FEEDBACK — or, with neither, THE BRIEF ITSELF (BOSSAPP-1330). A
    checks-failing follow-up carries no iteration feedback: its findings ARE its instructions.
    The empty gap read "nothing to close" and the five tests its plan named were never written.
    A resumed run with no feedback has no gap (its work was interrupted, not judged). The tests
    the brief names are listed either way."""
    hist = feedback_history if isinstance(feedback_history, list) and feedback_history else [{}]
    last = hist[-1] if isinstance(hist[-1], dict) else {}
    text = str(instructions or "")
    gap = (last.get("fix_note")
           or (text.split("=== ITERATION FEEDBACK", 1)[-1]
               if "=== ITERATION FEEDBACK" in text else "")) or ""
    if not str(gap).strip() and not resumed:
        gap = text
    if not str(gap).strip():
        return ""
    return str(gap) + _brief_tests.brief_note(named_tests or [])


def _all_test_paths(root: Path) -> list[str]:
    """Every test file of the working tree, relative to it (never .git or dependencies)."""
    out: list[str] = []
    for p in Path(root).rglob("*"):
        rel = p.relative_to(root).as_posix()
        if (p.is_file() and "node_modules/" not in rel and not rel.startswith(".git/")
                and _is_test_path(rel)):
            out.append(rel)
    return out



def _contract_refused(output: str) -> str:
    """The build's failed test output with the runtime contract's port_refused sentence added
    when it shows a refused loopback connect (app_runtime_contract.with_refused_diagnosis)."""
    try:
        from .app_runtime_contract import with_refused_diagnosis

        return with_refused_diagnosis(output)
    except Exception:  # noqa: BLE001 — a diagnosis never fails the build
        return output

def _is_test_path(path: str) -> bool:
    # Recognize test files across languages — NOT just Python. Previously a JS/TS/Go/…
    # project's tests (e.g. foo.test.ts, foo.spec.tsx, __tests__/…) were not matched, so
    # a valid test author got "no test files" and the gate hard-failed. Match by dir
    # convention + common per-language suffixes.
    p = path.replace("\\", "/").lower()
    base = p.rsplit("/", 1)[-1]
    if any(seg in f"/{p}" for seg in ("/tests/", "/test/", "/spec/", "/__tests__/", "/e2e/")):
        return True
    if base.startswith("test_") or base.startswith("test."):
        return True
    return base.endswith((
        "_test.py", "_test.go", "_test.rs", "_test.rb", "_spec.rb",
        ".test.js", ".test.jsx", ".test.ts", ".test.tsx", ".test.mjs", ".test.cjs",
        ".spec.js", ".spec.jsx", ".spec.ts", ".spec.tsx", ".spec.mjs", ".spec.cjs",
        "test.java", "tests.java", "test.kt", "test.cs", "tests.cs",
    ))


# A test declaration across the languages BOSS builds in: python (def test_/async def test_),
# JS/TS (it(/test(/describe(), go (func TestX), java/kotlin (@Test).
_TEST_DEF_RE = re.compile(
    r"(?m)^\s*(?:async\s+)?def\s+test\w*\s*\(|"
    r"^\s*(?:it|test|describe)\s*[.(]|"
    r"^\s*func\s+Test\w*\s*\(|"
    r"^\s*@Test\b"
)


def _hash_files(root: Path, paths: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in paths:
        fp = root / p
        try:
            out[p] = hashlib.sha256(fp.read_bytes()).hexdigest()
        except OSError:
            out[p] = "<missing>"
    return out


# Markers that a check did not COMPLETE. A check that never finished produced no evidence
# about the code, so "did not finish" must never be read as "the code is bad".
# EXACT phrases the ENGINE emits when a check could not complete. These must be engine
# strings, never ordinary words: an earlier version matched loose tokens ("timeout",
# "exceeded", "degraded"), so a reviewer writing "the fetch call has no timeout" had its
# REAL finding classified as a harness fault and was never repaired — the precise defect
# class this function exists to eliminate, reproduced inside it.
_INCONCLUSIVE_PHRASES = (
    "ran out of turns before finishing",
    "partial attempt; resume to continue",
    "review check(s) exceeded",
    "could not acquire a",           # RateLimitAcquireTimeout
)


def _lifted_ceiling(previous: Optional[dict], default_ceiling: Optional[float],
                    clamp=None) -> dict:
    """`max_budget_usd` for a re-ask of a session stopped at its spend ceiling: the ceiling that
    bound it, raised (acceptance_gate.CEILING_ESCALATION) and clamped by `clamp` (the build's
    lifted_ceiling_usd: at most MAX_LIFT x the session budget, within every allowance). {} when
    the last session was not stopped by its ceiling, or the clamp leaves no lift — the re-ask
    then runs under the session's own ceiling."""
    from .acceptance_gate import CEILING_ESCALATION

    previous = previous or {}
    if previous.get("stop_reason") != "budget_cap":
        return {}
    bound = previous.get("budget_ceiling_usd") or default_ceiling
    if not bound:
        return {}
    lifted = round(float(bound) * CEILING_ESCALATION, 2)
    if clamp is not None:
        lifted = round(float(clamp(lifted)), 2)
    return {"max_budget_usd": lifted} if lifted > float(bound) else {}


def check_is_inconclusive(summary: str, verdict: Optional[str] = None) -> bool:
    """True when a check produced NO usable judgement (turn cap, timeout, crash, skip).

    Evidence of a real judgement WINS: if the check emitted structured findings, or a
    definite verdict, it ran — whatever prose it used. Only then do we look for the
    engine's own "did not finish" markers.
    """
    text = (summary or "").strip()
    if not text:
        return True
    # Structured evidence => the check genuinely ran.
    if _parse_findings(text):
        return False
    if (verdict or "").strip().lower() in {"survived", "refuted", "clean", "issues",
                                           "drift", "consistent"}:
        return False
    if verdict is not None and str(verdict).strip().lower() in {"not_run", "", "unknown"}:
        return True
    low = text.lower()
    return any(phrase in low for phrase in _INCONCLUSIVE_PHRASES)


def classify_gate_faults(
    *, failing: list[str], evidence: dict
) -> dict[str, str]:
    """Classify each failing gate as WORK (the change is wrong) or HARNESS (the check
    didn't finish). Only WORK is repairable by re-running the coding agent."""
    faults: dict[str, str] = {}
    # A REVIEW THAT NEVER SAW THE CHANGE (review_input.hollow_reason) is the check's fault, not
    # the code's: re-run the CHECK, never send the coder to fix what nobody reviewed.
    hollow = evidence.get("review_hollow") or {}
    seat_of = {"code_review_passed": "review_code", "consistent": "consistency_check",
               "security_clean": "security_check", "no_security_findings": "security_check"}
    for gate in failing:
        if gate == "written_tests_pass" and verification_target.install_environment_failure(
                evidence.get("install_failure")):
            faults[gate] = "HARNESS"
            continue
        if seat_of.get(gate) in hollow:
            faults[gate] = "HARNESS"
            continue
        if gate == "code_review_passed":
            inconclusive = check_is_inconclusive(
                evidence.get("review_summary", ""),
                evidence.get("adversarial_verdict"),
            )
        elif gate == "consistent":
            inconclusive = check_is_inconclusive(
                evidence.get("consistency_summary", ""),
                evidence.get("consistency_verdict"),
            )
        elif gate in {"security_clean", "no_security_findings"}:
            # The pipeline records `security_clean` (see gates["security_clean"] =
            # sec_verdict == "clean"). `no_security_findings` is kept so a stored
            # older name still classifies instead of falling through to WORK.
            inconclusive = check_is_inconclusive(
                evidence.get("security_summary", ""),
                evidence.get("security_verdict"),
            )
        elif gate == "acceptance_met":
            # A reviewer that answered no item said nothing about the code: re-run the check,
            # never the coder. A missing item or a missing manifest is WORK.
            inconclusive = (evidence.get("acceptance") or {}).get("verdict") == "not_run"
        elif gate == "app_serves":
            # The app did not answer is WORK. The check could not even start it (no tree to
            # copy, launcher failed) is BOSS's fault, and must not send the coder to fix it.
            # A SECRET ONLY A PERSON CAN SET (templates.run_env: needs_secret) is neither: no
            # repair round can produce it, and a coder told to "fix" it would code around it.
            if (evidence.get("app_serves") or {}).get("needs_secret"):
                faults[gate] = "PERSON"
                continue
            inconclusive = bool((evidence.get("app_serves") or {}).get("harness"))
        else:
            # Test gates are authoritative: BOSS re-runs the suite itself, so a red suite is
            # real evidence about the code, not a check that failed to finish.
            inconclusive = False
        faults[gate] = "HARNESS" if inconclusive else "WORK"
    return faults


def mark_stage_done(
    engine,
    project_id: str,
    run_id: str,
    stage: str,
    *,
    result: Optional[dict] = None,
    checkpoint: Optional[dict] = None,
    worker_id: Optional[str] = None,
) -> bool:
    """Record that a stage finished, so a resumed attempt can skip it. Never raises.

    Paired with the pipeline's _checkpoint: the checkpoint preserves the WORK, this preserves
    the KNOWLEDGE of what is already done. Without both, a retry after a provider spend-limit
    re-derives stages whose output is already sitting on the branch.

    BOSSAPP-1515: In addition to ``code_task_runs.finalize_ctx.completed_stages``, durably
    records the canonical build step in ``build_recorded_steps`` so mid-build restarts
    resume from the last finished step without repeating completed work.

    The cast is CAST(:s AS text), never `:s::text`: a SQLAlchemy text clause does not read `:s::`
    as a bind parameter, so that spelling reached Postgres as a syntax error on every build
    (test_no_text_sql_uses_a_colon_cast guards the whole engine).
    """
    from . import build_steps as _build_steps

    try:
        with _transaction(engine) as c:
            c.execute(sql(
                "UPDATE code_task_runs SET finalize_ctx="
                "COALESCE(finalize_ctx,'{}'::jsonb) || jsonb_build_object("
                "  'completed_stages', "
                "  COALESCE(finalize_ctx->'completed_stages','[]'::jsonb) || to_jsonb(CAST(:s AS text))"
                "), updated_at=now() WHERE id=:id"),
                {"s": stage, "id": run_id})
            try:
                with c.begin_nested():
                    _build_steps.record_stage_completion_idempotent(
                        c,
                        project_id=project_id,
                        run_id=run_id,
                        stage=stage,
                        result=result,
                        checkpoint=checkpoint,
                        worker_id=worker_id,
                    )
            except Exception:  # noqa: BLE001 — minimal unit-test DBs may omit build_recorded_steps
                _log_caught(logger)
        return True
    except Exception:  # noqa: BLE001 — bookkeeping must never fail a run, but a resume
        # that cannot see this marker redoes the stage, so it is never silent either.
        _record_swallowed(logger, f"mark_stage_done:{stage}", project_id=project_id,
                          run_id=run_id, transaction=lambda: _transaction(engine))
        return False


def recorded_completed_stages(engine, run_id: str) -> set[str]:
    """Return completed stage names recorded in ``build_recorded_steps`` for ``run_id`` (BOSSAPP-1515).

    Returns both canonical step names (``workspace``, ``design``, ``plan``, ``write``,
    ``test``, ``review``, ``repair``, ``pr``) and their legacy governed-stage aliases
    (``implement``, ``write_tests``) so a resumed governed build never repeats a finished step.
    """
    from . import build_steps as _build_steps

    _CANONICAL_TO_LEGACY = {
        "write": ("implement",),
        "test": ("write_tests",),
        "pr": ("open_pr",),
    }
    stages: set[str] = set()
    try:
        with engine.connect() as c:
            completed = _build_steps.load_completed_steps(c, run_id)
        for step_name in completed:
            stages.add(step_name)
            for alias in _CANONICAL_TO_LEGACY.get(step_name, ()):
                stages.add(alias)
    except Exception:  # noqa: BLE001 — table may not exist in legacy unit-test stubs
        _log_caught(logger)
    return stages


def take_pending_guidance(engine, run_id: str, stage: Optional[str] = None) -> list[dict]:
    """Pop operator guidance queued for a RUNNING task, so the next stage can honour it.

    Without this a run is fire-and-wait: the operator watches it head somewhere wrong for
    twenty minutes and the only lever is cancel-and-restart, which throws away everything
    done so far. Claude Code lets you redirect at turn 3; BOSS could not redirect at all.

    Steering is applied at STAGE BOUNDARIES, not mid-turn — the agent is a subprocess we
    cannot interrupt safely, and a stage boundary is a consistent point where the guidance
    can be folded into the next prompt. Guidance is consumed exactly once (popped under the
    same transaction that reads it) so it cannot be applied twice.
    """
    with _transaction(engine) as c:
        row = c.execute(sql("SELECT finalize_ctx FROM code_task_runs WHERE id=:id"),
                        {"id": run_id}).mappings().first()
        if not row:
            return []
        fctx = row["finalize_ctx"] or {}
        if isinstance(fctx, str):
            try:
                fctx = json.loads(fctx)
            except Exception:  # noqa: BLE001
                _log_caught(logger)
                return []
        pending = list(fctx.get("pending_guidance") or [])
        if not pending:
            return []
        if stage:
            # THE STEER IS ACKNOWLEDGED (factory spec §6.4): each item says when it was read
            # and by which stage act — so the cockpit's `Queued for next station` becomes
            # `Read by <name>` on a real transition, not a guess.
            read_by = None
            try:
                read_by = agent_acts.quietly(c, "sign a steer", agent_acts.stage_act,
                                             project_id=None, code_task_run_id=run_id,
                                             stage=stage)
            except Exception:  # noqa: BLE001 — an acknowledgement never blocks the guidance
                _log_caught(logger)
                read_by = None
            from datetime import datetime as _dt, timezone as _tz
            stamp = _dt.now(_tz.utc).isoformat()
            pending = [{**item, "applied_at": stamp, "applied_stage": stage,
                        "applied_act_id": (read_by or {}).get("act_id"),
                        "applied_role": (read_by or {}).get("role_key")} for item in pending]
            row_p = c.execute(sql("SELECT project_id FROM code_task_runs WHERE id=:id"),
                              {"id": run_id}).scalar()
            if row_p:
                # A SAVEPOINT: a failed audit write must not poison the surrounding
                # transaction (Postgres aborts the whole transaction on any error until
                # rollback), which would then fail the guidance update right below it too.
                try:
                    with c.begin_nested():
                        emit_event(c, row_p, "code_task.guidance_applied", "boss",
                                   "code_task_run", run_id,
                                   {"count": len(pending), "stage": stage,
                                    "act_id": (read_by or {}).get("act_id")})
                except Exception:  # noqa: BLE001 — the audit trail never blocks the guidance
                    _log_caught(logger)
        c.execute(sql(
            "UPDATE code_task_runs SET finalize_ctx = "
            "COALESCE(finalize_ctx,'{}'::jsonb) || jsonb_build_object("
            "  'pending_guidance', '[]'::jsonb,"
            "  'applied_guidance', COALESCE(finalize_ctx->'applied_guidance','[]'::jsonb) "
            "                      || CAST(:g AS JSONB)), updated_at=now() WHERE id=:id"),
            {"g": json.dumps(pending), "id": run_id})
        if stage:
            # THE BUILD CONVERSATION: the agent says, in the guidance's thread, that this stage
            # is applying it (build_conversation.guidance_read). Never blocks the guidance.
            try:
                from .build_conversation import guidance_read

                with c.begin_nested():
                    guidance_read(c, run_id, pending, stage)
            except Exception:  # noqa: BLE001
                _log_caught(logger)
    return pending


def report_guidance_applied(engine, run_id: str, items: list[dict], stage: str,
                            files: list[str]) -> None:
    """The pass that read operator guidance ended: say what changed in the build's conversation
    (build_conversation.guidance_applied). Never raises — bookkeeping never fails a run."""
    if not items:
        return
    try:
        from .build_conversation import guidance_applied

        with _transaction(engine) as c:
            guidance_applied(c, run_id, items, stage, files)
    except Exception:  # noqa: BLE001
        _log_caught(logger)


def carry_pending_guidance(connection, *, parent_run_id: str, child_run_id: str) -> int:
    """Move a parent's UNREAD guidance onto the child taking over its work.

    Called in the same transaction that creates a repair child / retry / follow-up. Without
    this, guidance queued on a run that then hands off its work (to a child created with
    `parent_run_id` pointing back at it) sat in the parent's `finalize_ctx.pending_guidance`
    forever — no stage of the parent runs again to read it, and no stage of the child ever
    looked at its PARENT's queue. Three steers vanished this way (KG P6a, CX, 2026-10-30/31).

    Each carried item gains ``carried_from`` so the child's own `take_pending_guidance` read
    (unchanged, still pops once) can say where it came from. The parent's queue is cleared in
    the same statement so it can never be carried twice.

    The parent's APPLIED guidance (`finalize_ctx.applied_guidance`) is copied onto the
    child's `applied_guidance` the same way — unlike `pending_guidance`, it is never cleared
    on the parent, since it is a record of what already happened there, not a queue. Without
    this, `_operator_review_block` (which reads `applied_guidance` to show reviewers what a
    steer changed) saw nothing on a repair child/retry/follow-up even though its parent run
    had steers applied to it.
    """
    row = connection.execute(
        sql("SELECT finalize_ctx FROM code_task_runs WHERE id=:id"),
        {"id": parent_run_id}).mappings().first()
    if not row:
        return 0
    fctx = row["finalize_ctx"] or {}
    if isinstance(fctx, str):
        try:
            fctx = json.loads(fctx)
        except Exception:  # noqa: BLE001
            _log_caught(logger)
            return 0
    pending = list(fctx.get("pending_guidance") or [])
    applied = list(fctx.get("applied_guidance") or [])
    if not pending and not applied:
        return 0
    carried = [{**item, "carried_from": parent_run_id} for item in pending]
    carried_applied = [{**item, "carried_from": parent_run_id} for item in applied]
    if carried or carried_applied:
        connection.execute(sql(
            "UPDATE code_task_runs SET finalize_ctx = "
            "COALESCE(finalize_ctx,'{}'::jsonb) || jsonb_build_object("
            "  'pending_guidance', "
            "  COALESCE(finalize_ctx->'pending_guidance','[]'::jsonb) || CAST(:g AS JSONB),"
            "  'applied_guidance', "
            "  COALESCE(finalize_ctx->'applied_guidance','[]'::jsonb) || CAST(:a AS JSONB)"
            "), updated_at=now() WHERE id=:id"),
            {"g": json.dumps(carried), "a": json.dumps(carried_applied), "id": child_run_id})
    if pending:
        connection.execute(sql(
            "UPDATE code_task_runs SET finalize_ctx = "
            "COALESCE(finalize_ctx,'{}'::jsonb) || jsonb_build_object("
            "  'pending_guidance', '[]'::jsonb"
            "), updated_at=now() WHERE id=:id"),
            {"id": parent_run_id})
    return len(carried)


def late_steer_response(connection, *, run_id: str, project_id: str, guidance: str,
                         actor: str) -> dict:
    """What `steer_code_task` answers once a run is past the point anything reads its queue.

    A run marks `finalize_ctx.past_last_stage_boundary: true` at its last stage boundary — the
    point `take_pending_guidance` is never called again for THIS run. Queueing a steer there is
    a silent no-op: the operator sees "ok: true" and the guidance is never read by anything
    (crun_e470d6dc, 2026-10-30). This decides, in words, what happens instead:

    - If a follow-up/retry already exists for the run (a row whose `finalize_ctx.parent_run_id`
      names it), the steer lands on THAT run's `pending_guidance` and the answer says so.
    - If none exists yet, nothing is written — queuing it would be exactly the silent no-op
      this exists to avoid — and the answer says in words that the run finished its last stage
      and names retrying it with the guidance as the fix note.
    """
    from datetime import datetime, timezone

    entry = {"text": str(guidance)[:4000], "actor": actor,
              "at": datetime.now(timezone.utc).isoformat()}
    successor = connection.execute(
        sql("SELECT id FROM code_task_runs WHERE project_id=:p "
            "AND finalize_ctx->>'parent_run_id' = :r ORDER BY created_at DESC LIMIT 1"),
        {"p": project_id, "r": run_id}).scalar()
    if successor:
        connection.execute(sql(
            "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) "
            "|| jsonb_build_object('pending_guidance', "
            "COALESCE(finalize_ctx->'pending_guidance','[]'::jsonb) || CAST(:e AS JSONB)), "
            "updated_at=now() WHERE id=:id"),
            {"e": json.dumps([entry]), "id": successor})
        return {"ok": True, "run_id": run_id, "landed_on": successor,
                "message": f"run {run_id} finished its last stage; this steer was applied "
                           f"to its follow-up {successor} instead"}
    return {"ok": False, "run_id": run_id,
            "error": f"run {run_id} has already finished its last stage, so no further stage "
                     "will ever read this guidance; retry the run and pass this as the fix "
                     "note instead of steering it"}


def should_create_followup_for_pr(gh, *, pull_request_number: int) -> tuple[bool, str]:
    """Gate an automatic "checks failing" / "deferred findings" follow-up on the PR's state.

    An operator who already merged or closed the PR by hand does not want a follow-up
    re-deriving "fix the failing checks" against work that is already in — BOSS kept spawning
    one anyway, three times in a row, on a PR the operator had merged into rel (CX PR #24,
    crun_00301249 -> crun_b82f4275 -> crun_2640c811 -> crun_03e34f7b). Called before the spawn,
    never after.

    GitHub's own `state`/`merged_at` is not enough: an operator who squash-merges a PR's
    branch into another branch LOCALLY (not through GitHub's merge button) leaves the PR
    itself sitting OPEN on GitHub forever — PR #24 above stayed open while already merged
    into `rel`. So beyond the state check, this also compares the PR's changed files' content
    at its head against the same paths on its base branch's head: if every file already reads
    the same on the base, the PR's change is already in, whatever GitHub's merge button says.
    """
    snapshot = gh.pull_request_snapshot(pull_request_number) or {}
    state = str(snapshot.get("state") or "").strip().lower()
    merged_at = snapshot.get("merged_at")
    if merged_at or state == "merged":
        return False, f"pull request #{pull_request_number} is already merged"
    if state == "closed":
        return False, f"pull request #{pull_request_number} is already closed"
    base_ref = snapshot.get("base_ref")
    head_ref = snapshot.get("head_ref")
    if base_ref and head_ref and hasattr(gh, "pull_request_files") and hasattr(gh, "read_text_file"):
        try:
            files = gh.pull_request_files(pull_request_number) or []
        except Exception:  # noqa: BLE001 — a check that cannot run must not block the follow-up
            _log_caught(logger)
            files = []
        paths = [f.get("path") or f.get("filename") for f in files
                 if (f.get("path") or f.get("filename")) and f.get("status") != "removed"]
        if paths:
            try:
                # A file the head cannot be read at proves nothing: two missing reads are
                # equal, and "already present on its base" then cancelled the follow-up of a
                # ready build (a ref the host did not decode read every head file as missing).
                def _same(path: str) -> bool:
                    head = gh.read_text_file(head_ref, path)
                    return head is not None and gh.read_text_file(base_ref, path) == head

                already_in_base = all(_same(path) for path in paths)
            except Exception:  # noqa: BLE001
                _log_caught(logger)
                already_in_base = False
            if already_in_base:
                return False, (f"pull request #{pull_request_number}'s change is already "
                                f"present on its base branch {base_ref!r}")
    return True, ""


def _guidance_block(items: list[dict]) -> str:
    if not items:
        return ""
    lines = "\n".join(f"- {i.get('text','')}".strip() for i in items if i.get("text"))
    return (
        "\n\n=== OPERATOR STEERING (issued while this task was running) ===\n"
        "A human is watching this run and has redirected it. This OVERRIDES the earlier "
        "instructions where they conflict. Apply it now, before continuing:\n"
        f"{lines}\n"
    )


def review_panel_seats(lane: str, risk_tier: int, profile: dict, *, ci_files: bool,
                       full_panel: bool = False) -> set:
    """Which review-panel seats sit for a build. Tests do not enter into it.

    EVERY BUILD IS REVIEWED, WHATEVER ITS TESTS SAY (operator, 2026-10-30). Tests decide a
    merge; review is the evidence that someone read the code, and the PR carries its
    conversation. Skipping the panel when tests still failed (most often failures the change
    did not cause) opened PRs nobody had read: KG P6a PR #25 shipped a token no endpoint ever
    checked, CX PR #24 claimed observations it never made. A profile (`panel_checks`) or the
    fix lane may narrow the panel, never below one code reviewer; above tier 1 it is the full
    panel; a CI change always gets security too."""
    from . import fix_lane_runner

    seats = set(fix_lane_runner.review_seats_for(
        lane,
        _ALL_PANEL_SEATS if risk_tier >= 2
        else ((profile or {}).get("panel_checks") or _ALL_PANEL_SEATS)))
    if ci_files:
        seats |= {"review_code", "security_check"}
    seats |= {"review_code"}
    # THE ACCEPTANCE CHECK ALWAYS SITS — a floor, like the code reviewer: on every profile
    # (a custom profile whose `panel_checks` predates it does not silently drop it) and in the
    # fix lane, where follow-ups usually run — exactly the runs whose clean result must not read
    # as "the must-haves are delivered" (acceptance_gate.py, BOSSAPP-1211).
    seats |= {_acceptance_gate.SEAT}
    if full_panel:                  # the production quality bar: every seat, whatever the profile
        seats |= set(_ALL_PANEL_SEATS)
    return seats


def config_only_seats(enabled_seats) -> set:
    """The panel of a CONFIG-ONLY change (remediation_guards.config_only): every seat but the
    ones it does not run (the consistency review). Never below the floor — the code reviewer and
    the acceptance check always sit — and security and the regression seat stay."""
    from . import remediation_guards as _rg

    return {s for s in enabled_seats if s not in _rg.CONFIG_ONLY_SKIPS} | {"review_code"}


def panel_seats(enabled_seats, review_checks, *, security, regression, consistency,
                merged=None):
    """(label, fn) for exactly the review-panel seats that are enabled, in panel order.

    The one place the panel's seat list is built, from the same `enabled_seats` that decided
    which seats were skipped, so a seat reported as skipped can never still be run.

    ``merged`` (BOSSAPP-1000) is the one-session panel: when given, it stands in for EVERY
    enabled LLM seat (review/security/consistency) — one session reads the change once and
    casts each enabled seat's verdict, with a per-seat fallback inside it for a section the
    session did not deliver. The regression seat is not a model call and keeps its own slot."""
    seats = []
    if merged is not None:
        if {"review_code", "security_check", "consistency_check"} & set(enabled_seats):
            seats.append(("panel", merged))
        if "regression" in enabled_seats:
            seats.append(("regression", regression))
        return seats
    if "review_code" in enabled_seats:
        seats += [(f"review[{i}]", c) for i, c in enumerate(review_checks)]
    if "security_check" in enabled_seats:
        seats.append(("security", security))
    if "regression" in enabled_seats:
        seats.append(("regression", regression))
    if "consistency_check" in enabled_seats:
        seats.append(("consistency", consistency))
    return seats


def _kill_stray_review_processes(*roots) -> int:
    """Terminate `claude` review subprocesses still running under the given sandbox roots.

    The review deadline previously called Future.cancel(), which is a NO-OP for an
    already-running future. The seat is a subprocess, so the only way to stop it is to
    signal the process.

    SAFETY: an earlier version matched any command line containing "claude" AND the path,
    which matched the CHECKING PROCESS ITSELF and killed it. So we now require the
    executable to be a claude binary, skip our own process tree, and require the sandbox
    path to appear as a real path component — never a loose substring.
    """
    import signal

    from .code_agent import is_protected as _is_protected_seat

    paths = [str(r).rstrip("/") for r in roots if r]
    paths = [p for p in paths if p and p not in ("/", "/tmp")]
    if not paths:
        return 0
    mine = {os.getpid(), os.getppid()}
    killed = 0
    try:
        from . import owned_process as _owned
        out = _owned.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True,
                      timeout=10).stdout
    except Exception:  # noqa: BLE001 — best effort; never sink the run
        _log_caught(logger)
        return 0
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid in mine:
            continue
        # OWNERSHIP BEATS PATTERN MATCHING.
        #
        # This reaps REVIEW seats, but a review seat and an implement agent are the same
        # binary under the same sandbox root — indistinguishable in `ps`. It killed a build
        # that was working ("claude code agent exited -9"), and the two guards above are the
        # scar tissue from the two previous times it killed the wrong thing. A process is safe
        # to kill because of who started it and why, which no command line can tell you.
        if _is_protected_seat(pid):
            continue
        cmd = parts[1]
        toks = cmd.split()
        # SOME token must be a claude EXECUTABLE (argv[0] is the interpreter when the binary
        # is a shim/wrapper, so checking argv[0] alone misses the real seat). Still far
        # stricter than "the line mentions claude", which is what killed the caller.
        if not any(os.path.basename(t) == "claude" for t in toks):
            continue
        if not any(cmd.startswith(p) or f" {p}/" in cmd or f" {p} " in cmd for p in paths):
            continue
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(pid, sig)
                killed += 1
                break
            except ProcessLookupError:
                break
            except Exception:  # noqa: BLE001
                _log_caught(logger)
                continue
    return killed


# Gates whose failure means the TEST SUITE is what needs work. Any of these and a repair must
# re-run write_tests; none of them and the suite on the branch is sound, so the repair's job is
# the code and re-authoring tests is pure cost.
_TEST_GATES = frozenset({
    "tests_strong_enough",     # the suite does not catch a one-line mutation
    "tests_written_first",     # TDD order was violated
    "coder_did_not_edit_tests",  # the coder moved the goalposts
    "written_tests_pass",      # this run's own tests fail
    "existing_tests_intact",   # pre-existing tests were weakened or deleted
    "brief_tests_written",     # a test the brief names is not in the suite (BOSSAPP-1330)
})


# Every gate the pipeline can report. Used to detect a gate name this build does not know.
_ALL_GATE_NAMES = _TEST_GATES | frozenset({
    "code_written", "code_review_passed", "security_clean", "nothing_broke", "consistent",
    "app_serves", "stayed_in_app", "deploy_manifest_valid",
})


# Errors that mean THE HARNESS died, not that the code was judged wanting: provider spend
# caps, rate limits, timeouts, infrastructure. A retry after one of these must resume, not redo.
# Deliberately EXACT phrases the engine itself writes, not loose tokens. A bare "timeout"
# matched the sentence "review found a missing timeout on the fetch call", which would have
# classified a genuine code finding as a platform death and skipped re-authoring the tests.
# Same failure as the earlier inconclusive-check bug: reviewer prose is not a status code.
_SYSTEM_FAILURE_MARKERS = (
    "spend limit",
    "usage limit",
    "rate limit exceeded",
    "quota exceeded",
    "too many requests",
    "timed out after",
    # Exact httpx / worker phrases. A bare "timeout" is NOT listed — reviewer prose
    # ("missing timeout on the fetch call") must stay a code verdict.
    "read operation timed out",
    "readtimeout",
    "lease expired",
    "budget reservation denied",
    "connection refused",
    "connection reset",
    "infrastructure error",
    "executable is not allowlisted",
    # The API process running the build went away (G18): uvicorn killed a stalled worker, the
    # API restarted or redeployed. The worker's words (runner.api_process_lost) and httpx's.
    "server disconnected without sending a response",
    "remoteprotocolerror",
    "the api process running this build went away",
)


def is_system_failure(error: Optional[str]) -> bool:
    """Did the previous attempt die from a platform problem rather than a code verdict?

    A spend-limit kill records NO failing gates, so resume logic that keys on gates falls back
    to "re-run everything" — which is exactly the waste the operator is trying to avoid. The
    code the attempt already wrote is on the branch (see _checkpoint), so the retry should keep
    it and continue, not re-author it.
    """
    low = (error or "").lower()
    return any(m in low for m in _SYSTEM_FAILURE_MARKERS)


def _repair_needs_write_tests(prior_failing_gates, *, prior_error: Optional[str] = None,
                              tests_on_branch: bool = False) -> bool:
    """Whether a repair must re-author tests, given what the parent attempt failed on.

    Unknown gates (an empty/missing list) return True — a retry with no recorded verdict gets
    the full pipeline. Skipping work is only justified by positive evidence that it is
    redundant, never by absence of evidence.
    """
    gates = [str(g) for g in (prior_failing_gates or [])]
    if not gates:
        # No verdict was reached. If the harness died AND the branch already carries a suite,
        # that suite is intact work — resume onto it instead of paying to re-author it.
        if tests_on_branch and is_system_failure(prior_error):
            return False
        return True
    # A gate name this build does not recognise gets the same treatment as no evidence. If a
    # gate is added later and nobody updates _TEST_GATES, the failure mode must be "did some
    # redundant work", never "silently skipped the stage that would have caught it".
    if any(g not in _ALL_GATE_NAMES for g in gates):
        return True
    return any(g in _TEST_GATES for g in gates)


class CodeTaskCancelled(Exception):
    """The operator cancelled this run. Raised at a stage boundary so the pipeline unwinds
    cleanly (releasing budget, retaining the sandbox) instead of running to completion on
    work nobody wants."""


class BuildBudgetStopped(CodeTaskCancelled):
    """A cap was reached while this build ran (build_budget.cap_reached). Raised at the next
    stage boundary that would spend — never mid-write — so the build unwinds like a stop: its
    work kept, its money so far settled. It ends blocked as `budget_denied` (Budget refused), in
    the cap's words; Retry continues from the kept work once the cap has room."""


def stop_build_for_budget(engine, budget, *, run_id: str, project_id: str,
                          reservation_id: Optional[str], message: str) -> dict:
    """THE END OF A BUILD THE CAPS STOPPED (BuildBudgetStopped, after its work was kept): its
    money so far settled on its reservation, and the run blocked as `budget_denied` — the state
    the console already reads as "Budget refused" (factory_view) — in the cap's words."""
    with _transaction(engine) as c:
        _release(budget, c, project_id, reservation_id, "stopped by the budget cap",
                 run_id=run_id)
        emit_event(c, project_id, "code_task.budget_stopped", "boss", "code_task_run",
                   run_id, {"message": message[:400]})
        return _fail(c, run_id, project_id, f"The budget stopped this code task: {message}",
                     status="blocked", failure_class="needs_human",
                     reason_code="budget_denied")


#: Phases that deliver finished work and spend no agent money: the budget does not stop a
#: build at them (the money is spent; refusing the pull request only throws the work away).
_DELIVERY_PHASES = frozenset({"opening_pr", "waiting_for_ci"})


# The full adversarial panel. A profile may enable a subset via `panel_checks`; `regression`
# is the only seat that is not an LLM call (it executes the test suite).
#: `acceptance_check` (acceptance_gate.py) holds the WHOLE branch against the root's must-haves and
#: the PRD's tested-and-gating list; its gate is `acceptance_met`.
_ALL_PANEL_SEATS = ("review_code", "security_check", "regression", "consistency_check",
                    "acceptance_check")

# The ONLY thing that stops an advisory profile opening a PR: there is no code to open one
# with. That is not a gate exercising judgement, it is the absence of a deliverable.
#
# `existing_tests_intact` used to sit here too, and it was wrong. RAISING a pull request is
# not a risk — it is a diff on a branch that a human reads. MERGING is the irreversible act,
# and that is where the weakened-tests verdict already blocks (_pull_request_ci_gate's
# blocked_weakened_existing_tests hard stop). Holding the PR back as well meant the operator
# got nothing to look at, which is how "22 runs, 2 PRs" happened. Findings ride ON the PR.
# A FAILING TEST IS A FACT, NOT AN OPINION. `written_tests_pass` and `nothing_broke` were outside
# this floor, so an advisory build whose own tests never passed shipped as "completed": the Notes
# Lite check (crun_3a39cd19) ran four rounds, never turned its tests green, and ended
# completed_no_pr with both gates marked advisory. A build whose tests fail is not done.
#: Named apart from _TEST_GATES (which decides when a repair re-authors tests): reusing the name
#: silently replaced that set at import and stopped weak-suite gates from re-running write_tests.
_FAIL_CLOSED_TEST_GATES = ("written_tests_pass", "nothing_broke", "coder_did_not_edit_tests")
# A MISSING MUST-HAVE IS A FACT TOO (acceptance_gate.py, BOSSAPP-1211): Northgate shipped under
# `lean` missing ~15 must-haves its reviewers had named, and its follow-up's card read "passed".
# `acceptance_met` is here so an advisory build gets its repair rounds and then a labelled
# checks-failing draft PR with a follow-up carrying the missing items — never a clean card.
_ADVISORY_HARD_FLOOR = ("code_written", "app_serves", "template_tests", "no_committed_secrets",
                        *_FAIL_CLOSED_TEST_GATES, "acceptance_met",
                        # Another app's files in the diff are a fact, not a reviewer's opinion.
                        "stayed_in_app",
                        # A manifest the deploy refuses is a fact too (deploy_manifest_gate).
                        _deploy_manifest_gate.GATE)

# Gates no autonomy setting may ship past. `app_serves` is not a reviewer's opinion: BOSS
# started the build's own run command and nothing answered HTTP. The Lead Triage Inbox build
# (crun_3e370c11) completed and opened PR #218 while its app could not start at all — an
# ImportError on its first line — and the operator found out from a preview timeout. A build
# whose app does not run is not done, so exhausting the repairs BLOCKS with the app's own
# error (and the partial PR rescue keeps the work), rather than shipping with dissent.
_NEVER_SHIP_PAST = frozenset({"app_serves", "template_tests", "no_committed_secrets", *_FAIL_CLOSED_TEST_GATES})
_TEMPLATE_GATE_SET = frozenset({"template_tests", "no_committed_secrets"})

# THE TEMPLATE HOLD (F2 §2.3, S2.1). A build that applies a template carries two mechanical
# gates (`_template_gates`): its tests ran and passed, and its diff holds no secret. Neither is a
# reviewer's opinion, so no autonomy setting ships past them (both are in _NEVER_SHIP_PAST and the
# advisory floor above), and a human waiver cannot either (factory_view.UNWAIVABLE_GATES).
#
# Blocking the PR at the end is not enough: a build pushes its work to the branch as it goes
# (stage commits, checkpoints, the repair hand-off, the partial-PR rescue), and an apply builds
# onto the app's branch, whose PR is already open — so a committed secret was on the PR minutes
# before any gate looked at it. So for such a build EVERY push waits for these gates: nothing it
# wrote reaches the remote, the branch or a PR until both have passed. A held build that fails
# keeps its result on the run (gates, evidence) but no diff with a secret in it.
TEMPLATE_GATES = ("template_tests", "no_committed_secrets")


# A FAILED ATTEMPT'S WORKSPACE IS KEPT, LOCALLY. A template build whose gates fail pushes nothing
# (the hold above), so its sandbox — every file the test author and the implementer wrote — was
# thrown away at teardown, and each retry re-ran write_tests and implement from nothing (HelpDesk
# build 7: ~2 hours and ~$30 a retry, for 7 failing e2e tests). The changed files are saved on
# the run (finalize_ctx.saved_workspace) — in BOSS's own database, never pushed — and a retry in
# the same lineage starts its sandbox from base plus those files and goes straight to repair.
# Dependencies, git internals and build output are not the work and are not kept.
_WORKSPACE_SKIP_PARTS = frozenset({
    "node_modules", ".git", "dist", "build", ".next", "coverage", "test-results",
    "playwright-report", "__pycache__", ".vite", ".turbo", ".cache", ".pytest_cache",
})


#: A top-level folder an agent made as a COPY of the app to work around a permission it lacked
#: (helpdesk-ai-locked/, helpdesk-ai__orig_readonly/, helpdesk-ai-locked-orig/ ...): not the
#: work, never seeded, never counted, never in a pull request.
_WORKAROUND_COPY = re.compile(r"(?:[-_]+(?:locked|orig|original|readonly|read[-_]only|snapshot|"
                              r"backup|bak|copy|prev|old))+$", re.I)


def workspace_keepable(path: str) -> bool:
    """Whether a changed path is part of the work (kept), not dependencies, build output or a
    workaround copy of the app."""
    parts = [p for p in str(path or "").replace("\\", "/").split("/") if p]
    return (bool(parts) and not any(p in _WORKSPACE_SKIP_PARTS for p in parts)
            and not (len(parts) > 1 and _WORKAROUND_COPY.search(parts[0])))


def saved_workspace_files(run: Optional[dict]) -> list[dict]:
    """The files a failed attempt left to continue from: its saved workspace, else the diff a
    gate-blocked run preserved for an override (`pending_diff`, the same tree). [] when none.
    Read through build_files.files_of: sealed at rest when run data encryption is on."""
    from .build_files import BuildFilesUnavailable, files_of, unavailable

    kept = files_of(run)
    if unavailable(kept):
        # SEALED AND NOT OPENABLE RIGHT NOW (the key provider, design §12): never "nothing saved",
        # which would rebuild from nothing. The caller says so, or waits.
        raise BuildFilesUnavailable(unavailable(kept) or "unavailable", transient=True)
    saved = kept.get("saved_workspace") if isinstance(kept.get("saved_workspace"), dict) else {}
    for files in (saved.get("files"), kept.get("pending_diff")):
        if isinstance(files, list) and files:
            # A DELETION IS PART OF THE WORK: kept as {"path", "deleted": true}, and seeding
            # removes the path again (seed_workspace), so a retry never brings it back.
            return [f for f in files if isinstance(f, dict) and workspace_keepable(f.get("path"))
                    and (isinstance(f.get("content"), str) or f.get("deleted") is True)]
    return []


def layered_workspace_files(load: Callable[[str], Optional[dict]], run: Optional[dict],
                            depth: int = 12) -> list[dict]:
    """The WHOLE workspace an attempt ended with. An attempt seeded from an earlier one saves
    only what it changed (the seed is its starting point), so crun_fe2dbbc8, which fixed every
    gate but one, saved 11 files and its retry fell back to an older, worse attempt. The whole
    tree is its seed's whole tree with its own files laid on top, newest wins."""
    if run is None or depth <= 0:
        return []
    own = saved_workspace_files(run)
    src = str(((run.get("finalize_ctx") or {}).get("seed_workspace_from")) or "").strip()
    if not src or src == run.get("id"):
        return own
    base = {f["path"]: f for f in layered_workspace_files(load, load(src), depth - 1)}
    for f in own:
        base[f["path"]] = f
    return list(base.values())


def previous_attempt_paths(load: Callable[[str], Optional[dict]], fctx: Optional[dict]) -> list[str]:
    """The files the attempt this one repairs produced: its kept workspace (layered) and the
    implementation and test files its gate recorded. [] for a first attempt."""
    parent_id = str((fctx or {}).get("parent_run_id") or "").strip()
    parent = load(parent_id) if parent_id else None
    if parent is None:
        return []
    st = parent.get("state") or {}
    paths = {str(f.get("path")) for f in layered_workspace_files(load, parent)}
    for key in ("impl_files", "test_files"):
        if isinstance(st.get(key), list):
            paths |= {str(p) for p in st[key] if isinstance(p, str)}
    return sorted(p for p in paths if workspace_keepable(p))


def repair_lost_the_work(expected: list[str], root: Path, *,
                         scope: Optional[str] = None) -> Optional[str]:
    """A HARNESS VERDICT, before review and the gates: this repair's tree holds NONE of the files
    the attempt it repairs produced (`expected`; within the app's folder when the brief names
    one). None when it holds any of them, or when nothing is expected.

    crun_3933d79d "repaired" crun_ced396a4 on the bare base branch: the reviewers spent a round
    finding "no helpdesk-ai application code whatsoever", four gates failed, and an override would
    have opened an empty PR. Reviewing an empty change judges nothing; this says so at once."""
    from .verification_target import in_app_scope

    wanted = [p for p in expected if in_app_scope(p, scope)]
    if not wanted:
        return None
    base = Path(root)
    if any((base / p).exists() for p in wanted):
        return None
    shown = ", ".join(wanted[:3]) + (f" and {len(wanted) - 3} more" if len(wanted) > 3 else "")
    return ("Stopped before review: this attempt repairs earlier work, but none of the "
            f"{len(wanted)} file(s) the previous attempt produced ({shown}) is in its working "
            "tree, so there is nothing to review or gate. This is BOSS's fault, not the code's: "
            "Retry starts from the work the build kept, or builds it in full when none was kept.")


def _app_kind_of(root: Any, app_dir: Optional[str]) -> Optional[dict]:
    """{"kind", "why"} for THE APP — the lineage's app folder (`verification_target.app_scope`),
    else the repository — from its tree; None when the tree cannot be read.

    Never the folder the tests happened to run in (#174 review): a monorepo verified in
    `backend/` with its front end in a sibling folder is an app. A "service" holds only when the
    repository says so too; an app folder with no page in a repository that has one is
    ambiguous, so it is "unknown" — and a person is asked rather than skipped."""
    try:
        from .preview_service import app_tree_kind

        base = Path(root)
        where = base
        if app_dir and app_dir != "." and not Path(str(app_dir)).is_absolute() \
                and (base / str(app_dir)).is_dir():
            where = base / str(app_dir)
        kind, why = app_tree_kind(where)
        if kind == "service" and where != base:
            repo_kind, repo_why = app_tree_kind(base)
            if repo_kind != "service":
                return {"kind": "unknown",
                        "why": (f"{app_dir} has no page, but the repository is not plainly a "
                                f"service ({repo_why})")[:300]}
        return {"kind": kind, "why": why[:300]}
    except Exception:  # noqa: BLE001 — unknown is never a service
        _log_caught(logger)
        return None


def workspace_missing_the_change(expected: list[str], root: Path, *,
                                 scope: Optional[str] = None, branch: str = "") -> Optional[str]:
    """A HARNESS VERDICT BEFORE ANY AGENT RUNS: this continuation (a follow-up, a repair, a fix
    round) was set up on the branch that holds its change, yet its workspace holds none of the
    change's files (`expected`: what the attempt it continues and the app's lineage wrote), or
    the app folder BOSS placed it in (`scope`) holds none of them. None when the tree holds the
    change where the build will verify it, or when nothing is expected.

    northgate-gateway's checks-failing follow-up crun_8abe60c6 (BOSSAPP-1307) cloned
    boss/code/crun_24f39976 with the whole Go module in it, then verified inside `schema/` — a
    folder its findings mentioned. `go vet` saw "no packages", all 30 must-haves read "missing",
    and 53 minutes and $6.34 went on a tree that was not the change. repair_lost_the_work only
    looked inside that same wrong folder (so it saw nothing to miss) and only after the work had
    been paid for. This asks before the first model call, over the whole checkout."""
    from .verification_target import in_app_scope

    wanted = [p for p in dict.fromkeys(str(x) for x in (expected or []) if x)
              if workspace_keepable(p)]
    if not wanted:
        return None
    base = Path(root)
    present = [p for p in wanted if (base / p).exists()]
    on = f" `{branch}`" if branch else " its branch"
    if not present:
        shown = ", ".join(wanted[:3]) + (f" and {len(wanted) - 3} more" if len(wanted) > 3 else "")
        return ("Stopped before any agent ran: the workspace has none of the change's files. "
                f"This attempt continues{on}, but none of the {len(wanted)} file(s) the change "
                f"produced ({shown}) is in its checkout, so building, testing or reviewing it would "
                "judge a tree that is not the change. This is BOSS's fault, not the code's: the "
                "branch was not cloned with the change's work. Nothing was spent on it.")
    if scope and not any(in_app_scope(p, scope) for p in present):
        shown = ", ".join(present[:3]) + (f" and {len(present) - 3} more" if len(present) > 3
                                          else "")
        return ("Stopped before any agent ran: the workspace has none of the change's files in "
                f"the app folder `{scope.strip('/')}/` BOSS placed this build in — the change's "
                f"files are elsewhere in the checkout ({shown}). Testing and judging that folder "
                "would judge nothing of the change. This is BOSS's fault, not the code's: the "
                "app's folder was resolved wrongly. Nothing was spent on it.")
    return None


def seed_workspace(root: Path, files: list[dict]) -> int:
    """Write a saved workspace into a freshly provisioned sandbox. Paths are confined to `root`
    (they were written by an agent); returns how many files were written."""
    import os as _os
    import re as _re

    base = Path(root).resolve()
    written = 0
    for f in files:
        rel = str(f["path"])
        # A COPY THE AGENT MADE TO WORK AROUND A READ-ONLY SEED is not the work: seeded files
        # used to land BOSS-owned 0644, the agent could not edit them, so it copied the app to
        # `<app>-locked/`, `<app>__orig_readonly/`, `<app>__prev_readonly_snapshot/`, and every
        # retry carried the copies forward (HelpDesk: 147 → 219 → 291 files).
        top = rel.split("/", 1)[0]
        if _re.search(r"(?:[-_]+(?:locked|orig|original|readonly|read[-_]only|snapshot|backup|"
                      r"bak|copy|prev|old))+$", top, _re.I):
            continue
        target = (base / rel).resolve()
        if base != target and base not in target.parents:
            continue
        if f.get("deleted") is True:
            # The attempt deleted it: the retry starts without it too.
            try:
                if target.is_file() or target.is_symlink():
                    target.unlink()
                    written += 1
            except OSError:
                pass
            continue
        # Directories and files the run's uid can write. The sandbox uid runs with NO
        # supplementary groups (boss-sandbox-exec), so group-writable is still read-only to it:
        # it kept copying the app (helpdesk-ai-locked-orig/) to edit it. World-writable is safe
        # here: the run directory is <uid>:boss 2770, no other uid can enter it.
        missing = [d for d in [target.parent, *target.parent.parents]
                   if base in d.parents or d == base]
        target.parent.mkdir(parents=True, exist_ok=True)
        for d in missing:
            if d != base:
                try:
                    _os.chmod(d, 0o2777)
                except OSError:
                    pass
        _ws_write(target, f["content"])
        try:
            _os.chmod(target, 0o666)
        except OSError:
            pass
        written += 1
    return written


def template_push_hold(applies_template: bool, gates: Optional[dict]) -> Optional[str]:
    """Why a push of this build's work must not happen now, or None when it may.

    `applies_template` is True also when BOSS could not tell (fail closed). `gates` is None until
    the gates ran."""
    if not applies_template:
        return None
    if gates is None:
        return "this build applies a template: nothing is pushed before its gates pass"
    failing = [g for g in TEMPLATE_GATES if gates.get(g) is not True]
    if failing:
        return f"this build applies a template and its gates failed ({', '.join(failing)}): nothing is pushed"
    return None


def _applies_template(engine, run: dict) -> bool:
    """Does this build apply a template? An error reading it counts as yes (fail closed)."""
    from ..templates import gate as template_gate

    try:
        with _transaction(engine) as c:
            return template_gate.applied_template(c, run) is not None
    except Exception:  # noqa: BLE001 — unknown is held, never pushed
        _log_caught(logger)
        return True


def _app_id_hint(spec: dict, fctx: dict, layout) -> Optional[str]:
    """Where the app lives, for the layout prompt: the named app, else the app name the brief
    gives as a directory (`helpdesk-ai/`), else None (the prompt says "the app directory")."""
    named = verification_target.official_app_id(spec, fctx)
    if named:
        return named
    text = str((spec or {}).get("instructions") or "")
    m = re.search(r"\b([a-z0-9][a-z0-9_-]{1,60})/\s*\((?:" + re.escape(layout.backend_dir)
                  + r"|" + re.escape(layout.frontend_dir) + r")/", text)
    return m.group(1) if m else None


class StackUnsupportedError(RuntimeError):
    """The build asks for a stack BOSS cannot build here (services.stacks). Raised before the
    sandbox is provisioned, so the refusal costs nothing."""


def stop_if_the_gate_needs_a_person(plan) -> None:
    """A gate plan no code change can make run (GatePlan.needs_human: a go.mod tree while Go is
    off, a Java build without Java, a language BOSS cannot build) stops the build here, as
    needs_human / stack_unsupported, with the plan's own words — which toolchain and how to turn
    it on (`boss toolchains enable go`, then `boss update`). Never a repair round: none of them
    can install a toolchain, so each one is money spent on a gate that cannot pass."""
    if getattr(plan, "needs_human", False):
        raise StackUnsupportedError(plan.error or plan.description)


def _stack_context(engine, run: dict, title: str, instructions: str) -> dict:
    """What the build is meant to be, before any file exists (services.stacks): the applied
    template's stack and test command, the full-stack layout the brief or the approved
    architecture asks for (None for a single-service app: today's behaviour), and the verdict of
    the last guard before money is spent."""
    from . import stacks
    from ..templates import gate as template_gate

    tpl: dict = {}
    try:
        with _transaction(engine) as c:
            tpl = template_gate.applied_template(c, run) or {}
    except Exception:  # noqa: BLE001 — the template gates fail closed on their own
        _log_caught(logger)
        tpl = {}
    t_stack = str(tpl.get("stack") or "") or None
    t_fw = str(tpl.get("framework") or "") or None
    manifest = tpl.get("manifest") if isinstance(tpl.get("manifest"), dict) else {}
    tests = (manifest.get("tests") or {}).get(t_stack or "") if isinstance(manifest, dict) else None
    t_cmd = str((tests or {}).get("command") or "") or None if isinstance(tests, dict) else None
    layout = stacks.build_layout(instructions, title, template_stack=t_stack,
                                 template_framework=t_fw)
    verdict = stacks.check_build(instructions, template_stack=t_stack)
    return {"template_stack": t_stack, "template_framework": t_fw, "template_command": t_cmd,
            "layout": layout, "verdict": verdict}


def app_serves_check_skip_reason(fctx: dict, *, command_runtime: str = "subprocess",
                                 use_microvm: bool = False) -> Optional[str]:
    """Why the app_serves gate does not apply to this run, or None when it does.

    A NON-FINAL DECOMPOSITION SLICE is not the app yet. Slice 1 of a decomposed build may be
    the data model alone; the server is a later slice's job. Held to serving, it failed with
    "serves HTTP but declares no way to run it", and because a non-final slice never opens a
    PR the gate went straight to block — the chain stopped at slice 1 unless a convergence
    round talked the agent into writing a server its slice was not about. The FINAL slice
    carries the whole lineage and is held to serving in full.

    WHERE THE BUILD RAN IS NOT WHERE THE PROOF WOULD RUN. With BOSS_SANDBOX_COMMAND_RUNTIME=
    docker the suite and its dependency installs run in the command container; on a micro-VM
    substrate the whole build runs in the guest. The proof launches on the control-plane
    host. A Flask build whose Flask exists only in the container or the VM "failed" there with
    ModuleNotFoundError — a fact about where BOSS ran it — and, worse, running it at all put
    agent-written code on the host that the docker runtime and the VM exist to keep it off
    (second review of f16b5d4). f16b5d4 ran it and then marked a failure inconclusive; that
    still executed the code. The check is now not run there, and the record says why.
    """
    didx, dtot = (fctx or {}).get("decomposition_index"), (fctx or {}).get("decomposition_total")
    if isinstance(didx, int) and isinstance(dtot, int) and dtot > 1 and didx < dtot:
        return f"decomposition slice {didx}/{dtot}: the final slice proves the app serves"
    if use_microvm:
        return ("inconclusive: the build ran in a micro-VM, and BOSS does not start "
                "agent-written code on the control-plane host to check it")
    if str(command_runtime or "").lower() == "docker":
        return ("inconclusive: the build's commands run in the docker command runtime, and "
                "BOSS does not start agent-written code on the host to check it")
    return None


def serve_proof_known_service(spec: Optional[dict], fctx: Optional[dict]) -> bool:
    """Is this run KNOWN to build a service before the serve proof looks at its files?

    Only when it builds a named full-stack app (official_app_id: a scaffolded or benchmark app
    directory). NOT `web_app_build`: tools/builtin.py and intent_router set it on every
    build-on-existing/extend — CLIs and libraries included — so f16b5d4, which read it as "this
    serves HTTP", launched a CLI follow-up, saw it exit, and blocked it with a gate nothing may
    ship past (second review of f16b5d4). Otherwise only a run command the lineage DECLARED
    holds a build to serving (prove_app_serves). Nothing is inferred from the code: b63717c's
    "the entry starts a server when run" still launched a CLI whose main() chose `serve` with
    an if/elif or a --serve flag, and blocked it (third review of b63717c).
    """
    return bool(verification_target.official_app_id(spec or {}, fctx or {}))


def _app_serves_headline_of(record: Optional[dict]) -> Optional[str]:
    """The failed start check's one line for a person's card (app_serves_headline), or None."""
    if not record or record.get("ok") or record.get("skipped"):
        return None
    from .preview_service import app_serves_headline

    return app_serves_headline(record)


def _app_serves_sentence(record: Optional[dict]) -> str:
    """The serve proof's failure in ONE wording for every place it is shown (blocked error,
    convergence finding, repair prompt) — see preview_service.app_serves_failure_sentence."""
    from .preview_service import app_serves_failure_sentence

    return app_serves_failure_sentence(record)


def blocked_gate_messages(qg_id: str, failing: list, app_serves_record: Optional[dict],
                          template_tests_record: Optional[dict] = None,
                          install_failure: Optional[dict] = None,
                          blockers: Optional[list] = None) -> tuple[str, str]:
    """(code_task_runs.error, partial-PR rescue reason) for a run the quality gate blocked.

    The error used to name the failing gates only — "failing gates: ['app_serves']" — so an
    operator looking at a blocked build had to dig the app's ImportError out of the evidence
    and the event log. And the rescue reason always said "never_block is disabled", which was
    false whenever app_serves forced the block with never_block on. When the app does not
    serve, say so in app_serves_failure_sentence's words: what ran, where that command came
    from, and whether it exited or never answered.
    """
    error = (f"QualityGate FAIL ({qg_id}); failing gates: {failing}. "
             "A human can waive these + open the PR via /override.")
    reason = "quality gate blocked and never_block is disabled"
    from ..templates.gate import _derived_from_app_serves, install_reason

    install = install_reason(install_failure)
    if "app_serves" in (failing or []):
        from .preview_service import app_serves_headline

        sentence = _app_serves_sentence(app_serves_record)
        # Led by the gate that failed and its first error line (crun_247435e1); a failed install
        # leads instead (below): nothing could start without it.
        lead = "" if install else f"Blocked: {app_serves_headline(app_serves_record)}. "
        error = lead + error + f" The app does not serve HTTP. {sentence[:700]}"
        reason = "the app does not serve HTTP, so the build is not done"
    # The template gate's own words (e.g. "cannot run on the micro-VM build substrate: …"), so a
    # blocked apply says WHY and what to do, not only the gate's name — unless it is only the
    # consequence of the app not starting.
    why = str((template_tests_record or {}).get("error") or "")
    if ("template_tests" in (failing or []) and why
            and not ("app_serves" in (failing or []) and _derived_from_app_serves(template_tests_record))):
        error += f" Template tests: {why[:700]}"
        if "app_serves" not in (failing or []):
            reason = "the applied template's tests did not pass, so the build is not done"
    # BOSS's own install failed, so no test ran: that is the reason, in npm's words.
    if install:
        error = f"Blocked: {install}. " + error
        reason = f"{install}, so the build is not done"
    needs = list((app_serves_record or {}).get("needs_secret") or [])
    if "app_serves" in (failing or []) and needs and not install:
        # A PERSON'S ACT, not a waiver and not a repair: what to set, and where.
        from ..templates.run_env import needs_secret_action
        from .preview_service import app_serves_headline

        error = (f"Blocked: {app_serves_headline(app_serves_record)}. "
                 f"{needs_secret_action(needs)}")
        reason = f"the app needs {', '.join(needs)}, which only a person can set"
    elif blockers and not install and "app_serves" not in (failing or []):
        # A BLOCKER STILL OPEN AFTER ITS FIX ROUND (unresolved_blockers): not done, named.
        names = ", ".join(_BLOCKER_WORDS.get(g, g) for g in blockers)
        error = (f"Not done: a BLOCKER finding is still open after its fix round ({names}). "
                 + error)
        reason = "a blocker finding is still open after its fix round, so the build is not done"
    return error, reason


_BLOCKER_WORDS = {"code_review_passed": "code review", "security_clean": "security review",
                  "consistent": "consistency check"}


#: THE JUDGMENT SEATS. A blocking finding from any of them gets ONE warm fix round on the
#: implementer's (or, for a weak suite, the test author's) session and a scoped re-review of the
#: failed seats, before the gates are judged.
_JUDGMENT_GATES = frozenset({"code_review_passed", "security_clean", "consistent",
                             "tests_strong_enough"})
#: What the in-run warm round can work on. Anything else failing (a template gate, an IaC gate,
#: tests written after the code) is not a finding a warm round fixes: the legacy paths judge it.
_CONVERGEABLE = _JUDGMENT_GATES | frozenset({"written_tests_pass", "nothing_broke",
                                             "web_package_honest", "app_serves",
                                             "acceptance_met", _build_coverage.GATE,
                                             _deploy_manifest_gate.GATE})


#: What a template gate's `because` names as the gate it is a consequence of.
_TEMPLATE_CAUSES = {"app_serves": frozenset({"app_serves"}),
                    "tests": frozenset({"written_tests_pass", "nothing_broke"})}


def unconvergeable_failing(failing, *, template_evidence: Optional[dict] = None,
                           coder_owned_secrets: bool = False) -> set:
    """The failing gates a warm round cannot work on.

    A TEMPLATE GATE THAT FAILED AS A CONSEQUENCE IS NOT ITS OWN FAILURE. When the app did not
    start, or the build's own tests failed, `template_tests` fails with `because` naming that
    gate (templates/gate.py): the template's tests were never run. Counting it made every such
    template build skip the warm round and go to a cold ~20-minute child run; the warm round on
    the CAUSE (app_serves, the tests) is what fixes it, and the template gates are re-judged
    after it. A secret the coder wrote (`coder_owned_secrets`: no finding in QA's files, which
    fixture_secret_repair hands back to QA) is the coder's to remove in the same warm session."""
    failing = set(failing or ())
    tt = dict((template_evidence or {}).get("template_tests") or {})
    cause = _TEMPLATE_CAUSES.get(str(tt.get("because") or ""))
    if "template_tests" in failing and cause and failing & cause:
        failing.discard("template_tests")
    if "no_committed_secrets" in failing and coder_owned_secrets:
        failing.discard("no_committed_secrets")
    return failing - _CONVERGEABLE


def warm_fix_rounds(failing, *, configured: int, repair_attempts: int, use_microvm: bool,
                    template_evidence: Optional[dict] = None,
                    coder_owned_secrets: bool = False) -> int:
    """How many warm fix rounds the in-run loop gives these failing gates.

    WHY THIS IS ONE FUNCTION. The loop's entry test was "every failing gate is convergeable",
    and `tests_strong_enough` was not in the set. So a build whose mutation probe survived
    skipped the round for EVERY seat: the Onboarding Path Builder build (crun_2d097414, PR
    paramg/boss-sandbox#227) had a reviewer BLOCKER, a HIGH security finding and consistency
    drift, got no fix turn at all ("Round 1 of 1 — first review") and shipped all four as
    advisory. Now a blocking finding from any judgment seat always gets its round.

    `configured` is the Review rounds knob (effective_review_rounds, >= 1). Failing tests after
    a repair get no further round (they are not satisfied by a third try), unless a judgment seat
    is also failing: its one round is owed regardless. The micro-VM substrate has no warm
    session in this process; it gets the cold repair instead (resolve_gate_failure_action)."""
    failing = set(failing or ())
    if use_microvm or not failing or unconvergeable_failing(
            failing, template_evidence=template_evidence,
            coder_owned_secrets=coder_owned_secrets):
        return 0
    rounds = max(0, int(configured))
    if failing & set(_FAIL_CLOSED_TEST_GATES):
        rounds = min(rounds, 0 if repair_attempts >= 1 else 1)
    if failing & _JUDGMENT_GATES:
        rounds = max(rounds, 1)
    return rounds


def secret_repair_prompt(findings) -> str:
    """The implementer's secret repair turn: WHERE the scan matched (file, line, rule) and what
    to do instead. Never the matched text: the scan's report must not become the leak."""
    where = "\n".join(f"- {f.get('path')}:{f.get('line')} ({f.get('rule')})"
                      for f in list(findings or [])[:30] if isinstance(f, dict))
    return ("--- SECRET SCAN: ONE REPAIR TURN ---\n"
            "BOSS's secret scan found a committed secret literal at these places in your change. "
            "The build cannot ship while any remains:\n"
            f"{where}\n\n"
            "Fix each one: " + SECRETS_FROM_ENV_RULE + " Replace the literal with a read of the "
            "environment variable (declare it where the app declares its settings), and in an "
            "example or a document write a placeholder such as ${NAME} or <your value>. Change "
            "nothing else, do NOT touch any test file, run the tests to confirm they still pass, "
            "then end with a one-line summary of what you changed.\n")


def repair_committed_secrets(findings, *, run_fix: Callable[[str], dict],
                             rejudge: Callable[[], dict]) -> dict:
    """ONE REPAIR TURN FOR A COMMITTED SECRET, before the build is blocked for it.

    crun_ced396a4 ran 26 minutes, its tests passed and its app served, and then the secret scan
    blocked it for a literal at auth/demo.mjs:58 that the implementer was never shown: its one
    warm round had carried the earlier findings (lines 52-53) among a dozen review comments, and
    the line its fix left was judged after the last round. Now the implementer gets the scan's
    findings in a turn of their own (`secret_repair_prompt`), the gates re-run exactly as strict
    (`rejudge`: tests, then the scan), and the build blocks only if a secret is still there.

    `run_fix(prompt)` runs the turn and returns its result; `rejudge()` returns the secret
    scan's evidence after it ({"passed": bool, "findings": [...]})."""
    shown = [{k: f.get(k) for k in ("path", "line", "rule")}
             for f in list(findings or [])[:30] if isinstance(f, dict)]
    record: dict = {"attempted": True, "findings": shown}
    result = run_fix(secret_repair_prompt(shown)) or {}
    record["cost_usd_micros"] = int(result.get("cost_usd_micros") or 0)
    after = rejudge() or {}
    record["findings_after"] = [{k: f.get(k) for k in ("path", "line", "rule")}
                                for f in list(after.get("findings") or [])[:30]
                                if isinstance(f, dict)]
    record["cleared"] = bool(after.get("passed"))
    return record


def unresolved_blockers(failing, *, review_summary: str = "", security_verdict: str = "",
                        consistency_summary: str = "", hollow: Optional[dict] = None) -> list[str]:
    """The judgment gates still failing on a BLOCKER-level finding (after the fix round).

    Advisory means a reviewer's OPINION cannot withhold the PR; a blocker is not an opinion
    about polish. BLOCKER-level is: a review finding graded BLOCKER ("data loss, security hole,
    or the feature does not work"); a security verdict of ISSUES (the seat says ISSUES only for
    an exploitable CRITICAL/HIGH finding, the review's "security hole"); a consistency finding
    graded BLOCKER. A weak suite (`tests_strong_enough`) is never blocker-level. A hollow seat
    (it never saw the change) judged nothing, so it is the inconclusive path's, not this one's."""
    failing = set(failing or ())
    hollow = hollow or {}

    def _graded_blocker(summary: str) -> bool:
        return any(f.get("severity") == "blocker" for f in _parse_findings(summary or ""))

    out = []
    if ("code_review_passed" in failing and not hollow.get("review_code")
            and _graded_blocker(review_summary)):
        out.append("code_review_passed")
    if ("security_clean" in failing and not hollow.get("security_check")
            and str(security_verdict or "") == "issues"):
        out.append("security_clean")
    if ("consistent" in failing and not hollow.get("consistency_check")
            and _graded_blocker(consistency_summary)):
        out.append("consistent")
    return out


def review_repair_rounds(settings: Any) -> int:
    """BOSS_CODE_REVIEW_REPAIR_MAX_ROUNDS. A missing/blank value must never SILENTLY disable the
    moat (2), but an explicit 0 is the documented "block on the first failure" and is honoured:
    `int(x or 2)` turned it into 2."""
    value = getattr(settings, "code_review_repair_max_rounds", 2)
    return max(0, int(2 if value in (None, "") else value))


def resolve_gate_failure_action(
    *,
    failing: list[str],
    advisory_gate: bool,
    rounds_used: int,
    max_repair_rounds: int,
    open_pr: bool = True,
    never_block: bool = True,
    faults: Optional[dict[str, str]] = None,
    template_repair_max: Optional[int] = None,
    blockers: Optional[list[str]] = None,
    fix_round_ran: bool = True,
    open_pr_when_failing: bool = False,
) -> str:
    """Decide what to do after a non-passing quality gate (`_gate_failure_action`), then apply
    the operator's rule (checks_failing.py): with ``open_pr_when_failing`` (the project setting
    `open_pr_when_checks_fail`, on by default), a build that would stop for a waiver once its
    repair rounds are spent opens its pull request instead — ``"ship_failing"``: a draft,
    labelled, every failing gate and finding on it, a follow-up build for them, and a merge only
    a person decides. Its gates are judged exactly as before; only the stop moves. A build that
    needs a person's act (a secret only they can set), one held by an applied template's gate,
    and one that opens no PR (``open_pr`` false) still stop."""
    action = _gate_failure_action(
        failing=failing, advisory_gate=advisory_gate, rounds_used=rounds_used,
        max_repair_rounds=max_repair_rounds, open_pr=open_pr, never_block=never_block,
        faults=faults, template_repair_max=template_repair_max, blockers=blockers,
        fix_round_ran=fix_round_ran)
    from .checks_failing import stop_or_open

    return stop_or_open(action, failing, faults=faults, open_pr=open_pr,
                        enabled=open_pr_when_failing)


def _gate_failure_action(
    *,
    failing: list[str],
    advisory_gate: bool,
    rounds_used: int,
    max_repair_rounds: int,
    open_pr: bool = True,
    never_block: bool = True,
    faults: Optional[dict[str, str]] = None,
    template_repair_max: Optional[int] = None,
    blockers: Optional[list[str]] = None,
    fix_round_ran: bool = True,
) -> str:
    """Decide what to do after a non-passing quality gate.

    ``blockers`` (unresolved_blockers) are judgment gates still failing on a BLOCKER-level
    finding. After the warm fix round (``fix_round_ran``) they BLOCK the build as not done, on
    every profile: advisory never ships a blocker. A build that could not have a warm round (the
    micro-VM substrate) gets the cold repair first, within its budget.

    ``template_repair_max`` is the build's own repair budget (``repair_max``: the run's
    ``repair_retries``, else BOSS_CODE_REPAIR_MAX_RETRIES). A failed TEMPLATE gate is mechanical
    and unwaivable, so it is repaired only within that budget: at 0 the build goes straight to
    ``block`` (never `repairing`), and once the budget is spent it blocks too.

    Returns one of:
      - ``"ship"``              — open the PR (hard pass, or advisory first-pass)
      - ``"repair"``            — autonomous review-repair retry
      - ``"ship_with_dissent"`` — exhausted the loops, still failing: ship anyway, record the
        unresolved gates, and queue them as follow-up work
      - ``"block"``             — pause for human gate override (only when never_block=False)

    Advisory mode MUST ship: clearing failing gates without short-circuiting used to fall
    through into the block path and permanently stall web-app first-pass builds.

    ``never_block`` is the autonomy default. A system that halts for a human whenever its own
    reviewers stay unhappy delivers nothing on the runs that need it most — the operator ends up
    adjudicating exactly the small defects the agents were hired to handle. Shipping with the
    dissent RECORDED (and re-queued as its own task) keeps every fact a human needs to reverse
    the call, while the program keeps moving. Set BOSS_CODE_GATE_NEVER_BLOCK=false for the old
    fail-closed behaviour.
    """
    if not failing:
        return "ship"
    # A PERSON MUST ACT (a secret only they can set, classify_gate_faults "PERSON"): the build
    # cannot pass until they do, so no repair round goes to the coder and nothing ships. Blocked,
    # naming what to set and where; their Retry runs the build again.
    if faults and any(faults.get(g) == "PERSON" for g in failing):
        return "block"
    # A CHECK THAT NEVER RAN IS NOT AN OPINION TO SHIP PAST — checked BEFORE advisory.
    #
    # This sat below the advisory branch, which returns "ship" for anything outside the hard
    # floor. review_code is outside it, so a reviewer that ran out of turns and judged nothing
    # took the same path as a reviewer that read the diff and had a view. The escalation built
    # for exactly this case — re-run the CHECK with a doubled budget — could never fire,
    # because the action was decided before the question was asked.
    #
    # Measured: a 39-file build shipped with adversarial_verdict "not_run", review_confidence
    # 0.0 and no review comment on the pull request, while three gates were recorded as
    # advisory. Advisory means a reviewer's OPINION cannot withhold the PR. It cannot mean the
    # opinion was never needed.
    if faults and all(faults.get(g) == "HARNESS" for g in failing):
        return "inconclusive"
    # A BLOCKER STILL OPEN AFTER ITS FIX ROUND IS NOT DONE — checked before advisory, which
    # would otherwise ship it as a reviewer's opinion (crun_2d097414 shipped four).
    live_blockers = [g for g in (blockers or []) if g in failing
                     and (faults or {}).get(g) != "HARNESS"]
    # The cold repair it may buy is still a repair: a template build spends only its own repair
    # budget (template_repair_max), as below. At 0 it blocked here only after spawning a cold
    # ~20-minute child run.
    template_budget_spent = (template_repair_max is not None
                             and rounds_used >= max(0, int(template_repair_max))
                             and any(g in _TEMPLATE_GATE_SET for g in failing))
    if live_blockers:
        if (not fix_round_ran and rounds_used < max_repair_rounds and open_pr
                and not template_budget_spent):
            return "repair"
        return "block"
    if advisory_gate:
        # Advisory means a REVIEWER'S OPINION cannot withhold the PR. It does not mean
        # "ignore the gates". Two failures are facts, not opinions, and still get the full
        # repair treatment: the change broke tests that passed before it (a regression), or
        # no code was produced at all (nothing to ship). Everything else — review_code,
        # security_check, consistency_check, tests_strong_enough — is judgement, and gets
        # surfaced on the PR instead of blocking it.
        blocking = [g for g in failing if g in _ADVISORY_HARD_FLOOR]
        if not blocking:
            return "ship"
        failing = blocking
    # A repair re-runs the CODING agent. That is only a coherent remedy when a check actually
    # judged the code and found it wanting. If every failing gate is a HARNESS fault — the
    # check ran out of turns, timed out, or was skipped — then nothing has been said about the
    # code, and repairing it re-derives the whole pipeline to reach the same non-answer. This
    # single conflation produced repeated ~35-minute, ~$12 loops on changes whose tests passed.
    # Still needed: the advisory branch above may have NARROWED `failing` to the hard floor,
    # and those remaining gates can themselves be harness faults.
    if faults and failing and all(faults.get(g) == "HARNESS" for g in failing):
        return "inconclusive"
    if template_budget_spent and any(g in _TEMPLATE_GATE_SET for g in failing):
        return "block"
    if rounds_used < max_repair_rounds and open_pr:
        return "repair"
    if any(g in _NEVER_SHIP_PAST and (faults or {}).get(g) != "HARNESS" for g in failing):
        return "block"
    return "ship_with_dissent" if (never_block and open_pr) else "block"


def _bar_for_run(engine, settings, project_id, spec, fctx, run_id=None) -> tuple[str, dict, dict]:
    """(the quality bar, its per-gate overrides, {source, lowered_by, review_severity}) for this
    build (quality_bar.resolve_for_run). An unreadable bar is the default bar, never a failed
    build."""
    try:
        with _transaction(engine) as _qc:
            bar, over, info = _quality_bar.resolve_for_run(
                _qc, settings, project_id, spec=spec,
                workflow_run_id=(fctx or {}).get("workflow_run_id"), run_id=run_id)
    except Exception:  # noqa: BLE001
        _log_caught(logger)
        return _quality_bar.DEFAULT, {}, {}
    # A re-check AT THE PRODUCTION BAR raises this run's bar (only ever a raise).
    asked = _quality_bar.normalize((fctx or {}).get("recheck_bar"))
    if asked and _quality_bar.RANK[asked] > _quality_bar.RANK[bar]:
        bar, info = asked, {**info, "source": "recheck", "lowered_by": None}
    return bar, over, info


def _record_quality_gate(connection, *, run_id, project_id, task_id, job_id, evidence, gates):
    # A gate whose check did not run is SKIPPED with its reason (evidence.gates_skipped), never
    # a pass: it is in neither list, and a reader that wants it asks seat_policy.skipped_gates.
    skipped = _seat_policy.skipped_gates(evidence)
    # A gate the quality bar let through is a FOLLOW-UP, in neither list (like a skipped one):
    # it did not pass and it does not fail the build. evidence["quality_bar"] names it.
    followups = _quality_bar.followups_of(gates)
    passed = [k for k, v in gates.items() if v and k not in skipped and k not in followups]
    failed = [k for k, v in gates.items() if not v]
    if hasattr(gates, "bar"):
        _quality_bar.stamp(evidence, gates, flaky=getattr(gates, "flaky_ref", None) or ())
        connection.execute(
            sql("UPDATE code_task_runs SET state = COALESCE(state,'{}'::jsonb) || CAST(:s AS JSONB) "
                "WHERE id = :id"),
            {"s": json.dumps({_quality_bar.KEY: evidence[_quality_bar.KEY],
                              "gates_followup": evidence["gates_followup"]}), "id": run_id})
    status = "pass" if not failed else "fail"
    qg_id = make_id("qg")
    connection.execute(
        sql("""
            INSERT INTO quality_gates (
                id, project_id, task_id, code_task_run_id, risk_tier,
                test_author_independent, reviewer_independent, tests_passed,
                adversarial_verdict, status, fail_closed, gates_passed, gates_failed,
                evidence, created_by_job_id)
            VALUES (:id, :p, :t, :run, :tier, :tai, :ri, :tp, :av, :st, true,
                    CAST(:gp AS JSONB), CAST(:gf AS JSONB), CAST(:ev AS JSONB), :job)
            ON CONFLICT (project_id, code_task_run_id) DO UPDATE
              SET status=EXCLUDED.status, gates_passed=EXCLUDED.gates_passed,
                  gates_failed=EXCLUDED.gates_failed, evidence=EXCLUDED.evidence
        """),
        {"id": qg_id, "p": project_id, "t": task_id, "run": run_id,
         "tier": int(evidence.get("risk_tier", 2)),
         "tai": bool(evidence.get("test_author_independent")),
         "ri": bool(evidence.get("reviewer_independent")),
         "tp": bool(evidence.get("tests_passed")),
         "av": evidence.get("adversarial_verdict", "not_run"),
         "st": status, "gp": json.dumps(passed), "gf": json.dumps(failed),
         "ev": json.dumps(evidence), "job": job_id},
    )
    emit_event(connection, project_id, "quality_gate.recorded", "boss", "quality_gate", qg_id,
               {"status": status, "gates_passed": passed, "gates_failed": failed,
                "gates_skipped": skipped, "code_task_run_id": run_id})
    return qg_id, status


AUTO_INFRA_RETRY_KEY = "auto_infra_retry"

#: finalize_ctx marker on the attempt a CI failure started: a CI repair is never repaired again.
CI_REPAIR_KEY = "ci_repair"


def repair_after_ci_failure(engine, settings, jobs, run_id: str, project_id: str,
                            fctx: dict, ci_out: dict) -> Optional[str]:
    """ONE BOUNDED REPAIR ROUND WHEN THE PULL REQUEST'S CI FAILS (BOSSAPP-960).

    A CI failure used to be recorded and then waited for a person: the merge and deploy
    approvals refused (ci_gate.approval_hold), but nothing fed the failure back to an
    implementer — the only loop that existed (the ambient Chief of Staff) is off by default.
    Now the failure starts ONE new attempt in the same lineage, carrying the failing checks as
    structured findings; the attempt commits onto the same branch, so the same pull request
    re-runs the same CI. Bounded exactly like the infra retry: an attempt that IS the CI repair
    is not repaired again (CI_REPAIR_KEY), whatever its own CI says. Never raises; returns the
    new attempt's run id, or None when no repair starts."""
    if str((ci_out or {}).get("status") or "") != "failed":
        return None
    if (fctx or {}).get(CI_REPAIR_KEY):
        with _transaction(engine) as c:
            emit_event(c, project_id, "code_task.ci_repair_withheld", "boss", "code_task_run",
                       run_id, {"why": "this attempt already was the CI repair; a second "
                                       "failure waits for a person"})
        return None
    from .code_task_service import RetryNeedsPerson, retry_code_task

    summary = str((ci_out or {}).get("summary") or "")
    failing = re.findall(r"'([^']+)' failed", summary)
    findings = repair_findings.from_ci(failing, summary=summary,
                                       url=(ci_out or {}).get("failing_url"))
    note = ("Autonomous CI repair: the pull request opened and its CI then FAILED. "
            "Reproduce the failing check locally, fix the cause, and keep the change as small "
            "as the failure requires. The findings:\n"
            + repair_findings.render(findings))
    try:
        retried = retry_code_task(engine, settings, jobs, run_id, automatic=True, fix_note=note)
        new_id = str(retried.get("run_id") or "")
        if not new_id or retried.get("delivery_only"):
            return None
        with _transaction(engine) as c:
            c.execute(sql("UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb)"
                          " || jsonb_build_object(CAST(:k AS text), true) WHERE id=:id"),
                      {"k": CI_REPAIR_KEY, "id": new_id})
            emit_event(c, project_id, "code_task.ci_repair_started", "boss", "code_task_run",
                       run_id, {"retry_run_id": new_id, "failing": failing[:6],
                                "why": "the pull request's CI failed; one bounded repair round"})
        return new_id
    except RetryNeedsPerson as withheld:
        try:
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.ci_repair_withheld", "boss",
                           "code_task_run", run_id, {"why": str(withheld)[:300]})
        except Exception:  # noqa: BLE001
            _log_caught(logger)
        return None
    except Exception:  # noqa: BLE001 — the recorded CI failure stands; a person still decides
        _log_caught(logger)
        return None


def delivery_failure_words(detail: str) -> str:
    """Why delivering a finished build failed, naming the operation and what Retry will do."""
    import re

    text = str(detail or "")
    code = re.search(r"\b(5\d\d)\b", text)
    if code:
        why = f"GitHub returned {code.group(1)}"
    elif re.search(r"timed? ?out|timeout", text, re.I):
        why = "GitHub did not answer in time"
    elif re.search(r"connect|reset|resolve|network", text, re.I):
        why = "BOSS could not reach GitHub"
    else:
        why = f"GitHub refused it ({text.strip()[:160] or 'no detail'})"
    return (f"{why} while pushing the work and opening the pull request. The build, its tests and "
            "its review are done; Retry pushes and opens the pull request only.")


def _perm_words(perms: Any) -> str:
    if not isinstance(perms, dict) or not perms:
        return "nothing recorded"
    return ", ".join(f"{k}: {v}" for k, v in sorted(perms.items()))


def delivery_credential_facts(connection, run_id: str) -> Optional[dict]:
    """What the push credential for this run's repository asks GitHub for, and what the Setup
    App's installation was last verified to grant. None when there is no Setup App. Never
    raises: a failure explanation without these facts is still an explanation."""
    try:
        from ..identity import github_setup

        point = connection.begin_nested()
        try:
            spec = connection.execute(sql("SELECT spec FROM code_task_runs WHERE id = :i"),
                                      {"i": run_id}).scalar() or {}
            if isinstance(spec, str):
                spec = json.loads(spec)
            full = f"{spec.get('owner') or ''}/{spec.get('repo') or ''}".lower()
            row = connection.execute(sql(
                "SELECT verified FROM identity_github_app LIMIT 1")).first()
        finally:
            point.rollback()
        if row is None or full == "/":
            return None
        verified = row[0] if isinstance(row[0], dict) else json.loads(row[0] or "{}")
        grants = {p.get("name"): p.get("granted") for p in (verified or {}).get("permissions") or []
                  if p.get("granted")}
        return {"repository": full,
                "token_asks": github_setup.control_plane_permissions(connection, full),
                "installation_grants": grants}
    except Exception:  # noqa: BLE001
        _log_caught(logger)
        return None


def hold_delivery(connection, run_id: str, project_id: str, *, files: list[dict], summary: str,
                  quality_gate_id: Optional[str], branch: str, detail: str) -> dict:
    """A gated build whose push / pull request failed: keep what to deliver on the run
    (finalize_ctx.pending_delivery) and fail it `recoverable`, saying which operation failed.
    code_task_service.retry_code_task sees `pending_delivery` and redelivers only."""
    words = delivery_failure_words(detail)
    # WHAT THE CREDENTIAL COULD DO, NEXT TO WHAT FAILED. A 403 alone sent the recovery agent to
    # ask a person to grant `workflows` at GitHub — already granted on the installation, while
    # the token BOSS minted had never asked for it (crun_4eec9642, D2). Facts, not a verdict:
    # the agent reading the failure compares them itself.
    credential = delivery_credential_facts(connection, run_id)
    if credential:
        words = (f"{words} BOSS's push token asked GitHub for "
                 f"{_perm_words(credential.get('token_asks'))}; the App installation grants "
                 f"{_perm_words(credential.get('installation_grants'))}.")
    connection.execute(sql(
        "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) "
        "|| jsonb_build_object('pending_delivery', CAST(:d AS JSONB)) WHERE id = :id"),
        {"id": run_id, "d": json.dumps({
            "files": files, "summary": summary, "quality_gate_id": quality_gate_id,
            "branch": branch, "failed_operation": "push_and_pull_request",
            "error": str(detail or "")[:500], "credential": credential})})
    emit_event(connection, project_id, "code_task.delivery_held", "boss", "code_task_run", run_id,
               {"failed_operation": "push_and_pull_request", "files": len(files),
                "quality_gate_id": quality_gate_id, "error": str(detail or "")[:300],
                "credential": credential})
    return {**_fail(connection, run_id, project_id, words, failure_class="recoverable",
                    reason_code="delivery_failed"), "delivery_held": True}


def _current_phase_name(engine, run_id: str) -> Optional[str]:
    """The phase a run is in (the stage a harness failure stopped). Never raises."""
    try:
        with _transaction(engine) as c:
            return c.execute(sql("SELECT phase FROM code_task_runs WHERE id=:id"),
                             {"id": run_id}).scalar()
    except Exception:  # noqa: BLE001
        _log_caught(logger)
        return None


def auto_retries_made(fctx: Optional[dict]) -> int:
    """How many automatic platform retries led to this attempt (the marker was a bare `true`
    for the one retry BOSS used to make: that counts as one)."""
    value = (fctx or {}).get(AUTO_INFRA_RETRY_KEY)
    if value is True:
        return 1
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 1


#: However the setting reads and whatever a run's own fields say: never more automatic platform
#: retries than this in one lineage.
AUTO_RETRY_HARD_CAP = 2


def lineage_auto_retries(engine, run_id: str, fctx: Optional[dict]) -> int:
    """How many automatic platform retries BOSS already started in this build's lineage: the
    attempts that carry the marker, and the retries its events say it started (either alone
    is enough — a lost write on one never resets the count). 0 when it cannot be read."""
    try:
        with _transaction(engine) as c:
            # THE LINEAGE'S ROOT FROM THE ROW, never from the caller's copy of finalize_ctx
            # (loaded when the attempt started, it may predate what was written since).
            root = str(c.execute(sql(
                "SELECT COALESCE(finalize_ctx->>'root_run_id', id) FROM code_task_runs "
                "WHERE id = :r"), {"r": run_id}).scalar()
                or (fctx or {}).get("root_run_id") or run_id)
            marked = c.execute(sql(
                "SELECT count(*) FROM code_task_runs WHERE (id = :root OR "
                "finalize_ctx->>'root_run_id' = :root) "
                "AND finalize_ctx ? 'auto_infra_retry'"), {"root": root}).scalar() or 0
            said = c.execute(sql(
                "SELECT count(DISTINCT e.data->>'retry_run_id') FROM events e "
                "JOIN code_task_runs r ON r.id = e.entity_id "
                "WHERE e.event_type = 'code_task.auto_retried' "
                "AND (r.id = :root OR r.finalize_ctx->>'root_run_id' = :root)"),
                {"root": root}).scalar() or 0
        return max(int(marked), int(said))
    except Exception:  # noqa: BLE001 — the field count still bounds it
        _log_caught(logger)
        return 0


def _auto_retry_limits(settings) -> tuple[int, int]:
    tries = getattr(settings, "build_auto_retries", 2)
    backoff = getattr(settings, "build_auto_retry_backoff_seconds", 30)
    try:
        tries = max(0, int(2 if tries is None else tries))
    except (TypeError, ValueError):
        tries = 2
    try:
        backoff = max(0, int(30 if backoff is None else backoff))
    except (TypeError, ValueError):
        backoff = 30
    return tries, backoff


from .build_failure import spent_words as _spent_words  # noqa: E402 — one sentence, everywhere


def _retry_after_infra_failure(engine, settings, jobs, run_id: str, project_id: str,
                               fctx: dict, result: dict) -> dict:
    """A BUILD THAT DIED OF BOSS, NOT OF ITS CODE, IS RETRIED BY BOSS — BOUNDED, WITH BACKOFF.

    crun_966aa44e ran an hour and then failed `infra` on a permission error in BOSS's own
    bookkeeping; the operator's only way on was to notice and press Retry. A failure_class=infra
    run now starts a new attempt in the same lineage (retry_code_task: the branch's work, the
    approved design and the completed stages are carried), and the workflow step that waited on
    it follows the new attempt. Up to `build_auto_retries` (default 2) such attempts, each queued
    after a backoff (`build_auto_retry_backoff_seconds`, doubled per try), each said once on the
    build's activity (code_task.auto_retried). Once they are spent the build stays failed with a
    plain sentence of what BOSS did (AUTO_RETRY_SPENT_WORDS) — never a question.
    recipe-box (2026-11-18): crun_6883ec7c died on BOSS's git-index bug and the retry was
    withheld for want of a grant the person had in fact given (identity.consent same_build).
    Never raises; the failure it was given is returned unchanged when no retry starts."""
    # COUNTED FROM THE LINEAGE, NOT FROM A FIELD ON THIS RUN (stranger test r6, 2026-11-18: one
    # press made 15 failed builds ~7 s apart — the counter was written after the next attempt
    # was queued, so a fast-failing attempt read 0 and started its own "first" retry).
    with _lineage_lock(engine, run_id, fctx):
        return _retry_after_infra_failure_locked(engine, settings, jobs, run_id, project_id,
                                                 fctx, result)


@contextlib.contextmanager
def _lineage_lock(engine, run_id: str, fctx: Optional[dict]):
    """ONE AUTOMATIC-RETRY DECISION PER LINEAGE AT A TIME (review of #227, LOW): two attempts of
    one lineage failing at the same instant could both read count n. A session advisory lock on
    the lineage root, held across the count and the enqueue; best effort (no lock off Postgres)."""
    conn = None
    key = str((fctx or {}).get("root_run_id") or run_id)
    try:
        conn = engine.connect()
        key = str(conn.execute(sql(
            "SELECT COALESCE(finalize_ctx->>'root_run_id', id) FROM code_task_runs "
            "WHERE id = :r"), {"r": run_id}).scalar() or key)
        conn.execute(sql("SELECT pg_advisory_lock(hashtext(:k))"), {"k": f"auto_retry:{key}"})
    except Exception:  # noqa: BLE001 — no lock, the hard cap still bounds it
        if conn is not None:
            conn.close()
        conn = None
    try:
        yield
    finally:
        if conn is not None:
            try:
                conn.execute(sql("SELECT pg_advisory_unlock(hashtext(:k))"),
                             {"k": f"auto_retry:{key}"})
            finally:
                conn.close()


def _retry_after_infra_failure_locked(engine, settings, jobs, run_id: str, project_id: str,
                                      fctx: dict, result: dict) -> dict:
    made = max(auto_retries_made(fctx), lineage_auto_retries(engine, run_id, fctx))
    tries, backoff = _auto_retry_limits(settings)
    tries = min(tries, AUTO_RETRY_HARD_CAP)
    if tries <= 0:
        return {**result, "auto_retry": "off",
                "next_step": "Automatic retries are off on this install; press Retry."}
    if made >= tries:
        return {**result, "auto_retry": "not_again",
                "next_step": _spent_words(made)}
    from .code_task_service import RetryNeedsPerson, retry_code_task

    try:
        # AS BOSS, UNDER THE PERSON'S GRANT, OR NOT AT ALL (retry_code_task(automatic=True)):
        # crun_da5f6f72 was started bare and refused at once, "No one's authority covers this
        # build", because the worker's own key was the caller. Now the attempt carries the grant
        # the person gave the failed build, or is not started and the build stays failed with
        # Retry for a person.
        attempt = made + 1
        delay = backoff * (2 ** made)
        # THE COUNT AND THE NOT-BEFORE ARE WRITTEN WITH THE NEW ATTEMPT'S ROW AND JOB, in the one
        # transaction that queues it: the worker can never take it before its backoff, nor read
        # a count of zero.
        retried = retry_code_task(engine, settings, jobs, run_id, automatic=True,
                                  platform_retry=True, auto_retry_attempt=attempt,
                                  run_after_seconds=delay)
        if retried.get("delivery_only"):
            return {**result, **retried}               # the same run, delivered (or not) in place
        new_id = str(retried.get("run_id") or "")
        with _transaction(engine) as c:
            emit_event(c, project_id, "code_task.auto_retried", "boss", "code_task_run", run_id,
                       {"retry_run_id": new_id, "attempt": attempt, "of": tries,
                        "after_seconds": delay,
                        "why": f"the build stopped on a BOSS platform error, not on its code; "
                               f"BOSS is retrying it (try {attempt} of {tries}), resuming its "
                               "saved work"})
        return {**result, "auto_retry_run_id": new_id, "auto_retry_attempt": attempt}
    except RetryNeedsPerson as withheld:
        try:
            with _transaction(engine) as c:
                # THE CARD ASKS FOR AN OK, NOT A FIX (build_failure.needs_ok_words): no grant the
                # person gave covers another attempt (a follow-up under a "this build only"
                # grant), so one consent press retries it.
                c.execute(sql("UPDATE code_task_runs SET finalize_ctx = "
                              "COALESCE(finalize_ctx,'{}'::jsonb) || "
                              "jsonb_build_object('auto_retry_needs_ok', true) WHERE id=:id"),
                          {"id": run_id})
                emit_event(c, project_id, "code_task.auto_retry_withheld", "boss",
                           "code_task_run", run_id, {"why": str(withheld)[:300]})
        except Exception:  # noqa: BLE001
            _log_caught(logger)
        return {**result, "auto_retry": "needs_person", "next_step": str(withheld)}
    except Exception as exc:  # noqa: BLE001 — the original failure stands
        _log_caught(logger)
        try:
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.auto_retry_failed", "boss",
                           "code_task_run", run_id,
                           {"error": f"{type(exc).__name__}: {exc}"[:300]})
        except Exception:  # noqa: BLE001
            _log_caught(logger)
            pass
        return {**result, "auto_retry": "refused",
                "next_step": "BOSS could not retry this build automatically; press Retry."}


def _run_iac_lane(settings: Settings, *, files: dict[str, str], workdir) -> IacVerifyResult:
    """IaC verify lane (spec 05 §3.2 / T3) over the produced diff. Local substrate
    (workdir set): verify the existing sandbox checkout in place. Micro-VM substrate
    (workdir=None): materialize the accumulated diff into a host temp dir and verify
    there — the sandbox guest image ships no terraform/tofu toolchain, so this one
    verification runs host-side. TODO(spec 05 Open Decision #7): bundle a provider
    mirror + IaC binaries into the sandbox image so the lane runs guest-side like the
    test stages."""
    if workdir is not None:
        return run_iac_verify_lane(workdir, settings, files=files)
    import tempfile
    with tempfile.TemporaryDirectory(prefix="boss-iac-") as td:
        base = Path(td)
        for path, content in files.items():
            rel = Path(path)
            if rel.is_absolute() or ".." in rel.parts:
                continue  # never write outside the scratch checkout
            fp = base / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")
        return run_iac_verify_lane(base, settings, files=files)


def _iac_gates(result: IacVerifyResult) -> dict[str, bool]:
    """Per-step iac_* gates + the iac_verify rollup for the fail-closed final gate.
    Skipped steps (the plan-live placeholder) record no gate — they carry a reason in
    the evidence instead."""
    gates = {f"iac_{s.step}": s.ok for s in result.steps if not s.skipped}
    gates["iac_verify"] = result.ok
    return gates


# --------------------------------------------------------------------------- #
#  Stage prompts                                                              #
# --------------------------------------------------------------------------- #
# Infrastructure persona (spec 05 §3.2 / T4): appended to the qa/impl/solo prompts
# when the task is an IaC task (is_iac_task). Guidance only — the stage mechanics
# (tests-first, frozen tests, authoritative re-run) are unchanged; the authoritative
# Terraform verification is the T3 IaC verify lane.
_IAC_GUIDANCE = (
    "\nINFRASTRUCTURE ROLE — this is an Infrastructure-as-Code (Terraform) task. "
    "Additional rules for any .tf/.tfvars/.hcl you write:\n"
    "- Pin provider versions: a `required_providers` block with explicit version "
    "constraints (and `required_version`) in versions.tf.\n"
    "- NO hardcoded credentials or secret literals anywhere. Secrets enter only as "
    "variables marked `sensitive = true`, resolved via SecretRef-style indirection "
    "supplied by the operator at apply time.\n"
    "- Least-privilege IAM: never `*` actions with `*` resources; scope every policy "
    "to the specific actions and ARNs the module needs.\n"
    "- Prefer `for_each` over `count` so resource addresses stay stable.\n"
    "- Declare every variable in variables.tf with a `type` and `description`; expose "
    "outputs in outputs.tf.\n"
    "- Do NOT write a remote-backend block (`backend \"...\" {}`) — backend config is "
    "operator-owned, and validation runs with -backend=false.\n"
    "- Write files terraform fmt-clean (canonical 2-space HCL formatting); the fmt "
    "gate fails otherwise.\n"
)

# QA-stage reframing for pure-Terraform work: there is no Python module-under-test to
# import, so the unittest suite asserts on module STRUCTURE; the executable Terraform
# verification (fmt/validate/lint/security-scan/plan-dry) is the T3 iac_verify lane,
# which runs separately and gates the run.
_IAC_QA_GUIDANCE = (
    "\nIaC TASK NOTE: the deliverable is Terraform, so there is no Python module-under-"
    "test to import. Author stdlib `unittest` tests that assert on the MODULE STRUCTURE "
    "instead: read the .tf/.tfvars files as text (or parse .tf.json with the json "
    "module) and assert that the expected files exist, required variables/outputs are "
    "declared, provider versions are pinned, and no secret literals appear. The "
    "authoritative Terraform verification (fmt, validate, lint, security scan, plan) "
    "is BOSS's separate IaC verify lane — do not shell out to terraform yourself.\n"
)


def _applied_connector(engine, run: dict):
    """The manifest of the CONNECTOR this build applies, or None (no template, or not a
    connector, or it cannot be read)."""
    from ..templates import gate as template_gate
    from ..templates.manifest import validate_manifest

    try:
        with _transaction(engine) as c:
            applied = template_gate.applied_template(c, run)
        if not applied or applied.get("error"):
            return None
        manifest = validate_manifest(dict(applied.get("manifest") or {}))
        return manifest if manifest.item_kind == "connector" else None
    except Exception:  # noqa: BLE001 — not known as a connector: the build runs as stored
        _log_caught(logger)
        return None


def _connector_files(engine, run: dict) -> list[str]:
    """The paths of the applied CONNECTOR's own files ([] otherwise): pre-tested in the
    connector's tier, so never a mutation target (mutation_probe.targets)."""
    from ..templates import gate as template_gate

    if _applied_connector(engine, run) is None:
        return []
    try:
        with _transaction(engine) as c:
            applied = template_gate.applied_template(c, run) or {}
        return sorted(str(p) for p in (applied.get("files") or {}))
    except Exception:  # noqa: BLE001 — unknown files: every source file stays a target
        _log_caught(logger)
        return []


def _connector_probe_paths(engine, run: dict) -> list[str]:
    """The GET routes the serve proof probes for an applied CONNECTOR ([] otherwise)."""
    from ..templates import gate as template_gate

    manifest = _applied_connector(engine, run)
    return template_gate.probe_paths(manifest) if manifest is not None else []


def connector_build_input(engine, run: dict, instructions: str, criteria) -> tuple[str, list]:
    """THE ONE CONNECTOR POLICY at run time (templates.connector_policy): a build that applies a
    connector runs with the policy in its brief and wiring criteria, never "the template's tests
    pass", whatever its stored spec says (a retry of a build started before the policy). Every
    seat reads these two through _ctx_block, so the implementer, QA and every reviewer judge
    against the same thing. Anything else is returned unchanged."""
    from ..templates import connector_policy

    manifest = _applied_connector(engine, run)
    if manifest is None:
        return instructions, list(criteria or [])
    return connector_policy.normalize(instructions, criteria, manifest.routes)


def _app_run_declarations(engine, run: dict) -> tuple[dict, dict]:
    """(what the app's templates declare, the values a person bound for its `build` environment)
    for the app-start proof (templates.run_env). The proof reads the app's own files itself.
    Never raises: with nothing known the proof still reads boss.deploy.yaml and .env.example."""
    from ..templates import gate as template_gate
    from ..templates.run_env import app_needs
    from ..templates.secrets import values_for_env

    try:
        with _transaction(engine) as c:
            applied = template_gate.applied_template(c, run)
            if applied and not applied.get("error"):
                app_key = applied.get("app_key")
                needs = app_needs(c, project_id=run["project_id"], app_key=app_key,
                                  manifests=[applied.get("manifest") or {}])
            else:
                # No template: the app's own files declare its names (the proof reads them), and
                # a value a person set for one of them (secrets.deploy_value_spec allows build
                # for an app-declared name) is still this build's.
                from ..app_links.service import app_index

                app_key = app_index(c, run["project_id"])[0].get(str(run.get("id")))
                needs = {}
            org = c.execute(sql("SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
                                "WHERE p.id = :p"), {"p": run.get("project_id")}).scalar()
            bound: dict = {}
            if org and app_key:
                bound, _withheld = values_for_env(c, org_id=org, project_id=run["project_id"],
                                                  app_key=app_key, env="build")
            return needs, bound
    except Exception:  # noqa: BLE001
        _log_caught(logger)
        return {}, {}


def _precheck_app_env(engine, run: dict, root, changed: list, *, app_map: Any = None,
                      require_map: bool = False) -> Optional[dict]:
    """Run the pre-check's app_env checks on the build's tree and record them as
    `code_task.precheck_app_env` (services.workflow_precheck). Resolves the app directory via
    the canonical App Map (BOSSAPP-555) rather than ad-hoc root fallbacks. Never raises."""
    from pathlib import Path as _Path

    from ..templates import gate as template_gate
    from . import app_map as _app_map, workflow_precheck
    from .verification_target import app_scope

    try:
        base = _Path(str(root))
        spec = (run or {}).get("spec") if isinstance((run or {}).get("spec"), dict) else {}
        fctx = (run or {}).get("finalize_ctx") if isinstance((run or {}).get("finalize_ctx"), dict) else {}
        resolved = _app_map.resolve_for_stage(
            base,
            app_map=app_map,
            run=run,
            spec=spec,
            finalize_ctx=fctx,
            app_id=app_scope(spec, fctx),
            changed=[str(c) for c in (changed or [])],
            require_map=require_map,
        )
        if resolved.path is None:
            refused = {
                "ok": False,
                "status": "refused",
                "reason": resolved.refusal or _app_map.NO_MAP_REFUSAL,
                "source": resolved.source,
            }
            with _transaction(engine) as c:
                emit_event(c, run["project_id"], "code_task.precheck_app_env", "boss",
                           "code_task_run", run["id"], refused)
            return refused
        app_dir = resolved.path
        with _transaction(engine) as c:
            applied = template_gate.applied_template(c, run) or {}
            found = workflow_precheck.app_env_on_tree(
                c, None, project_id=run["project_id"],
                app_key=(applied.get("app_key") if not applied.get("error") else None),
                app_dir=app_dir)
            emit_event(c, run["project_id"], "code_task.precheck_app_env", "boss",
                       "code_task_run", run["id"], found)
        return found
    except Exception:  # noqa: BLE001 — a check that cannot run says nothing; the proof still runs
        _log_caught(logger)
        return None


def _template_gates(engine, run: dict, sandbox, *, root, cwd, changed_files: dict,
                    tests_passed: bool, use_microvm: bool, stack_plan=None,
                    serve: Optional[dict] = None) -> Optional[dict]:
    """THE TEMPLATE HOOK (APP_TEMPLATES_AND_SECURITY_LOOP.md §2.3, stream S2; the one function this
    file holds for F2, coordinated with S1's toolchain code).

    A build started by POST /v1/templates/{id}/apply carries `input.template` on its workflow
    run. For such a build this ADDS two mechanical gates to the ones every build runs (it never
    replaces one, S2.1): `template_tests` (the template's own test command for the stack, run in
    this sandbox, at least `min_tests` passing in its JUnit report, and its test files in the
    diff) and `no_committed_secrets` (the secret scan over the diff, including the values the
    app's build bindings hold). Returns {"gates": {...}, "evidence": {...}} or None for a build
    that applies no template. Fails CLOSED: any error reading the template is a failed gate."""
    from ..templates import gate as template_gate
    from . import workspace_perms as _wsp

    # The template's junit report is written by the run's uid; BOSS reads it next.
    _wsp.normalize(root)

    try:
        with _transaction(engine) as c:
            applied = template_gate.applied_template(c, run)
    except Exception as exc:  # noqa: BLE001 — never let a lookup error pass the gate
        _log_caught(logger)
        return {"gates": {"template_tests": False, "no_committed_secrets": False},
                "evidence": {"template_error": f"{type(exc).__name__}: {exc}"[:300]}}
    if applied is None:
        return None
    if applied.get("error"):
        return {"gates": {"template_tests": False, "no_committed_secrets": False},
                "evidence": {"template": {k: applied.get(k) for k in ("id", "key", "version", "digest")},
                             "template_error": applied["error"]}}
    bound: dict = {}
    try:
        from ..templates.secrets import values_for_env

        with _transaction(engine) as c:
            org = c.execute(sql("SELECT w.org_id FROM projects p JOIN workspaces w ON w.id = p.workspace_id "
                                "WHERE p.id = :p"), {"p": run.get("project_id")}).scalar()
            if org and applied.get("app_key"):
                bound, _withheld = values_for_env(c, org_id=org, project_id=run["project_id"],
                                                  app_key=applied["app_key"], env="build")
    except Exception:  # noqa: BLE001 — the scan still runs on every common format
        _log_caught(logger)
        bound = {}

    import contextlib as _contextlib

    session_env: dict = {}
    backend_note: dict = {}
    with _contextlib.ExitStack() as held:
        # A MULTI-SERVICE APP: the template's tests run in the service of the template's stack
        # (the FastAPI backend, not the app directory a Playwright harness sat in), with that
        # backend STARTED and its URL in BOSS_BACKEND_URL / BACKEND_URL.
        if stack_plan is not None and not use_microvm:
            service = stack_plan.service_for(str(applied.get("stack") or ""))
            if service is not None:
                cwd = stack_plan.dir_of(service)
            if tests_passed and stack_plan.backend is not None:
                from .stack_verify import BackendDidNotStart, backend_running

                _needs, _bound = _app_run_declarations(engine, run)
                try:
                    session = held.enter_context(backend_running(
                        stack_plan, needs=_needs, bound=_bound, path="template_gate"))
                    session_env = session.env()
                    backend_note = {"backend_url": session.url, "backend_command": session.command,
                                    "backend_start": (session.record.get("backend")
                                                      or {}).get("start")}
                except BackendDidNotStart as exc:
                    backend_note = {"backend_error": str(exc)[:1500], "backend_start": exc.record}

        def _run(command: str, where) -> object:
            if session_env:
                from .stack_verify import run_in

                return run_in(sandbox, command, Path(where), env=session_env)
            return sandbox.run(command, cwd=str(where))

        result = template_gate.evaluate(
            template=applied, files=applied.get("files") or {}, changed=changed_files,
            cwd=None if use_microvm else Path(cwd), run_command=None if use_microvm else _run,
            bound_values=bound, tests_passed=bool(tests_passed),
            substrate="microvm" if use_microvm else "local", serve=serve)
    if backend_note and isinstance(result.evidence.get("template_tests"), dict):
        result.evidence["template_tests"].update(backend_note)
    return {"gates": result.gates, "evidence": result.evidence}


def pg_json(value) -> str:
    """JSON Postgres will store: no NUL. A build's context can carry file text, and one NUL
    in it ("\\u0000 cannot be converted to text") crashed the Notes Lite check's final write,
    turning a clean fail-closed stop into a pipeline exception."""
    def _clean(v):
        if isinstance(v, str):
            return v.replace("\x00", "")
        if isinstance(v, dict):
            return {_clean(k): _clean(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [_clean(x) for x in v]
        return v

    return json.dumps(_clean(value), default=str)


#: Whether a task's context block carries the service standards, sticky per task once any
#: stage asked, so every stage of one build renders the SAME bytes (_ctx_block). In the database
#: (shared_state, BOSSAPP-1641): a stage run by another API worker process renders them too.
_CTX_SERVICE_KEY = "governed.ctx_service:"
_CTX_SERVICE_TTL_S = 7 * 24 * 3600.0


def _ctx_service_sticky(key: tuple, asked: bool) -> bool:
    import hashlib

    from .. import shared_state

    digest = hashlib.sha256(json.dumps(key).encode("utf-8")).hexdigest()[:32]
    try:
        if asked:
            if not shared_state.get(_CTX_SERVICE_KEY + digest):
                shared_state.put(_CTX_SERVICE_KEY + digest, True, ttl=_CTX_SERVICE_TTL_S)
            return True
        return bool(shared_state.get(_CTX_SERVICE_KEY + digest))
    except Exception:  # noqa: BLE001 — unknown: the stage's own ask decides (a cache miss at worst)
        return asked


def _ctx_block(title, instructions, criteria, *, service: bool = False) -> str:
    """Identical task-context preamble for EVERY pipeline stage — byte-identical on
    purpose. The model API's prompt cache is keyed on the request prefix, so stages
    launched back-to-back (within the cache TTL) re-READ this block from cache instead
    of cold-ingesting it in each fresh session. Keep all stage-specific text AFTER it.

    `service` used to make the block differ BY STAGE (QA and implement passed True for a
    served app, the reviewers False), so the shared prefix broke at the standards line. Once
    any stage of a task asks for the service standards, every later stage of the same task
    gets them too (code_agent.SHARED_CONTEXT_START puts the block in the system prompt)."""
    key = (str(title or ""), str(instructions or ""), tuple(str(c) for c in (criteria or [])))
    sticky = _ctx_service_sticky(key, bool(service))
    return _render_ctx_block(title, instructions, criteria, service=sticky)


def _render_ctx_block(title, instructions, criteria, *, service: bool = False) -> str:
    crit = "\n".join(f"- {c}" for c in criteria or []) or "- (none specified)"

    # Standards the PLATFORM requires, as distinct from the ones `_standards_prompt` infers by
    # reading the repo. An agent cannot discover "expose /metrics in this shape" from a codebase
    # that has never done it, so BOSS has to say so — otherwise the rule lives in whichever
    # task's prose someone remembered to write it into, which is exactly what happened with the
    # first instrumented app.
    #
    # Added HERE rather than to one stage because a standard read only during design is
    # forgotten by the time code is written; this block is shared verbatim by every stage, and
    # stays byte-identical across them, so the prompt cache is unaffected.
    from .platform_standards import platform_standards

    # WHAT BOSS IS BUILDING, NOT WHAT THE BRIEF HAPPENS TO SAY.
    #
    # `applies_to` keyword-matches the prose for "http", "api", "service", "port". Real briefs
    # are written in product language — "Build an incident timeline builder for an on-call
    # engineer" — and match none of them. Checked against the directives BOSS has actually
    # built from, it fired on ZERO of them: HookWatch, Vendor-Status-Watcher, the incident
    # timeline builder, the docs freshness board. So the observability standard has been
    # silently absent from every app the platform ever shipped, which is exactly why three of
    # them reached a host with no /metrics and the monitoring page linked to dashboards for
    # data nobody was collecting.
    #
    # The pipeline knows: `web_app_build` is set before any of this runs, and a web app BOSS
    # deploys is a thing BOSS scrapes. Passing that in makes the rule apply because of what is
    # being built, not because of a word somebody used. The prose check stays as the fallback
    # for callers that genuinely do not know.
    standards = platform_standards(f"{title}\n{instructions}", force=service)
    # WHAT THE OPERATOR SAID TO BUILD AGAINST. In the shared preamble for the same reason the
    # standards are: material read only at design time is forgotten by the time code is
    # written, and this block is byte-identical across stages so the prompt cache is unaffected.
    from .platform_standards import reference_material

    references = reference_material()
    # HOW BOSS WORKS, for a build stage (agent_baseline.BUILD_PRIMER): static, and first after
    # the header, so it is the same bytes for every task's stages as well as one task's.
    from .agent_baseline import BUILD_PRIMER

    # THE AGENT THIS BUILD RUNS AS (BOSSAPP-1585): its boundaries and work instructions, held
    # once per run (`_hold_agent_setup`); "" when it runs as no agent.
    from .agent_instructions import build_block as _agent_setup_block

    agent_block = _agent_setup_block()
    # THE TEMPLATE A/B's RUN-TIME SEAM (BOSSAPP-1579, harness_bench/arms.py): the benchmark's
    # arm text, sent with every stage's model call. Empty unless the harness benchmark set it
    # for the build it is running in its own process: an install never sets it.
    from ..harness_bench.arms import active_block as _bench_arm_block

    arm_block = _bench_arm_block()
    return (
        "=== TASK CONTEXT (shared verbatim across all pipeline stages) ===\n"
        f"{BUILD_PRIMER}"
        f"TASK: {title}\n\n{instructions}\n\nACCEPTANCE CRITERIA:\n{crit}\n"
        f"{standards}{references}{agent_block}{arm_block}\n"
        "=== END TASK CONTEXT ===\n\n"
    )


def _hold_agent_setup(engine, project_id: str, run_id: str, spec: Optional[dict]) -> None:
    """Hold the setup of the agent this governed build runs as (agent_instructions.for_build,
    the one composition the solo path uses too) for `_render_ctx_block`, and record on the run
    which definition and documents it ran under. A build that runs as no agent holds nothing
    (and clears what a previous run on this thread held). Never fails the build."""
    from .agent_instructions import hold_for_build

    role = str((spec or {}).get("role_key") or "").strip()
    try:
        with engine.begin() as c:
            meta = hold_for_build(c, project_id, role or None)
            if meta:
                c.execute(sql("UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, "
                              "'{}'::jsonb) || jsonb_build_object('ran_as_instructions', "
                              "CAST(:m AS JSONB)) WHERE id = :id"),
                          {"m": json.dumps(meta), "id": run_id})
    except Exception:  # noqa: BLE001 — a build must not fail over its agent's optional text
        _log_caught(logger)


#: The test author writes no credential literal. BOSS's no_committed_secrets gate scans tests too,
#: and the coder may not edit them, so a password the QA stage typed into a fixture blocked every
#: repair round of the HelpDesk build (crun_b4613dcf: 8 findings, all in tests).
_NO_SECRETS_IN_TESTS = (
    "- NEVER write a password, token, API key or secret as a literal in a test or fixture. "
    "Generate it at run time (crypto.randomUUID(), secrets.token_urlsafe()) or read it from an "
    "environment variable the test harness sets for itself (e.g. process.env.DEMO_PASSWORD ?? "
    "a value generated once per run). BOSS blocks any committed secret-looking literal, in tests "
    "too, and the implementer is not allowed to edit your tests.\n"
)


#: The most test cases a build writes when the project sets no build_test_budget.
TEST_BUDGET_DEFAULT = 20

#: One test case, per language: JS/TS it()/test(), Python def test_, JVM @Test, Go func Test.
_TEST_CASE_RE = re.compile(
    r"^\s*(?:(?:it|test)(?:\.(?:only|skip|concurrent|each\s*\([^\n]*?\)))?\s*\(\s*[`'\"]"
    r"|(?:async\s+)?def\s+test_\w*\s*\("
    r"|@Test\b"
    r"|func\s+Test\w*\s*\()",
    re.MULTILINE)


def test_budget(criteria, budget: Optional[int] = None) -> int:
    """The most test cases this build writes: 1-3 per acceptance criterion and 3 edge cases,
    never more than the project's budget (build_test_budget, default 20), however long the brief.
    A HelpDesk-size brief's suite grew with the brief: 76 KB of tests and 27.6 minutes of
    write_tests, then 81 minutes of implement making them all pass."""
    from .build_scope import MORE_TESTS_BUDGET_FACTOR, more_tests_light, more_tests_pass

    n = max(1, len([c for c in (criteria or []) if str(c).strip()]))
    cap = int(budget or TEST_BUDGET_DEFAULT)
    if more_tests_pass():
        # Pass 2 adds coverage: twice pass 1's budget, not sized to the criteria. A light pass
        # (a hotfix's regression tests) gets pass 1's budget.
        return max(1, cap if more_tests_light() else cap * MORE_TESTS_BUDGET_FACTOR)
    return max(1, min(cap, 3 * n + 3))


def count_test_cases(root: Path, files) -> int:
    """Test cases in `files` (repo-relative), counted by BOSS, not reported by the model."""
    total = 0
    for rel in files or []:
        try:
            text = (Path(root) / rel).read_text(errors="ignore")
        except OSError:
            continue
        total += len(_TEST_CASE_RE.findall(text))
    return total


def budget_files(test_files, preexisting, *, placed=(), scope=None) -> list[str]:
    """The test files the TEST BUDGET counts: the ones THIS build wrote (not pre-existing in the
    tree, not a template's placed tests), inside the app's own directory (`scope`). The repo's
    existing tests, of this app or any other, are never counted and never trimmed."""
    from .verification_target import in_app_scope

    before, held = set(preexisting or ()), set(placed or ())
    return [p for p in dict.fromkeys(test_files or ())
            if p not in before and p not in held and in_app_scope(p, scope)]


def _test_budget_trim_prompt(written: int, cap: int, files=()) -> str:
    """The test author's one trim turn when its suite is over the budget (resumed session). It
    names the files it may trim — the ones this build wrote — and nothing else."""
    listing = "".join(f"  - {p}\n" for p in list(files)[:40])
    return (
        f"--- TEST BUDGET ---\nBOSS counted {written} test cases in the files you wrote"
        + (f":\n{listing}" if listing else "; ")
        + f"this build's hard limit is {cap}. Delete the lowest-priority cases until at most {cap} "
        "remain: keep one per acceptance criterion first, then the riskiest behaviour; drop "
        "duplicates, variations of one case and edge cases first. Edit ONLY the files listed; "
        "never edit or delete any other test file (the repository's existing tests are not "
        "yours to trim); do not add cases. End with the updated `TEST PLAN:`.\n")


def _test_scope_clause(criteria, budget: Optional[int] = None) -> str:
    """QA's tests are SIZED to what was asked, and start with a plan the implementer gets.

    The Notes Lite check (crun_3a39cd19) wrote 34,564 tokens of tests for a three-criterion
    notes app. Over-specified tests (exact wording, internals, extras nobody asked for) are what
    the implementer then failed to satisfy for four rounds. One to three tests per criterion and
    a few edge cases is a suite a build can pass; the plan makes the contract explicit up front.
    The cap (test_budget) never grows past the project's budget, and BOSS counts afterwards.
    """
    from .build_scope import more_tests_pass

    n = max(1, len([c for c in (criteria or []) if str(c).strip()]))
    cap = test_budget(criteria, budget or get_llm_context().get("test_budget"))
    if more_tests_pass():
        # PASS 2 (two_pass): the P0/P1 suite exists and passes; this pass is P2 coverage.
        scope = (
            f"- At most {cap} NEW test cases, all P2: edge cases, error paths, input validation, "
            "API contracts (status codes, response shapes), and browser tests only where the "
            "task asked for them. Pass 1's P0/P1 tests stay as they are; do not duplicate "
            "them.\n")
    else:
        # PASS 1: only the critical paths, labelled, so the More tests pass knows what is left.
        scope = (
            f"- At most {cap} test cases in total, ONLY the critical paths, each named with its "
            "priority: P0 = the app starts, sign-in/authorization, the core happy path; P1 = "
            "the main path of each requested feature. One per acceptance criterion "
            f"({n} given) FIRST. "
            "No P2 (edge cases, error paths, contract detail): a More tests pass on this branch "
            "adds those after the PR and preview.\n")
    return (
        "\nTEST SCOPE (mandatory; BOSS counts the cases and trims a suite that is over):\n"
        + scope +
        # A HelpDesk-lite suite passed for BOSS and failed for every reviewer: one test promoted
        # the seeded customer to agent and never put it back, so a second run (and any other
        # file order) failed 4 tests, and the implementer may not edit tests to fix it.
        "- Tests are independent of order and of each other: a test that changes shared state "
        "(a seeded user's role, a shared row) creates its own records or restores what it "
        "changed. The suite must pass when run twice in a row against the same database.\n"
        "- Test only behaviour the task or its criteria STATE, through public interfaces (HTTP "
        "responses, exported functions, visible DOM). Never exact copy text, CSS, internal names, "
        "timing, or anything the task did not ask for.\n"
        "- No test infrastructure the task did not ask for (no browser suite, metrics or extra "
        "services unless the task names them).\n"
        "- START your final reply with `TEST PLAN:` and one line per test: "
        "`<file>::<test name> -> <criterion>`. The implementer receives this plan.\n"
    )


def _test_plan_note(qa_summary: str) -> str:
    """The QA plan, handed to the implementer before it writes code."""
    text = str(qa_summary or "")
    at = text.find("TEST PLAN:")
    if at < 0:
        return ""
    plan = text[at:at + 3000].strip()
    return ("\n\nTHE TESTS YOU MUST MAKE PASS (QA's plan, agreed before any code):\n" + plan
            + "\nImplement exactly what these need, and nothing the task did not ask for.\n")


def _deferred_e2e_note() -> str:
    """Browser tests the brief asked for go to the More tests pass (build_scope)."""
    from .build_scope import deferred_note

    return deferred_note()


def _wants_e2e() -> bool:
    """Browser/e2e tests only when the task asked for them (build_scope)."""
    from .build_scope import wants_e2e

    return wants_e2e(True)


def _qa_prompt(title, instructions, criteria, test_cmd, *, iac=False, web=False, app_root=None,
               stack_note=""):
    service = bool(web or app_root)
    if stack_note:
        # A MULTI-SERVICE APP: each service's tests in its own toolchain, browser tests in the
        # front end — never a JS harness at the root of a Python app (crun_78d197f7614f40f38993).
        return (
            _ctx_block(title, instructions, criteria, service=True)
            + "You are a QA engineer for an app made of a backend and a web front end. Your ONLY "
            "job is to author the tests BOSS will run, BEFORE the implementation exists.\n\n"
            "RULES:\n"
            "- Backend tests in the backend's own test framework, inside the backend's "
            "directory. Browser (Playwright) e2e specs inside the front end's e2e/ directory, "
            "driving the real UI against the started backend.\n"
            "- You MAY create what a test runner needs to find the tests: the front end's "
            "package.json scripts and playwright.config, the backend's test dependencies.\n"
            "- Do NOT create the product implementation.\n"
            f"- Do NOT run anything and do NOT commit. (BOSS will run: {test_cmd}.)\n"
            "- End with a one-line summary of the cases you wrote.\n"
            + _metrics_tests_clause(title, instructions, service=True)
            + _test_scope_clause(criteria) + _deferred_e2e_note() + _KEEP_MONITORING
            + (_IAC_GUIDANCE + _IAC_QA_GUIDANCE if iac else "")
            + stack_note
        )
    if web:
        scope = f"`{app_root}/`" if app_root else "the app directory"
        return (
            _ctx_block(title, instructions, criteria, service=service)
            + "You are a QA engineer for a web application. Your ONLY job is to author tests "
            "that the authoritative `npm run verify` command will actually run.\n\n"
            "RULES:\n"
            + (f"- Write JS/TS API tests and a Playwright/e2e spec under {scope}. "
               "Prefer `tests/` and `e2e/` inside that app.\n" if _wants_e2e() else
               f"- Write JS/TS tests under {scope} (prefer `tests/`), with the test tools the "
               "task names. No browser/Playwright suite: the task did not ask for one.\n")
            + "- Do NOT write Python unittest files. Do NOT put tests at the monorepo root.\n"
            "- Do NOT edit sibling apps or repo-root tests that belong to other products.\n"
            f"- You MAY add `{app_root or '.'}/package.json` scripts "
            "(verify, test:api, test:e2e, typecheck, lint, build, healthcheck) if they are missing.\n"
            "- Do NOT create the product implementation.\n"
            f"- Do NOT run anything and do NOT commit. (BOSS will run `{test_cmd}` inside {scope}.)\n"
            "- End with a one-line summary of the cases you wrote.\n"
            + _NO_SECRETS_IN_TESTS + _metrics_tests_clause(title, instructions, service=service)
            + _test_scope_clause(criteria) + _deferred_e2e_note() + _KEEP_MONITORING
            + (_IAC_GUIDANCE + _IAC_QA_GUIDANCE if iac else "")
        )
    return (
        _ctx_block(title, instructions, criteria, service=service)
        + "You are a QA engineer. Your ONLY job is to author tests for the task above, BEFORE any "
        "implementation exists.\n\n"
        "RULES:\n"
        "- Create test file(s) ONLY, using the stdlib `unittest` module (e.g. `test_<thing>.py`).\n"
        "- Do NOT create or modify any implementation/source file. Import the module-under-test by "
        "its intended name even though it does not exist yet.\n"
        "- Cover: happy path, the most likely failure, boundary/edge cases, and validation/error paths.\n"
        f"- Do NOT run anything and do NOT commit. (BOSS will run `{test_cmd}`.)\n"
        "- End with a one-line summary of the cases you wrote.\n"
        + _NO_SECRETS_IN_TESTS + _metrics_tests_clause(title, instructions, service=service)
        + _test_scope_clause(criteria) + _deferred_e2e_note() + _KEEP_MONITORING
        + (_IAC_GUIDANCE + _IAC_QA_GUIDANCE if iac else "")
    )


def _metrics_tests_clause(title: str, instructions: str, *,
                          service: bool = False) -> str:
    """QA's share of the observability standard, for anything that serves traffic.

    The standard told the BUILDER what to expose and said rendering "must be testable". Nothing
    then tested it, and a standard no stage verifies is a suggestion: three apps reached a host
    with a monitoring page linking to dashboards for metrics nobody had checked existed.

    Same `applies_to` gate as the standard itself, so a CLI tool or a library is not asked for
    an endpoint it has no reason to have.
    """
    from .build_scope import wants_ops
    from .platform_standards import METRICS_TEST_REQUIREMENT, applies_to

    if not wants_ops(bool(service or applies_to(f"{title}\n{instructions}"))):
        return ""
    return "\n\n" + METRICS_TEST_REQUIREMENT + "\n"


def _monitoring_removals(spec: Optional[dict]) -> Optional[list[str]]:
    """The monitoring entries a change ABOUT monitoring was asked to remove, as its spec names
    them (monitoring_guard.entries' names). Every other removal is undone at the PR."""
    got = (spec or {}).get("monitoring_removals") if isinstance(spec, dict) else None
    return [str(x) for x in got] if isinstance(got, list) else None


def _run_declaration_rule() -> str:
    """The implement stage's share of the build contract: say HOW TO RUN what was built.

    The Lead Triage Inbox build (crun_3e370c11) finished green and its preview then guessed
    lead_triage_core/approvals.py as the app, ran it as a script, and died on a relative import.
    Every stage that WRITES the implementation carries this rule, and the app_serves gate
    (preview_service.prove_app_serves) starts the declared command before the build can pass.
    The text lives beside the code that reads the file, so the two cannot drift.
    """
    from .preview_service import RUN_DECLARATION_INSTRUCTION

    return RUN_DECLARATION_INSTRUCTION


#: WHAT THE REVIEWERS CHECK, GIVEN TO THE IMPLEMENTER BEFORE IT HANDS OFF. A HelpDesk-lite
#: build (crun_4813f68c) spent 10.5 min in two fix rounds on findings any of these lines names:
#: async handlers whose rejected queries crashed the process, an unvalidated id reaching SQL, an
#: array in a login body. Getting the first pass right is cheaper than the round that fixes it.
#: THE SECRETS RULE, up front for every builder and again in the secret repair turn. A build the
#: secret scan blocks opens no pull request (crun_ced396a4: one literal at auth/demo.mjs:58).
SECRETS_FROM_ENV_RULE = (
    "Secrets come from the app's Secrets / environment (e.g. process.env.DEMO_PASSWORD); never a "
    "literal. No password, token, API key or secret in code or committed config: read it from the "
    "environment. BOSS's secret scan blocks a literal one, and a blocked build opens no pull "
    "request.")

FIRST_PASS_CHECKLIST = (
    "\nBEFORE YOU HAND OFF (the reviewers check exactly this; spend one minute on it and fix "
    "what fails):\n"
    "- Every async handler's errors reach the error handler (try/catch with next(err), or a "
    "wrapper): no rejected promise or thrown error can crash the process.\n"
    "- Every route checks who may call it (signed in, then role or ownership) before it reads "
    "or writes anything.\n"
    "- Every input is validated before use: required fields, types (a string is not an array or "
    "object), ids well-formed and in range. Bad input is a 4xx, never a 500.\n"
    "- " + SECRETS_FROM_ENV_RULE + "\n"
    "- A demo/seed password BOSS provides (DEMO_PASSWORD) is allowed in production: never refuse "
    "it. Gate demo seeding on an explicit opt-in flag (e.g. ALLOW_DEMO_SEED) instead.\n"
    "- Exactly what the criteria name: nothing unasked, no unused dependencies.\n"
    "- BOSS installs with a clean `npm install`; peer-dependency errors fail the build. Pick "
    "versions that agree (e.g. eslint 9 needs eslint-plugin-react-hooks >=5). Run BOSS's exact "
    f"install once to prove it: `{verification_target.NPM_INSTALL_CMD}`.\n"
    + "- " + verification_target.WEB_GATE_RULE + "\n"
    + "- " + _run_env.OPTIONAL_SETTINGS_RULE + "\n"
)


class AppScopedAgent:
    """A code agent whose WRITING turns carry the build's app scope (`scope(prompt)`,
    app_scope_rule): every other attribute — and every read-only turn — is the agent's own."""

    def __init__(self, agent: Any, scope: Callable[[str], str]) -> None:
        object.__setattr__(self, "_agent", agent)
        object.__setattr__(self, "_scope", scope)

    def run_role(self, prompt: str, cwd: Any, *args: Any, **kwargs: Any) -> Any:
        if not kwargs.get("read_only"):
            prompt = self._scope(prompt)
        return self._agent.run_role(prompt, cwd, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._agent, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._agent, name, value)


def _lineage_brief(engine, spec: dict, fctx: dict, run: Optional[dict]) -> str:
    """The brief the lineage was started with: this run's own, else (a findings follow-up, or a
    retry of one, whose instructions are findings) its root's. Iteration notes are cut."""
    text = str((spec or {}).get("instructions") or "")
    root_id = str((fctx or {}).get("root_run_id") or "")
    if verification_target.is_continuation_of_findings(fctx) and root_id:
        try:
            with _transaction(engine) as c:
                root_run = load_code_task_run(c, root_id) or {}
            text = str((root_run.get("spec") or {}).get("instructions") or "")
        except Exception:  # noqa: BLE001 — no root brief: none is named
            _log_caught(logger)
            text = ""
    return text.split("\n\n=== ITERATION FEEDBACK", 1)[0]


def _scope_for_writing(engine, run_id: str, project_id: str, root, spec: dict, fctx: dict,
                       run: Optional[dict], app_id: Optional[str], scope: Optional[str],
                       exempt: list) -> Optional[str]:
    """The app every writing turn stays in, or None. A brief that names OTHER deployable apps
    beside it ("move the login from `crm/` to `helpdesk/`") is cross-app work by design: no
    scope then (a pinned benchmark app keeps its own). Every folder the brief names is recorded
    in `exempt` — never another app's for the gate."""
    from . import app_root

    if not scope:
        return None
    try:
        named = app_root.named_folders(root, _lineage_brief(engine, spec, fctx, run))
    except Exception:  # noqa: BLE001 — nothing named: the scope stands
        _log_caught(logger)
        named = []
    exempt[:] = named
    apps = set(app_root.subfolder_apps(root))
    others = sorted(d for d in named if d in apps and d != scope
                    and not d.startswith(scope + "/") and not scope.startswith(d + "/")
                    and not app_root.is_shared_package(root, d))
    if others and not app_id:
        try:
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.app_scope_off", "boss", "code_task_run",
                           run_id, {"app": scope, "also_named": others[:10],
                                    "why": "the brief names several apps: cross-app work"})
        except Exception:  # noqa: BLE001
            _log_caught(logger)
        return None
    return scope


#: The gate a diff that changes another app's files fails (ENT-REC-51).
STAYED_IN_APP_GATE = "stayed_in_app"


def app_scope_rule(scope: Optional[str], prompt: str) -> str:
    """`prompt` with the app scope ahead of it: the app's folder, and that other apps' files are
    not this change's. Unchanged with no scope, or when the prompt already says it."""
    if not scope:
        return prompt
    scope = scope.strip("/")
    if f"Work ONLY under `{scope}/`" in (prompt or ""):
        return prompt
    return (f"APP SCOPE: this change is to the app in `{scope}/`.\n"
            f"- Work ONLY under `{scope}/`. Do not edit sibling apps: a change to another app's "
            f"files fails BOSS's `{STAYED_IN_APP_GATE}` check.\n\n" + (prompt or ""))


def _impl_prompt(title, instructions, test_files, test_cmd, *, criteria=(), iac=False, ui=False, app_root=None):
    # NAMED, NOT DUMPED (stage_prompt_budget): a repair whose existing suite stood as the oracle
    # listed all 4,833 of BOSS's own test paths here — a 332 KB prompt the engine refused as
    # "Prompt is too long" (crun_d5cae457, crun_a5606fe4). A long set is summarised by directory.
    tf = _prompt_budget.name_files(test_files) or "(the test files in this repo)"
    scope = (
        f"- Work ONLY under `{app_root}/`. Do not edit sibling apps.\n"
        if app_root else ""
    )
    return (
        _ctx_block(title, instructions, criteria, service=bool(ui or app_root))
        + "You are a software engineer. QA has ALREADY written the tests; implement the change to "
        "make those existing tests pass.\n\n"
        f"RULES:\n"
        f"{scope}"
        f"- Edit/create implementation files ONLY. You MUST NOT edit, delete, or weaken any test file "
        f"({tf}) — they are the spec. If a test looks wrong, STOP and explain rather than change it.\n"
        f"- Run `{test_cmd}` from the app directory when a chunk of work is finished, and "
        "iterate until the tests pass. "
        "Create parent directories for SQLite/data files before opening them.\n"
        + _run_declaration_rule() + _KEEP_MONITORING
        + "- Never ask the user clarification questions mid-build; if anything is ambiguous, pick "
        "the most reasonable engineering reading and proceed.\n"
        + "- Do NOT commit. End with a one-line summary of what you changed.\n"
        + _deferred_e2e_note()
        + FIRST_PASS_CHECKLIST
        + (_IAC_GUIDANCE if iac else "")
        + (design_prompts.design_impl_clause() if ui else "")  # APP-2: design axis for UI tasks
    )


def software_factory_commit_guard() -> Optional[dict]:
    """This build's commit-guard holder (software_factory.commit_guard_scope), or None."""
    from .software_factory import _COMMIT_GUARD

    return _COMMIT_GUARD.get()


def _autofix_commit_guard(engine, run_id: str, project_id: str, root, sandbox,
                          work_branch: str, remediation: dict):
    """The guard ``commit_change`` runs on this build's commits: the contract's target with
    every change to a `human` / `never` finding's lines put back (input_fidelity.
    guard_commit_text), the build's tree set to what the branch gets, and the run's validation
    record re-made from it with the agent's change kept as ``proposed`` — so the record is what
    the branch holds. Any other branch or path passes through."""
    def _runner(cmd):
        return sandbox.run(cmd, timeout=180) if sandbox is not None else None

    def guard(branch, path, content):
        c = remediation
        if branch != work_branch or str(path) != str(c.get("output")) \
                or not isinstance(content, str) or content == c.get("_start_text"):
            return content
        run = _runner if sandbox is not None else None
        if "_held" not in c:
            # No check has run yet (an exit mid-build): learn which findings a person holds.
            _input_fidelity.enforce_autofix(root, c, _input_fidelity.run_validation(root, c, run),
                                            run)
        text, mine = _input_fidelity.guard_commit_text(c, content)
        # NO LOOSENING REACHES THE BRANCH (security_loosening): every commit of the target, on
        # every build of the lineage, keeps the input's security settings.
        text, loosened = _input_fidelity.guard_security_loosening(c, text)
        if loosened:
            try:
                (Path(root) / str(c["output"])).write_text(text)
                with _transaction(engine) as cx:
                    emit_event(cx, project_id, "code_task.security_loosening_refused", "boss",
                               "code_task_run", run_id, {"at": "commit",
                                                         "refused": loosened[:20]})
            except Exception:  # noqa: BLE001 — the branch gets the safe text either way
                _log_caught(logger)
        if not mine:
            return text if loosened else content
        try:
            (Path(root) / str(c["output"])).write_text(text)
        except OSError:
            _log_caught(logger)
        try:
            rules = (c.get("ruleset") or {}).get("rules") or {}
            rec = _input_fidelity.record_refusals(
                _input_fidelity.run_validation(root, c, run), c["_agent_base"], c["_held"],
                mine, rules)
            public = _input_fidelity.public_validation(rec)
            with _transaction(engine) as cx:
                cx.execute(sql(
                    "UPDATE code_task_runs SET state=jsonb_set(COALESCE(state,'{}'::jsonb), "
                    "CAST(:k AS text[]), CAST(:v AS JSONB)), updated_at=now() WHERE id=:id"),
                    {"k": "{" + _input_fidelity.VALIDATION_KEY + "}",
                     "v": json.dumps(public, default=str), "id": run_id})
                emit_event(cx, project_id, "code_task.autofix_refused", "boss", "code_task_run",
                           run_id, {"refused": (rec.get("refused") or [])[:20], "at": "commit"})
        except Exception:  # noqa: BLE001 — the branch is right whether or not the record is
            _log_caught(logger)
        return text

    return guard


def _shape_remediation_tree(engine, run_id: str, root, remediation: dict, sandbox) -> dict:
    """EVERY EDIT BOSS MAKES TO A REMEDIATION'S FILE, IN ONE PLACE, BEFORE THE GATE'S TESTS
    (video 2, laptop run 7): the autofix policy, the no-loosening rule and the minimal-diff
    revert (input_fidelity.enforce_minimal). They ran after the suite had recorded its verified
    tree, so the integrity barrier saw the tree change ("verified tree 18d3f98 != current
    9fb1c38") and the build ended blocked with no PR. The implement loop calls this before its
    verify; `_fidelity_check` calls it again (a no-op on a shaped tree). Returns the
    validator's record. Raises nothing it can catch."""
    _runner = (lambda cmd: sandbox.run(cmd, timeout=180)) if sandbox is not None else None
    validation = _input_fidelity.run_validation(root, remediation, _runner)
    # THE RULESET'S AUTOFIX POLICY, IN CODE: the agent's lines for a `human` / `never` rule
    # are put back to the partner's and the finding stays "Needs you" (a proposal).
    validation = _input_fidelity.enforce_autofix(root, remediation, validation, _runner)
    # A LOOSENED SECURITY SETTING IS PUT BACK before anything judges the attempt, and said.
    _loosened = _input_fidelity.enforce_no_loosening(root, remediation)
    if _loosened and isinstance(remediation, dict):
        # REMEMBERED ON THE CONTRACT, as the minimal reverts are (enforce_minimal): this runs
        # again on a shaped tree, finds nothing left to put back, and the record the PR reads
        # must still say it (onboarding-chain journey, 2026-12-03: the PR never named the
        # wildcard CORS BOSS refused).
        _said = list(remediation.get("_security_refused") or [])
        remediation["_security_refused"] = _said + [x for x in _loosened if x not in _said]
    if _loosened:
        _kept = {k: v for k, v in validation.items() if k in ("refused", "refused_error")}
        validation = {**_input_fidelity.run_validation(root, remediation, _runner), **_kept,
                      "security_refused": _loosened}
        try:
            with _transaction(engine) as c:
                emit_event(c, remediation.get("_project_id") or "",
                           "code_task.security_loosening_refused", "boss", "code_task_run",
                           run_id, {"at": "check", "refused": _loosened[:20]})
        except Exception:  # noqa: BLE001 — the tree is safe whether or not it was recorded
            _log_caught(logger)
    # MINIMAL BY CONSTRUCTION: every hunk of the partner's file no finding explains is
    # put back before review and the merge card, and said (input_fidelity.enforce_minimal).
    _before_reverts = list(remediation.get("_minimal_reverted") or [])
    validation = _input_fidelity.enforce_minimal(root, remediation, validation, _runner)
    _new_reverts = [x for x in validation.get("minimal_reverted") or []
                    if x not in _before_reverts]
    if _new_reverts:
        try:
            with _transaction(engine) as c:
                emit_event(c, remediation.get("_project_id") or "",
                           "code_task.unexplained_changes_reverted", "boss", "code_task_run",
                           run_id, {"reverted": _new_reverts[:20],
                                    # The panel's words; file, line and hunk stay in `reverted`.
                                    "sentence": _input_fidelity.reverted_words(_new_reverts)})
        except Exception:  # noqa: BLE001 — the tree is minimal whether or not it was recorded
            _log_caught(logger)
    if isinstance(remediation, dict) and remediation.get("_security_refused") \
            and not validation.get("security_refused"):
        validation = {**validation, "security_refused": list(remediation["_security_refused"])}
    if validation.get("refused"):
        try:
            with _transaction(engine) as c:
                emit_event(c, remediation.get("_project_id") or "", "code_task.autofix_refused",
                           "boss", "code_task_run", run_id,
                           {"refused": validation["refused"][:20]})
        except Exception:  # noqa: BLE001 — the refusal holds whether or not it was recorded
            _log_caught(logger)
    return validation


def _fidelity_check(engine, run_id: str, root, remediation: dict, sandbox, *,
                    summary: Any = None, test_cmd: Any = None) -> dict:
    """One attempt's input-fidelity verdict (input_fidelity.check), with the validator's record
    under ``_validation``: the validator runs through the sandbox's allow-listed runner, its
    findings on the input decide which added keys a finding asks for, and the build's own tool
    log (agent_turns) backs or refutes what the agent says it ran. Never raises: a check that
    could not run is a failed check, said."""
    validation = None
    try:
        _runner = (lambda cmd: sandbox.run(cmd, timeout=180)) if sandbox is not None else None
        validation = _shape_remediation_tree(engine, run_id, root, remediation, sandbox)
        executed = None
        try:
            with engine.connect() as c:
                executed = _input_fidelity.executed_commands(c, run_id)
        except Exception:  # noqa: BLE001 — no tool log: claims are not judged
            _log_caught(logger)
        if executed is not None and test_cmd:
            executed["commands"].append(str(test_cmd))   # BOSS ran the suite itself
        if executed is not None and remediation.get("_auto_seeded_cmd"):
            executed["commands"].append(str(remediation["_auto_seeded_cmd"]))  # BOSS ran --fix
        result = _input_fidelity.check(
            root, remediation, findings=_input_fidelity.findings_for_check(validation),
            claims=[summary or ""], executed=executed)
        # THE INPUT-SUBSTITUTION GUARD (validators.substituted, SPEC §1.3): a target that is
        # another repo file byte for byte, or an input that is not the bytes the run received.
        guarded = _input_fidelity.guard_violation(validation)
        if guarded is not None:
            result["violations"].append(guarded)
            result["ok"] = False
    except Exception as exc:  # noqa: BLE001
        _log_caught(logger)
        result = {"ok": False, "input": remediation.get("input"),
                  "output": remediation.get("output"), "answer_files": [], "changes": [],
                  "violations": [{"code": "check_failed",
                                  "message": f"BOSS could not compare the output with the "
                                             f"input: {type(exc).__name__}: {str(exc)[:200]}"}]}
    result["_validation"] = (_input_fidelity.public_validation(validation)
                             if validation is not None else None)
    return result


def _run_repo_checks(engine, run_id: str, project_id: str, root, sandbox, github,
                     base_branch: Optional[str]) -> list:
    """The repo's checkers on the files this build touched (input_fidelity.repo_checks), run
    through the sandbox's allow-listed runner, the declaration and rulesets read from the base
    branch. Recorded as an event with one line per record. Never raises: [] on any failure.
    A repo that declares no checkers costs one read of the declaration and nothing else."""
    from . import validators as _validators_mod

    def _trusted(path: str):
        try:
            return github.read_text_file(base_branch, path) if base_branch else None
        except Exception:  # noqa: BLE001 — unreadable on the base: absent
            return None

    # THE DECLARATION FIRST: no `.boss/validators.yaml` on the base, no diff and no runs.
    declaration = _trusted(_validators_mod.FILE)
    if not declaration:
        return []
    try:
        touched = [fc.path for fc in sandbox.diff()]
    except Exception:  # noqa: BLE001 — no diff, no checks
        _log_caught(logger)
        return []
    if not touched:
        return []

    def _read(path: str):
        return declaration if path == _validators_mod.FILE else _trusted(path)

    try:
        records = _input_fidelity.repo_checks(
            root, touched, lambda cmd, limit=None: sandbox.run(cmd, timeout=limit or 120),
            trusted=_read, base_ref=base_branch)
    except Exception:  # noqa: BLE001
        _log_caught(logger)
        return []
    if records:
        try:
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.repo_checks", "boss", "code_task_run",
                           run_id, {"checks": [
                               {"validator": (r.get("validator") or {}).get("id"),
                                "file": r.get("target"),
                                "found": len((r.get("before") or {}).get("findings") or []),
                                "open_p0_p1": _input_fidelity.open_blocking(r),
                                "error": r.get("error")} for r in records]})
        except Exception:  # noqa: BLE001 — the record stands whether or not the event was written
            _log_caught(logger)
    return records


#: The reason code of a remediation whose output still is not an edit of its input
#: (failure_owner.AGENT_OWNED_REASONS: an autonomous repair, never a person's waiver).
INPUT_FIDELITY_FAILED = "input_fidelity_failed"


def _fail_input_fidelity(engine, run_id: str, project_id: str, fidelity: dict,
                         validation: Optional[dict], *, attempts: int) -> dict:
    """Fail the build with the violations as its error (the next build's brief), the verdict and
    the validator's record kept on the run for the step to show."""
    with _transaction(engine) as c:
        for key, value in ((_input_fidelity.STATE_KEY, fidelity),
                           (_input_fidelity.VALIDATION_KEY, validation)):
            if value is not None:
                c.execute(sql(
                    "UPDATE code_task_runs SET state=jsonb_set(COALESCE(state,'{}'::jsonb), "
                    "CAST(:k AS text[]), CAST(:v AS JSONB)), updated_at=now() WHERE id=:id"),
                    {"k": "{" + key + "}", "v": json.dumps(value, default=str), "id": run_id})
        return _fail(
            c, run_id, project_id,
            f"Not a remediation of its input after {attempts} attempt(s). "
            + _input_fidelity.repair_evidence(fidelity),
            failure_class="terminal", reason_code=INPUT_FIDELITY_FAILED)


def _repair_prompt(base_prompt: str, evidence: str, attempt: int) -> str:
    """VAG Phase 3: re-issue the implement prompt with CONCRETE failing evidence appended.
    The bar is frozen — QA's tests are the spec and must not be touched; the frontier review
    panel still judges independently after this. The implementer's only job is to fix the
    implementation so BOSS's authoritative check passes."""
    return (
        f"{base_prompt}\n\n"
        f"--- REPAIR ATTEMPT {attempt} ---\n"
        "Your previous attempt did NOT pass BOSS's authoritative check (BOSS ran the tests "
        "itself; the agent's self-report is not trusted). The tests are FROZEN and correct — "
        "do NOT edit, delete, or weaken any test file. Fix ONLY the implementation. Concrete "
        f"evidence from the failed check:\n{_carried(evidence)}\n"
    )


def _carried(material) -> str:
    """Evidence, findings or a handoff carried from one stage into another, within its share of
    the stage budget (stage_prompt_budget): long lists keep head and tail, long output is
    trimmed with the cut named. Deterministic, so a resumed session sees the same bytes."""
    return _prompt_budget.compact(_prompt_budget.cap_lists(str(material or "")),
                                  CARRIED_MATERIAL_CHARS)[0]


#: The most characters of evidence / review findings one fix prompt carries (~10k tokens).
CARRIED_MATERIAL_CHARS = 30_000


def _json_dumps(value) -> str:
    import json as _json

    return _json.dumps(value)


def _comment_signers(c, run_id: str, review_seat) -> dict:
    """{stage: {act_id, role_key}}: the newest act that ran each review stage of this build.
    For a panel, the code review is the seat whose findings stand for it. When the panel sat
    as ONE session (BOSSAPP-1000, stage `review_panel`), that session's act signs every seat's
    findings that has no act of its own — the one agent really did write them."""
    out: dict = {}
    try:
        rows = c.execute(sql(
            "SELECT act_id, role_key, step_id, seat FROM agent_acts WHERE kind = 'stage' "
            "AND code_task_run_id = :r AND step_id IN ('review_code','security_check',"
            "'consistency_check','review_panel') ORDER BY started_at"),
            {"r": run_id}).mappings().all()
    except Exception:  # noqa: BLE001 — a signature is never worth losing the comments
        _log_caught(logger)
        return out
    for r in rows:
        stage = r["step_id"]
        if stage == "review_code" and review_seat and r["seat"] not in (None, review_seat):
            continue
        out[stage] = {"act_id": r["act_id"], "role_key": r["role_key"]}
    merged = out.pop("review_panel", None)
    if merged:
        for stage in ("review_code", "security_check", "consistency_check"):
            out.setdefault(stage, merged)
    return out


def _record_review_round(engine, run_id: str, project_id: str, *, round_i: int,
                         seats: dict, kind: str = "", reviewed: Optional[dict] = None) -> None:
    """One review round as it happened: each seat's verdict, its summary and whether it saw
    the change. The pull request gets one GitHub review per round (pr_review_post), so a person
    reads the review CONVERSATION, not only the last word. Re-recording a round replaces it."""
    from datetime import datetime as _dt, timezone as _tz

    entry = {"round": int(round_i), "at": _dt.now(_tz.utc).isoformat(),
             **({"kind": kind} if kind else {}),
             # THE CHANGE THIS ROUND JUDGED, as {path: content hash} (repair_review_scope.
             # snapshot): a later repair attempt re-reviews only what differs from it.
             **({"reviewed": reviewed} if isinstance(reviewed, dict) else {}),
             "seats": {stage: {"verdict": str((s or {}).get("verdict") or "not_run"),
                               "summary": str((s or {}).get("summary") or "")[:4000],
                               "hollow": (s or {}).get("hollow")}
                       for stage, s in (seats or {}).items()}}
    try:
        with _transaction(engine) as c:
            row = c.execute(sql(
                "SELECT finalize_ctx FROM code_task_runs WHERE id=:id AND project_id=:p"),
                {"id": run_id, "p": project_id}).mappings().first()
            rounds = [r for r in (((row or {}).get("finalize_ctx") or {}).get("review_rounds")
                                  or []) if isinstance(r, dict) and r.get("round") != round_i]
            rounds.append(entry)
            rounds.sort(key=lambda r: int(r.get("round") or 0))
            c.execute(sql(
                "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) "
                "|| jsonb_build_object('review_rounds', CAST(:r AS JSONB)), updated_at=now() "
                "WHERE id=:id AND project_id=:p"),
                {"r": _json_dumps(rounds), "id": run_id, "p": project_id})
    except Exception as exc:  # noqa: BLE001 — a review must not die recording its own output
        _log_caught(logger)
        logger.warning("code_task.review_round_not_recorded run=%s %s: %s",
                       run_id, type(exc).__name__, exc)


def _record_comment_responses(engine, run_id: str, project_id: str, answered: list,
                              reply: str, *, round_i: int, changed_files: list) -> int:
    """The implementer's answer to each numbered comment it was shown (review_comments.
    implementer_order), stored on the comment so the pull request shows it as a reply."""
    responses = review_comments.parse_responses(reply)
    if not responses or not answered:
        return 0
    by_id: dict[str, tuple[str, str]] = {}
    for n, (kind, words) in responses.items():
        ref = getattr(answered[n - 1], "ref", None) if 1 <= n <= len(answered) else None
        if ref:
            by_id[ref] = (kind, words)
    if not by_id:
        return 0
    try:
        with _transaction(engine) as c:
            row = c.execute(sql(
                "SELECT finalize_ctx FROM code_task_runs WHERE id=:id AND project_id=:p"),
                {"id": run_id, "p": project_id}).mappings().first()
            stored = list(((row or {}).get("finalize_ctx") or {}).get("review_comments") or [])
            for entry in stored:
                hit = by_id.get((entry or {}).get("id"))
                if hit:
                    entry.update({"response_kind": hit[0], "response": hit[1],
                                  "response_round": int(round_i),
                                  "response_files": sorted(changed_files)[:20]})
            c.execute(sql(
                "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) "
                "|| jsonb_build_object('review_comments', CAST(:e AS JSONB)), updated_at=now() "
                "WHERE id=:id AND project_id=:p"),
                {"e": _json_dumps(stored), "id": run_id, "p": project_id})
        # A local change's answers become thread replies when the change set is refreshed
        # (local_review.on_change_proposed), so each reply cites the commit that holds the fix.
        return len(by_id)
    except Exception as exc:  # noqa: BLE001
        _log_caught(logger)
        logger.warning("code_task.comment_responses_not_recorded run=%s %s: %s",
                       run_id, type(exc).__name__, exc)
        return 0


def _review_record(engine, run_id: str, project_id: str) -> tuple[list[dict], list[dict], dict]:
    """(rounds, comments, posted-state) as recorded on the run."""
    try:
        with _transaction(engine) as c:
            row = c.execute(sql(
                "SELECT finalize_ctx FROM code_task_runs WHERE id=:id AND project_id=:p"),
                {"id": run_id, "p": project_id}).mappings().first()
    except Exception:  # noqa: BLE001 — a description is never worth a failed PR
        _log_caught(logger)
        return [], [], {}
    fctx = (row or {}).get("finalize_ctx") or {}
    return ([r for r in fctx.get("review_rounds") or [] if isinstance(r, dict)],
            [c for c in fctx.get("review_comments") or [] if isinstance(c, dict)],
            fctx.get("pr_review_posts") if isinstance(fctx.get("pr_review_posts"), dict) else {})


def _generated_pr_summary(engine, settings, run_id: str, project_id: str, *, title: str,
                          evidence: dict, gates: dict, paths: list, qg_id: str,
                          host_kind: str = "local", head_sha: str = "",
                          test_report_artifact_id: str = "",
                          check_run_url: str = "") -> str:
    """The PR description from the run's records (pr_description) — never the implementer's
    closing chat, which is what PR #223's description was."""
    from . import pr_description, test_evidence as _test_evidence

    rounds, comments, _ = _review_record(engine, run_id, project_id)
    if not rounds and evidence.get("review_summary"):
        from .pr_review_post import legacy_round

        rounds = [legacy_round(evidence, paths)]
    body = pr_description.render(
        title=title, evidence=evidence, gates=gates, paths=paths,
        additions=evidence.get("additions"), deletions=evidence.get("deletions"),
        rounds=rounds, comments=comments, deferred=evidence.get("deferred_findings") or [],
        build_url=pr_description.build_url(settings, run_id, project_id), run_id=run_id,
        quality_gate_id=qg_id or "", baseline=evidence.get("baseline"),
        assumptions=evidence.get("assumptions") or [],
        host_kind=host_kind, head_sha=head_sha,
        test_report_artifact_id=test_report_artifact_id,
        check_run_url=check_run_url)
    # The follow-ups the quality bar let through ride the PR, placed BEFORE the trailing
    # Test evidence section so every BOSS-opened PR ends with `### Test evidence`.
    section = _quality_bar.pr_section(evidence)
    if not section:
        return body
    without_te, te_block = _test_evidence.strip_test_evidence_section(body)
    combined = f"{without_te.rstrip()}\n\n{section.strip()}"
    return f"{combined}\n\n{te_block}\n" if te_block else f"{combined}\n"


def _ledger_review(engine, run_id: str, project_id: str, comments: list, *,
                   seats: tuple = (), reviewed_paths: tuple = (),
                   blind_seats: tuple = (), na_answers=None) -> None:
    """The review's findings into the findings ledger (acceptance/ledger.py, BOSSAPP-1216), in
    their own transaction after the review's model calls. Never fails the build: bookkeeping."""
    from .acceptance import ledger as _ledger

    try:
        with _transaction(engine) as c:
            lin = _ledger.lineage_of(c, run_id)
            if lin:
                _ledger.observe_review(c, project_id=project_id, lineage=lin["lineage"],
                                       run_id=run_id, comments=comments, pr_url=lin["pr_url"],
                                       seats=seats, reviewed_paths=reviewed_paths,
                                       blind_seats=blind_seats, na_answers=na_answers)
    except Exception as exc:  # noqa: BLE001
        _log_caught(logger)
        # The class only: a driver error can carry the connection URL.
        logger.warning("findings ledger: review of %s not recorded (%s)", run_id,
                       type(exc).__name__)


def _ledger_acceptance_check(engine, run_id: str, project_id: str, record: dict, *,
                             root=None) -> Optional[str]:
    """The in-build acceptance check as a row (acceptance_checks, layer 'build_gate', mode
    'static') and its gaps and fixes into the findings ledger (BOSSAPP-1216). Returns the check
    id, None when it could not be recorded (never fails the build)."""
    from .acceptance import checks as _checks
    from .acceptance import ledger as _ledger

    if not isinstance(record, dict) or not record.get("verdict"):
        return None
    head = None
    if root is not None:
        try:
            from .git_safety import tree_git

            got = tree_git(root, "rev-parse", "HEAD", timeout=10)
            head = (got.stdout.strip() or None) if got is not None and got.returncode == 0 else None
        except Exception:  # noqa: BLE001 — a check without its sha is still a check
            head = None
    try:
        with _transaction(engine) as c:
            lin = _ledger.lineage_of(c, run_id)
            if not lin:
                return None
            held = (record.get("source") or {}).get("contract") or {}
            check = _checks.record_check(
                c, project_id=project_id, lineage_root_run_id=lin["lineage"],
                layer="build_gate", mode="static", record=record,
                contract_id=held.get("id"), code_task_run_id=run_id, head_sha=head,
                pr_url=lin["pr_url"])
            _ledger.observe_check(c, project_id=project_id, lineage=lin["lineage"],
                                  check=check, record=record, run_id=run_id,
                                  stage="acceptance_check", pr_url=lin["pr_url"])
            return check.get("id")
    except Exception as exc:  # noqa: BLE001
        _log_caught(logger)
        logger.warning("findings ledger: acceptance check of %s not recorded (%s)", run_id,
                       type(exc).__name__)
        return None


def _record_review_comments(engine, run_id: str, project_id: str, evidence: dict,
                            *, round_i: int = 0) -> int:
    """Turn the panel's findings into durable, line-anchored comments AS THE REVIEW HAPPENS.

    They used to exist only as prose in `evidence`, and only became comments when the pull
    request was opened — which is after every fix round has already run. So the artifact the
    implementer worked from and the artifact a human later read on the PR were produced by two
    different code paths from the same text, at different times, and could disagree.

    Recording here makes one set of comments the single source: the repair round reads it, the
    pull request posts it, and `list_review_comments` shows the same thing to a person.

    Idempotent on (stage, path, line, severity, body): a re-review of the same defect updates
    nothing rather than stacking a second copy of a comment the implementer has already seen.
    """
    fresh: list = []
    for stage, key in (("review_code", "review_summary"),
                       ("security_check", "security_summary"),
                       ("consistency_check", "consistency_summary")):
        fresh += review_comments.parse_findings(evidence.get(key) or "", stage=stage)
    # A BLIND SEAT SAYS NOTHING ABOUT THE CODE (BOSSAPP-1360): findings a seat recorded as
    # not_run / hollow / tools_blocked raised, and findings that only describe BOSS's own tooling
    # failing (F-42: "every command failed ... bwrap"), are neither comments nor ledger rows,
    # and never reach an app builder.
    _blind = tuple(k for k, v in (evidence.get("review_hollow") or {}).items() if v)
    fresh = review_tools.drop_blind(fresh, {k: True for k in _blind})
    # THE FINDINGS LEDGER (BOSSAPP-1216): every finding of every severity — advisory under the
    # fast lane or not — is a ledger row the moment the review produced it, whatever the gate
    # then decides to block on, defer or drop. A seat that reviewed this round's files and no
    # longer reports a row it raised closes it (fixed by that re-review), even with no findings.
    # A seat counts as having re-reviewed only when it said something structured: FINDING
    # lines, or a clean verdict. A reply with neither is no signal (never "clean").
    _seats = tuple(stage for stage, key in (("review_code", "review_summary"),
                                            ("security_check", "security_summary"),
                                            ("consistency_check", "consistency_summary"))
                   if stage not in _blind and (any(c.stage == stage for c in fresh) or re.search(
                       r"(?im)^\W*VERDICT\s*:\W*(SURVIVED|CLEAN|CONSISTENT|PASS(ED)?)\b",
                       str(evidence.get(key) or ""))))
    _paths = tuple(str(p) for k in ("impl_files", "test_files")
                   for p in (evidence.get(k) if isinstance(evidence.get(k), list) else []))
    from .acceptance import ledger as _ledger_mod

    _na = _ledger_mod.parse_na_answers({
        stage: evidence.get(key) or "" for stage, key in (
            ("review_code", "review_summary"), ("security_check", "security_summary"),
            ("consistency_check", "consistency_summary")) if stage not in _blind})
    if fresh or (_seats and _paths) or _na:
        _ledger_review(engine, run_id, project_id, fresh, seats=_seats, reviewed_paths=_paths,
                       blind_seats=_blind, na_answers=_na)
    if not fresh:
        return 0
    try:
        with _transaction(engine) as c:
            row = c.execute(sql(
                "SELECT finalize_ctx FROM code_task_runs WHERE id=:id AND project_id=:p"),
                {"id": run_id, "p": project_id}).mappings().first()
            existing = list(((row or {}).get("finalize_ctx") or {}).get("review_comments") or [])
            signers = _comment_signers(c, run_id, evidence.get("review_seat"))
            seen = {(e.get("stage"), e.get("path"), e.get("line"), e.get("severity"),
                     (e.get("body") or "")[:120]) for e in existing}
            added = []
            for comment in fresh:
                key_t = (comment.stage, comment.path, comment.line, comment.severity,
                         comment.body[:120])
                if key_t in seen:
                    continue
                seen.add(key_t)
                signed = signers.get(comment.stage) or {}
                added.append({**comment.to_dict(), "id": make_id("rc"), "round": round_i,
                              # The agent who wrote it, from the act that ran the stage —
                              # never the parser's default (factory spec §6.4).
                              "author_role_key": signed.get("role_key"),
                              "act_id": signed.get("act_id")})
            if not added:
                return 0
            c.execute(sql(
                "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) "
                "|| jsonb_build_object('review_comments', "
                "COALESCE(finalize_ctx->'review_comments','[]'::jsonb) || CAST(:e AS JSONB)), "
                "updated_at=now() WHERE id=:id AND project_id=:p"),
                {"e": _json_dumps(added), "id": run_id, "p": project_id})
            emit_event(c, project_id, "code_task.review_comments_recorded", "boss",
                       "code_task_run", run_id,
                       {"added": len(added), "round": round_i,
                        "anchored": sum(1 for a in added if a.get("path") and a.get("line"))})
        return len(added)
    except Exception as exc:  # noqa: BLE001 — a review must not die recording its own output
        _log_caught(logger)
        logger.warning("code_task.review_comments_not_recorded run=%s %s: %s",
                       run_id, type(exc).__name__, exc)
        return 0


def _open_review_comments(engine, run_id: str, project_id: str) -> list:
    """Every unresolved comment on this run — the panel's and the operator's, in one list.

    Operator comments first: a person who pointed at a line has said something more specific
    than a reviewer did, and a repair round is bounded.
    """
    out = _open_operator_comments(engine, run_id, project_id, include_agents=True)
    out.sort(key=lambda c: (0 if c.author_kind == review_comments.AUTHOR_HUMAN else 1,
                            -c.blocking_rank))
    return out


def _open_operator_comments(engine, run_id: str, project_id: str,
                            *, include_agents: bool = False) -> list:
    """Line comments a person left on this run that nobody has dealt with yet.

    Read at the repair round rather than at run start: a comment made WHILE the agent was
    working must reach the next attempt, not the one after it.
    """
    try:
        with _transaction(engine) as c:
            row = c.execute(sql(
                "SELECT finalize_ctx FROM code_task_runs WHERE id=:id AND project_id=:p"),
                {"id": run_id, "p": project_id}).mappings().first()
    except Exception as exc:  # noqa: BLE001 — a repair must not die reading an optional input
        _log_caught(logger)
        logger.warning("code_task.operator_comments_unreadable run=%s %s: %s",
                       run_id, type(exc).__name__, exc)
        return []
    raw = ((row or {}).get("finalize_ctx") or {}).get("review_comments") or []
    out = []
    for entry in raw:
        if (entry or {}).get("status", "open") != "open":
            continue
        if (not include_agents
                and (entry or {}).get("author_kind") != review_comments.AUTHOR_HUMAN):
            continue
        try:
            out.append(review_comments.ReviewComment.from_dict(entry))
        except Exception:  # noqa: BLE001 — one malformed row must not hide the rest
            _log_caught(logger)
            continue
    return out


def _all_review_comments(engine, run_id: str, project_id: str) -> list:
    """Every comment on this run, whatever its status."""
    try:
        with _transaction(engine) as c:
            row = c.execute(sql(
                "SELECT finalize_ctx FROM code_task_runs WHERE id=:id AND project_id=:p"),
                {"id": run_id, "p": project_id}).mappings().first()
    except Exception:  # noqa: BLE001
        _log_caught(logger)
        return []
    out = []
    for entry in (((row or {}).get("finalize_ctx") or {}).get("review_comments") or []):
        try:
            out.append(review_comments.ReviewComment.from_dict(entry))
        except Exception:  # noqa: BLE001
            _log_caught(logger)
            continue
    return out


def _post_review_comments_to_pr(sf, proposal: dict, evidence: dict, engine, project_id,
                                run_id: str) -> dict:
    """Put the review CONVERSATION on the pull request (pr_review_post): one GitHub review per
    round, findings at their lines, the implementer's answers as replies, deferred findings
    listed. PR #223 carried one review holding a summary that saw nothing; a person reading the
    PR could not tell what the agents had argued about or fixed.

    Idempotent through `finalize_ctx.pr_review_posts` (a re-run updates, never duplicates).
    Best effort, always: a review that cannot be posted never blocks a pull request that passed
    its gates. A connection that may not write reviews is said in words — on the build page
    (`evidence.review_comments_posted.reason`) and as an event — never skipped silently.
    """
    from . import pr_review_post

    number = proposal.get("pull_request_number")
    if not number:
        return {"posted": False, "reason": "no pull request number"}
    rounds, comments, state = _review_record(engine, run_id, project_id)
    if not comments:
        # A run recorded before comments were: parse what the reviewers wrote.
        for stage, key in (("review_code", "review_summary"),
                           ("security_check", "security_summary"),
                           ("consistency_check", "consistency_summary")):
            comments += [c.to_dict() for c in
                         review_comments.parse_findings(evidence.get(key) or "", stage=stage)]
    if not rounds:
        rounds = [pr_review_post.legacy_round(evidence)]
    if not comments and not any(str((s or {}).get("summary") or "").strip()
                                for r in rounds for s in (r.get("seats") or {}).values()):
        reason = "no reviewer produced findings or a summary"
        with _transaction(engine) as c:
            emit_event(c, project_id, "code_task.review_comments_absent", "boss",
                       "code_task_run", run_id,
                       {"pull_request_number": number, "reason": reason,
                        "stages": ["review_code", "security_check", "consistency_check"]})
        # THE PR SAYS SO. A pull request with no review conversation is not evidence that a
        # review happened; silence there read as "reviewed" (KG P6a PR #25). Once per PR.
        if not (state or {}).get("absent_notice"):
            seats = [f"- {name}: {(evidence.get(key) or 'not_run')}" for name, key in (
                ("Code review", "adversarial_verdict"), ("Security review", "security_verdict"),
                ("Consistency review", "consistency_verdict"))]
            body = ("### BOSS review — NOT DONE\n\nNo reviewer's findings or summary reached "
                    "this pull request, so there is no evidence it was reviewed. Do not treat "
                    "it as reviewed.\n\n" + "\n".join(seats) +
                    f"\n\nBuild: `{run_id}`")
            try:
                sf.github.create_review(int(number), body=body, event="COMMENT", comments=None)
                state = {**(state or {}), "absent_notice": True}
                with _transaction(engine) as c:
                    c.execute(sql(
                        "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) "
                        "|| jsonb_build_object('pr_review_posts', CAST(:s AS jsonb)) WHERE id = :id"),
                        {"s": json.dumps(state), "id": run_id})
            except Exception:  # noqa: BLE001 — never block a PR on a comment
                _log_caught(logger)
        return {"posted": False, "reason": reason}
    repository = str(getattr(sf.github, "repository_full_name", "") or "")
    try:
        out = pr_review_post.post(sf.github, int(number), comments=comments, rounds=rounds,
                                  deferred=evidence.get("deferred_findings") or [],
                                  state=state, repository=repository)
    except Exception as exc:  # noqa: BLE001 — never block a passing PR on a comment
        _log_caught(logger)
        out = {"posted": False, "reason": f"{type(exc).__name__}: {exc}"[:200], "state": state}
    new_state = out.pop("state", state) or {}
    try:
        with _transaction(engine) as c:
            c.execute(sql(
                "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) "
                "|| jsonb_build_object('pr_review_posts', CAST(:s AS JSONB), "
                "'pr_review_post_result', CAST(:r AS JSONB)), updated_at=now() "
                "WHERE id=:id AND project_id=:p"),
                {"s": _json_dumps(new_state), "r": _json_dumps(out), "id": run_id,
                 "p": project_id})
            emit_event(c, project_id,
                       "code_task.review_comments_posted" if out.get("posted")
                       else "code_task.review_comments_failed", "boss", "code_task_run", run_id,
                       {"pull_request_number": number, **{k: v for k, v in out.items()
                                                         if k != "review_url"}})
    except Exception:  # noqa: BLE001
        _log_caught(logger)
    return out


def _with_ci_static(rr: dict, files) -> dict:
    """A review result with BOSS's deterministic workflow findings appended (ci_gate), so the
    gate, the PR comments and the review in BOSS read them even from a scripted model."""
    try:
        block = ci_gate.findings_block(ci_gate.static_review(files))
    except Exception:  # noqa: BLE001
        _log_caught(logger)
        block = ""
    return {**(rr or {}), "summary": ((rr or {}).get("summary") or "") + block} if block else rr


def _wait_for_ci(engine, settings, sf, proposal: dict, project_id: str, run_id: str,
                 repository: str, *, sleep=time.sleep) -> dict:
    """Wait for the pull request head's checks (ci_gate). Never raises: the step's result is
    words — "CI passed: 3 checks", "CI failed: 'unit-tests' failed — <url>", "CI did not finish
    in 30 min" — and the gate on merge/deploy is the recorded wait, not this return value."""
    number = proposal.get("pull_request_number")
    url = proposal.get("pull_request_url")
    if not number:
        return {"status": "skipped", "summary": "No pull request to wait for CI on."}
    sha = ""
    try:
        reader = ci_gate.AdapterCiReader(sf.github)
        sha = sf.github.pull_request_snapshot(int(number)).get("head_sha") or ""
        if not (isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha)):
            sha = ""
            return _ci_unreadable(engine, project_id, run_id, repository, url, "",
                                  "the pull request's head commit is unknown")
        has_ci = ci_gate._safe_has_workflows(reader, sha)  # noqa: SLF001
        if not ci_gate.hosted_ci(reader):
            # BOSSAPP-946: a local repository has no hosted CI; BOSS's sandbox checks are its CI.
            out = {"status": "no_ci",
                   "summary": ci_gate.NO_HOSTED_CI_SUMMARY.format(repository=repository)}
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.ci_waited", "boss", "code_task_run",
                           run_id, {"pull_request_url": url, **out})
            return out
        if has_ci is False and not ci_gate.workflow_paths(
                (proposal.get("files_changed") or [])):
            out = {"status": "no_ci", "summary": f"No CI is configured for {repository} (no "
                                                 ".github/workflows), so BOSS did not wait."}
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.ci_waited", "boss", "code_task_run",
                           run_id, {"pull_request_url": url, **out})
            return out
        with _transaction(engine) as c:
            wait = ci_gate.start_wait(
                c, project_id=project_id, repository=repository, head_sha=sha,
                pull_request_url=url, code_task_run_id=run_id,
                # True: workflows found or added; None: unknown, never read as "has CI".
                has_ci=(True if has_ci or ci_gate.workflow_paths(
                    proposal.get("files_changed") or []) else None),
                timeout_seconds=int(settings.ci_wait_timeout_seconds))
        got = ci_gate.run_blocking(lambda: _transaction(engine), wait["id"], reader, sleep=sleep)
        out = {"id": got["id"], "status": got["status"], "summary": got["summary"],
               "failing_url": got.get("failing_url")}
    except Exception as exc:  # noqa: BLE001 — never lose the PR to a CI read; FAIL CLOSED
        _log_caught(logger)
        return _ci_unreadable(engine, project_id, run_id, repository, url,
                              sha if isinstance(sha, str) else "",
                              f"{type(exc).__name__}: {str(exc)[:200]}")
    with _transaction(engine) as c:
        emit_event(c, project_id, "code_task.ci_waited", "boss", "code_task_run", run_id,
                   {"pull_request_url": url, **out})
    return out


def _ci_unreadable(engine, project_id: str, run_id: str, repository: str, url, sha: str,
                   why: str) -> dict:
    """FAIL CLOSED: CI that could not be read is recorded against the PR as `unreadable`, so the
    merge and the deploy approval say "CI could not be read: <why>" until it is read again (or a
    person forces the merge with a note). Only an explicit no-CI repository passes unread."""
    out = {"status": "unreadable", "summary": ci_gate.unreadable_words(why)}
    try:
        with _transaction(engine) as c:
            wait = ci_gate.record_unreadable(c, project_id=project_id, repository=repository,
                                             why=why, head_sha=sha, pull_request_url=url,
                                             code_task_run_id=run_id)
            out["id"] = wait["id"]
            emit_event(c, project_id, "code_task.ci_waited", "boss", "code_task_run", run_id,
                       {"pull_request_url": url, **out})
    except Exception:  # noqa: BLE001 — recording must never sink the finished PR
        _log_caught(logger)
        logger.warning("could not record unreadable CI for %s", run_id, exc_info=True)
    return out


def _anchored_findings(summary: str, root, *, stage: str, header: str) -> str:
    """A review pass as line-anchored instructions, with the code quoted at each place.

    Falls back to the raw summary when nothing parsed. A reviewer that ignores the FINDING
    contract must still reach the implementer — dropping its words because they were badly
    formatted would turn a formatting problem into a quality one.
    """
    comments = review_comments.parse_findings(summary or "", stage=stage)
    rendered = review_comments.render_for_implementer(comments, root) if comments else ""
    if rendered:
        return f"{header}\n{rendered}"
    return f"{header}\n" + (summary or "")[:3000]


def _targeted_fix_prompt(findings: str, round_i: int) -> str:
    """In-run convergence (review → implementer conversation): hand the panel's CONCRETE
    findings back to the implementer, which resumes its own warm session and fixes only
    what was flagged — no pipeline re-run, no cold context."""
    return (
        f"--- REVIEW CONVERGENCE ROUND {round_i} ---\n"
        "The independent review panel found the following CONCRETE issues in your "
        "implementation. Fix ONLY these findings — smallest correct change. Do NOT "
        "refactor unrelated code, do NOT touch any test file, and keep every "
        "currently-passing behavior intact. Run the tests to confirm they still pass, "
        "then end with a one-line summary of what you fixed.\n\n"
        f"{_carried(findings)}\n"
    )


def _repair_resume_prompt(evidence: str, attempt: int) -> str:
    """Resume-mode repair (token optimization): the implementer's session already holds
    the full task context and its own work, so the follow-up sends ONLY the evidence —
    the rest is warm prompt-cache reads instead of a cold re-ingestion."""
    return (
        f"--- REPAIR ATTEMPT {attempt} ---\n"
        "Your implementation did NOT pass BOSS's authoritative check (BOSS ran the tests "
        "itself; your self-report is not trusted). The tests are FROZEN and correct — do "
        "NOT edit, delete, or weaken any test file. Fix ONLY the implementation. Concrete "
        f"evidence from the failed check:\n{_carried(evidence)}\n"
    )


def carried_implement_session(fctx, *, agent, model, stage: str = "implement") -> Optional[str]:
    """The parent attempt's implement session id, when THIS attempt may resume it — or None,
    which is a cold start exactly as before (BOSSAPP-1001).

    A repair round used to pay a fresh CLI session per attempt: the ~34k preamble plus the whole
    repo re-onboarded, to patch work the parent's session already holds warm (audit BOSSAPP-997:
    ~78% of claude-sonnet-5 spend was cache re-read/write from cold starts). retry_code_task
    carries the parent's implement session (`resume_implement_session`, recorded on the run as
    `state.impl_session`), and the child's FIRST implement pass — which for a cross-run repair IS
    the repair — resumes it, sending only the findings as the next user turn.

    Never-when (each returns None, i.e. today's cold start):
      * any stage but the implementer's own ("implement"/"solo"): a reviewer or test author must
        NEVER inherit the builder's conversation — review independence is judged, not assumed;
      * the engine cannot resume (capabilities.resume False), or the id is one BOSS issued for a
        sessionless engine (SESSION_PREFIX): that names a process-local ledger entry a new worker
        does not hold, and "resuming" it would silently DROP the task context;
      * a different engine or model than the session ran on: a conversation is never switched to
        another model mid-flight (same rule as the in-run `_same_route` guard).

    A resume that then FAILS (expired session, engine error) falls back to the cold start at the
    call site — degradation only ever re-adds the old cost.
    """
    rec = (fctx or {}).get("resume_implement_session")
    if not isinstance(rec, dict):
        return None
    if stage not in ("implement", "solo"):
        return None
    sid = str(rec.get("session_id") or "").strip()
    if not sid or sid.startswith(SESSION_PREFIX):
        return None
    if not capabilities_of(agent).resume:
        return None
    if str(rec.get("engine") or "") != str(getattr(agent, "engine", "") or ""):
        return None
    if str(rec.get("model") or "") != str(model or ""):
        return None
    return sid


def _cross_run_resume_prompt(evidence: str, attempt: int) -> str:
    """The repair child's first turn when it RESUMES the parent attempt's implement session:
    only the findings travel — the task, the repo and the session's own work are warm cache
    reads. The tree note matters: the child runs in a FRESH checkout of the lineage branch
    (a new directory seeded with the session's work), so the session's memory of file contents
    may be stale even though the paths hold."""
    return (
        f"--- REPAIR ATTEMPT {attempt} (resuming your implement session) ---\n"
        "This build did NOT pass its quality gates, and you are resuming your own session to "
        "repair it. Your working directory is a FRESH checkout that already contains your "
        "earlier work: paths from earlier turns hold relative to the current working directory, "
        "but THE TREE IS THE TRUTH — re-read a file before editing it rather than trusting your "
        "memory of it (a checkpoint rewind or a seeded workspace may differ from your last "
        "turn). The tests are FROZEN and correct — do NOT edit, delete, or weaken any test "
        "file. Address EVERY finding below with the smallest correct change, run the tests, and "
        "end with a one-line summary of what you fixed.\n"
        f"The findings:\n{_carried(evidence)}\n"
    )


def _solo_prompt(title, instructions, criteria, test_cmd, *, iac=False, web=False, app_root=None):
    if web:
        scope = f"`{app_root}/`" if app_root else "the app directory"
        return (
            _ctx_block(title, instructions, criteria)
            + "You are a software engineer. Implement the web app AND the tests that "
            f"`{test_cmd}` will run inside {scope}.\n\n"
            "RULES:\n"
            f"- Work ONLY under {scope}. Do not edit sibling apps.\n"
            + ("- Write JS/TS API and e2e tests, not Python unittest.\n" if _wants_e2e()
               else "- Write JS/TS tests, not Python unittest.\n" + _deferred_e2e_note())
            + f"- Run `{test_cmd}` from {scope} when a chunk of work is finished, and iterate "
            "until it passes. "
            "Create parent directories for SQLite/data files before opening them.\n"
            + _run_declaration_rule() + _KEEP_MONITORING
            + "- Never ask the user clarification questions mid-build; if anything is ambiguous, "
            "pick the most reasonable engineering reading and proceed.\n"
            + "- Do NOT commit. End with a one-line summary of what you built.\n"
            + FIRST_PASS_CHECKLIST
            + (_IAC_GUIDANCE + _IAC_QA_GUIDANCE if iac else "")
        )
    return (
        _ctx_block(title, instructions, criteria)
        + "You are a software engineer. Implement the task above AND write tests for it, then make "
        "the tests pass. This is a low-risk task, so one agent does both.\n\n"
        "RULES:\n"
        "- Create the implementation file(s) and stdlib `unittest` test file(s).\n"
        f"- Run `{test_cmd}` when a chunk of work is finished, and iterate until it passes. "
        "Do NOT commit.\n"
        + "- " + SECRETS_FROM_ENV_RULE + "\n"
        + _run_declaration_rule() + _KEEP_MONITORING
        + "- Never ask the user clarification questions mid-build; if anything is ambiguous, pick "
        "the most reasonable engineering reading and proceed.\n"
        + "- End with a one-line summary of what you built.\n"
        + (_IAC_GUIDANCE + _IAC_QA_GUIDANCE if iac else "")
    )


def _implementer_answers(engine, run_id: str, project_id: str) -> str:
    """THE OTHER SIDE OF THE CONVERSATION: the implementer's FIXED / DISPUTED answer to each
    review comment, for the reviewer's next round. Without it a re-review saw only its own
    findings, so a DISPUTED finding was never judged by anyone (CX PR #24: 7 disputed, 0
    settled). Empty when nothing was answered."""
    try:
        with _transaction(engine) as c:
            row = c.execute(sql(
                "SELECT finalize_ctx FROM code_task_runs WHERE id=:id AND project_id=:p"),
                {"id": run_id, "p": project_id}).mappings().first()
    except Exception:  # noqa: BLE001 — no record, no answers to show
        _log_caught(logger)
        return ""
    stored = ((row or {}).get("finalize_ctx") or {}).get("review_comments") or []
    lines = []
    for entry in stored:
        if not isinstance(entry, dict) or not entry.get("response_kind"):
            continue
        where = (f"{entry.get('path')}:{entry.get('line')}" if entry.get("path")
                 and entry.get("line") else "(no single line)")
        lines.append(f"- [{review_comments.priority_label(str(entry.get('severity') or ''))}] "
                     f"{where} — {str(entry.get('body') or '')[:400]}\n"
                     f"    IMPLEMENTER: {str(entry.get('response_kind')).upper()} — "
                     f"{str(entry.get('response') or '')[:600]}")
    if not lines:
        return ""
    return ("THE IMPLEMENTER'S ANSWERS to the review comments. For each DISPUTED one, judge their "
            "reason against the code: if it holds, say in one line `ACCEPTED: <path:line> — why`; "
            "if it does not, raise the finding again in the FINDING format with your "
            "counter-argument. A P1 is accepted only on evidence in the code, never on the "
            "implementer's say-so. For each FIXED one, confirm it in the code.\n"
            + "\n".join(lines)[:8000] + "\n\n")


def _fix_round_change(prior_findings: str, fixed: dict, answers: str = "") -> str:
    """WHAT A FAILED SEAT RE-REVIEWS AFTER A FIX ROUND: its own findings, and only the files
    the fix changed. A HelpDesk-lite round re-reviewed the whole change from scratch (review_code
    5 and 3 min per round) to confirm two fixes. Unchanged code was already judged; the seat
    confirms its findings are resolved and looks for a NEW blocking defect in the fixed lines.
    Findings still block: a finding the fix did not resolve is raised again."""
    files = review_input.build(dict(fixed)).block()
    return ("FIX ROUND RE-REVIEW. You reviewed this change before and raised the findings below. "
            "The implementer has since changed ONLY the files inlined after them. (1) For each "
            "of your blocking findings, confirm it is resolved; raise it again, in the same "
            "FINDING format, if it is not. (2) Check these changed files for a NEW blocking "
            "defect. Do not re-review unchanged code: it was judged already.\n\n"
            "YOUR PREVIOUS FINDINGS:\n" + str(prior_findings or "")[:6000] + "\n\n"
            + (answers or "")
            + "WHAT THE FIX CHANGED:\n" + files)


def _record_review_scope(engine, run_id: str, modes: dict) -> None:
    """Keep each scopable seat's review mode ON THE RUN (finalize_ctx.review_scope: {seat:
    scoped|full}), not only in an event: a SCOPED pass re-read only the repair's delta, so it
    never clears an earlier failure of that seat's gate on the merge card
    (acceptance_gate.lineage_failures). A seat once scoped in this run stays scoped here."""
    try:
        with _transaction(engine) as c:
            row = c.execute(sql("SELECT finalize_ctx->'review_scope' FROM code_task_runs "
                                "WHERE id = :id"), {"id": run_id}).scalar()
            held = row if isinstance(row, dict) else (json.loads(row) if row else {})
            merged = {s: (repair_review_scope.SCOPED
                          if repair_review_scope.SCOPED in (held.get(s), m) else m)
                      for s, m in {**held, **modes}.items()}
            c.execute(sql(
                "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) "
                "|| jsonb_build_object('review_scope', CAST(:m AS JSONB)) WHERE id = :id"),
                {"m": json.dumps(merged), "id": run_id})
    except Exception:  # noqa: BLE001 — unrecorded reads as not cleared (fail closed)
        _log_caught(logger)


def _repair_review_scope_blocks(engine, *, run_id: str, project_id: str, fctx: dict,
                                change: "review_input.ChangeUnderReview", baseline: dict,
                                enabled: bool = True) -> dict:
    """{seat: scoped change block} for a repair attempt's first panel; {} = every seat reviews
    the whole change, as before. One `code_task.repair_review_scope` event says which mode
    each scopable seat ran and why, so the shortcut is never invisible.

    The parent's own record decides: its review rounds (what each seat judged, and its
    findings), its failing-test output and the operator's fix note (which files a repair may
    legitimately touch). Any doubt — no parent, no recorded review, an unreadable record — is
    the FULL review."""
    parent_id = str((fctx or {}).get("parent_run_id") or "").strip()
    if not parent_id or not enabled or change.empty:
        if parent_id:
            _record_review_scope(engine, run_id,
                                 {s: repair_review_scope.FULL
                                  for s in repair_review_scope.SCOPABLE_SEATS})
        return {}
    parent = None
    try:
        with _transaction(engine) as c:
            parent = load_code_task_run(c, parent_id)
    except Exception:  # noqa: BLE001 — no parent record: the full review, as before
        _log_caught(logger)
    pf = (parent or {}).get("finalize_ctx") or {}
    ps = (parent or {}).get("state") or {}
    if isinstance(pf, str):
        try:
            pf = json.loads(pf)
        except ValueError:
            pf = {}
    if isinstance(ps, str):
        try:
            ps = json.loads(ps)
        except ValueError:
            ps = {}
    rounds = [r for r in (pf.get("review_rounds") or []) if isinstance(r, dict)]
    # WHAT NAMES A FILE THE REPAIR MAY TOUCH: every seat's recorded findings, the comments the
    # parent's review left, the failing test output, and the operator's fix note.
    named = [str((s or {}).get("summary") or "") for r in rounds
             for s in (r.get("seats") or {}).values()]
    named += [f"{c.get('path') or ''} {c.get('body') or ''}"
              for c in (pf.get("review_comments") or []) if isinstance(c, dict)]
    if set(pf.get("failing_gates") or []) & {"written_tests_pass", "nothing_broke"}:
        named.append(str(ps.get("last_verify_output") or "")[-8000:])
    named += [str((h or {}).get("fix_note") or "")
              for h in ((fctx or {}).get("feedback_history") or []) if isinstance(h, dict)]
    blocks, record = {}, {}
    for seat in repair_review_scope.SCOPABLE_SEATS:
        p = repair_review_scope.plan(seat, parent_run_id=parent_id if parent else "",
                                     parent_rounds=rounds, current=change, baseline=baseline,
                                     named_text="\n".join(named), is_test=_is_test_path)
        record[seat] = p.record()
        if p.scoped:
            blocks[seat] = repair_review_scope.render(p)
    _record_review_scope(engine, run_id, {s: r["mode"] for s, r in record.items()})
    try:
        with _transaction(engine) as c:
            emit_event(c, project_id, "code_task.repair_review_scope", "boss", "code_task_run",
                       run_id, {"parent_run_id": parent_id, "seats": record})
    except Exception:  # noqa: BLE001 — the record must not stop the review
        _log_caught(logger)
    return blocks


def _render_change_for_review(files, *, max_total: int = 48000, max_per_file: int = 12000) -> str:
    """The exact files this task added/modified, inlined into the review prompt so a reviewer
    JUDGES the change instead of spending dozens of agentic turns (git diff / ls / cat / grep) to
    REDISCOVER what changed. That rediscovery — not model quality or retries — was the dominant
    review latency. Capped so a large diff can't blow the context; the reviewer can still open any
    file in the read-only tree for more depth."""
    live = (dict(files) if isinstance(files, dict)
            else {fc.path: fc.content for fc in files})
    return review_input.render(review_input.build(live), max_total=max_total,
                               max_per_file=max_per_file)


def _change_clause(change: str) -> str:
    """The 'here is the change, judge THIS' preamble shared by every reviewer."""
    if not change:
        return ""
    return ("THE CHANGE UNDER REVIEW — the exact files this task added or modified is inlined "
            "below. Judge THIS change directly; you already have it, so do NOT spend turns running "
            "git diff or hunting the repo. Open another file in the read-only tree ONLY if you "
            f"genuinely need more context.\n{change}\n\n"
            + review_input.reviewed_clause())


def _operator_review_block(engine, run_id: str, project_id: str) -> str:
    """WHAT THE OPERATOR ASKED FOR, handed to every reviewer as P1 checks.

    Steers and fix notes reached only the implementer's prompt; the reviewers judged the
    original brief and passed PRs the operator had sent back (KG P6a PR #25: "passed — no
    blocking defect found" while 4 of the operator's 8 points were not done). One source: the
    steers the run applied (`applied_guidance`) and the latest fix note (`feedback_history`)."""
    try:
        with _transaction(engine) as c:
            row = c.execute(sql(
                "SELECT finalize_ctx FROM code_task_runs WHERE id=:id AND project_id=:p"),
                {"id": run_id, "p": project_id}).mappings().first()
    except Exception:  # noqa: BLE001 — no record, nothing extra to judge
        _log_caught(logger)
        return ""
    fctx = (row or {}).get("finalize_ctx") or {}
    if isinstance(fctx, str):
        try:
            fctx = json.loads(fctx)
        except ValueError:
            return ""
    points = []
    note = str(((fctx.get("feedback_history") or [{}])[-1] or {}).get("fix_note") or "").strip()
    if note:
        points.append(note)
    for item in fctx.get("applied_guidance") or []:
        text = str((item or {}).get("text") or "").strip() if isinstance(item, dict) else ""
        if text and text not in points:
            points.append(text)
    if not points:
        return ""
    body = "\n\n".join(f"[{i}] {p}" for i, p in enumerate(points, start=1))[:12000]
    return ("THE FEEDBACK THIS ATTEMPT MUST ADDRESS (the operator's review and any repair note "
            "on earlier attempts). Every point below is a P1: check each "
            "one against the code itself, and for any point that is not done, emit a FINDING: "
            "MAJOR (or BLOCKER) that names the point and where it is missing. A change that "
            "leaves one undone is REFUTED, whatever else it gets right.\n" + body + "\n\n")


def _review_prompt(title, criteria, *, instructions="", ui=False, change="", operator="",
                   ctx=True, blast_radius=None):
    # `ctx=False` for a merged-panel section (review_panel.combined_prompt): the task context
    # and the shared change are in the prompt ONCE, not once per seat.
    br_clause = ""
    if isinstance(blast_radius, dict) and (blast_radius.get("callers") or blast_radius.get("flows")):
        callers = ", ".join(str(c) for c in (blast_radius.get("callers") or [])[:12])
        flows = ", ".join(str(f) for f in (blast_radius.get("flows") or [])[:12])
        br_clause = (
            "BLAST RADIUS IN SCOPE (PE-C): Verify that this change does NOT break existing "
            "callers or flows even if they were not explicitly named in the task prompt.\n"
            + (f"  Callers: {callers}\n" if callers else "")
            + (f"  Flows: {flows}\n" if flows else "")
            + "\n"
        )
    return (
        (_ctx_block(title, instructions, criteria) if ctx else "")
        + (operator or "")
        + "You are an adversarial code reviewer with FRESH context — you did NOT write this code or "
        "these tests. Try HARD to break the change: read the implementation and the tests and look "
        "for a REAL correctness or edge-case failure (invalid inputs, empty/boundary values, case "
        "sensitivity, error handling, off-by-one, or broken existing callers).\n\n"
        + _change_clause(change)
        + ci_gate.review_clause_for(change)
        + br_clause
        + "Judge against BOTH the stated task/acceptance criteria AND any existing callers or "
        "flows in the blast radius that this change could break. A concern about unrequested new "
        "features is out of scope; breaking an existing caller or silently relabelling a failure "
        "as success/not_applicable IS an in-scope BLOCKER/MAJOR defect.\n\n"
        "SCOPE CREEP IS THE ISSUE, NEVER THE CURE: in a change to an existing app, files or "
        "machinery the request did not ask for (a Dockerfile, a compose or deploy manifest, a "
        "metrics endpoint, telemetry calls, new documents) are a MINOR finding — 'not asked for, "
        "remove it'. Never ask a change to add more of them.\n\n"
        "Triage by SEVERITY: a MINOR finding (style, a robustness nicety, a missed edge case that "
        "no acceptance criterion requires) is a RECOMMENDATION — list it, but it must NOT drive the "
        "verdict. Refute ONLY for a defect that materially violates the task or a criterion.\n\n"
        + (design_prompts.design_review_clause() + "\n\n" if ui else "")  # APP-2: incoherence in scope for UI
        + "For EVERY defect you find, emit one line in EXACTLY this form. SAY WHERE: give the\n"
        "file and line the defect is ON, the way you would leave a comment on a pull request.\n"
        "A reviewer who says only 'error handling is weak' hands the implementer a search\n"
        "problem on top of a fix, and on a large change it will guess wrong.\n\n"
        "  FINDING: <SEVERITY> <path>:<line> — <what is wrong there>\n\n"
        "Severity is graded, and it is what decides whether the change ships — grade honestly:\n"
        "  FINDING: BLOCKER app/pay.py:88 — data loss, security hole, or the feature does not work\n"
        "  FINDING: MAJOR   lib/rules.py:14 — an acceptance criterion is materially violated\n"
        "  FINDING: MINOR   ui/card.tsx:31 — a real but non-blocking defect (cosmetic, rare edge case)\n"
        "  FINDING: NIT     lib/util.py:7 — style or preference\n"
        "The pull request shows these as priorities: BLOCKER and MAJOR are P1 (must be fixed "
        "before merge), MINOR is P2 (should be fixed), NIT is P3 (optional).\n"
        "If a defect genuinely has no single location (something MISSING, or spread across the\n"
        "change) omit the path and say so in the text — an unanchored finding still counts.\n"
        "List MINOR/NIT findings too — they are recorded and fixed as separate follow-up work, so "
        "you lose nothing by grading accurately. Do NOT inflate a cosmetic issue to MAJOR to force "
        "attention, and do NOT suppress one to let the change through.\n\n"
        + "Do NOT edit any files. End your response with EXACTLY one final line:\n"
        "  VERDICT: REFUTED   — ONLY if you found a CONCRETE defect that violates the task/criteria.\n"
        "  VERDICT: SURVIVED  — if the change satisfies the task and criteria. This is the default "
        "when you did not find a real, in-scope defect.\n"
    )


def _scope_remediation_review(result: Optional[dict], remediation: Optional[dict],
                              root: Any) -> tuple[Optional[dict], list[dict]]:
    """A remediation's review held to THIS run's original file (remediation_review, video 2
    run 8): a finding about something neither the original nor the delivered file has is set
    aside; one on the partner's own line keeps blocking and says it is the partner's, for a
    person. Unchanged for any other build."""
    if not result or not remediation or root is None:
        return result, []
    from . import remediation_review as _rem_review

    target = str(remediation.get("output") or remediation.get("input") or "")
    try:
        delivered = (Path(root) / target).read_text(errors="replace") if target else None
    except OSError:
        delivered = None
    summary, demoted = _rem_review.scope_summary(
        str(result.get("summary") or ""), target=target,
        original=remediation.get("_input_text"), delivered=delivered,
        inputs=tuple(str(p) for p in (remediation.get("input"), remediation.get("original_path"))
                     if p))
    if not demoted:
        return result, []
    return {**result, "summary": summary, "not_this_fix": demoted}, demoted


# Severity ladder for the review gate. Index = how blocking it is; a finding at or above the
# configured threshold fails `code_review_passed`, everything below is recorded as follow-up work.
_SEVERITY_ORDER = ["nit", "minor", "major", "blocker"]


def _parse_findings(summary: str, *, stage: str | None = None) -> list[dict]:
    """Extract the reviewer's machine-readable FINDING lines, with their locations.

    Returns [] when the reviewer emitted none, which the caller MUST treat as "no structured
    signal" and fall back to the binary verdict — an empty list here never means "clean".

    Delegates to `review_comments.parse_findings` so the gate and the pull-request comments are
    reading the same lines; two parsers for one contract is two chances to disagree about
    whether a change is safe. `path`/`line` are None for an unanchored finding, and `text` is
    kept so every existing caller is unaffected.
    """
    return [
        {"severity": c.severity, "text": c.body[:300], "path": c.path, "line": c.line,
         "end_line": c.end_line, "stage": c.stage}
        for c in review_comments.parse_findings(summary or "", stage=stage)
    ]


def _review_gate_from_findings(
    summary: str,
    verdict: str,
    block_severity: str = "major",
    *,
    unchanged_context: Optional[dict[str, Any]] = None,
    bar: Optional[str] = None,
) -> tuple[bool, list[dict], list[dict]]:
    """Decide `code_review_passed` from graded findings instead of a single bit.

    Returns (passed, blocking, non_blocking). When the reviewer emitted no structured findings
    we defer entirely to ``verdict`` — the pre-existing fail-closed behaviour — so a model that
    ignores the FINDING contract can never accidentally turn a refutation into a pass.
    """
    findings = _parse_findings(summary)
    if not findings:
        light = str(block_severity or "").strip().lower() in ("blocker", "none")
        if light and verdict in ("refuted", "not_run", "hollow"):
            # THE LIGHT LANE (quality_bar, standard/prototype): a review that refuted the change
            # but named no issue, or that never saw the change, cannot block a normal build —
            # nobody could act on it. It is a FOLLOW-UP on the gate (`bar_followup`: the caller
            # records it with gates.note_followup, never as a plain pass), carrying the
            # reviewer's own words; BOSS's follow-up build re-reviews. Production re-checks it
            # (quality_bar.production_needs).
            words = " ".join(str(summary or "").split())[-600:]
            text = ("The review refuted the change but couldn't name its issue (no FINDING "
                    f"line); re-review and fix what it meant. Its words: {words or '(none)'}"
                    if verdict == "refuted" else
                    "The review did not see the change; BOSS re-reviews it in the follow-up.")
            return True, [], [{"severity": "major", "path": None, "line": None, "stage": None,
                               "end_line": None, "bar_followup": True, "text": text}]
        return verdict == "survived", [], []
    if unchanged_context is not None:
        from . import review_tools

        findings = review_tools.classify_unchanged_findings(
            findings,
            prev_files=unchanged_context.get("prev_files"),
            curr_files=unchanged_context.get("curr_files"),
            prior_summary=str(unchanged_context.get("prior_summary") or ""),
            stage=unchanged_context.get("stage"),
        )
    try:
        floor = _SEVERITY_ORDER.index((block_severity or "major").strip().lower())
    except ValueError:
        # "none" (the prototype bar): no severity blocks; anything else unknown is "major".
        floor = (len(_SEVERITY_ORDER) if str(block_severity).strip().lower() == "none"
                 else _SEVERITY_ORDER.index("major"))
    demote = _quality_bar.demote_newly_noticed(bar or _quality_bar.DEFAULT)
    blocking: list[dict] = []
    non_blocking: list[dict] = []
    for f in findings:
        if f.get("newly_noticed") and "newly noticed" not in str(f.get("text") or "").lower():
            f = {**f, "text": f"[newly noticed] {f.get('text') or ''}"}
        if _SEVERITY_ORDER.index(f["severity"]) >= floor:
            if f.get("newly_noticed") and demote:
                non_blocking.append(f)
            else:
                blocking.append(f)
        else:
            non_blocking.append(f)
    return (not blocking), blocking, non_blocking


def _test_arbiter_prompt(title, criteria, *, instructions="", test_output="", change=""):
    """Rule on a FAILING test: is the code wrong, or did the test author encode the criteria wrong?

    Frozen tests are the moat — the implementer must never edit its own oracle. But a test that
    asserts something the criteria never required is unsatisfiable, and the run then burns every
    repair round against it. This is the independent third opinion that breaks that deadlock.
    """
    return (
        _ctx_block(title, instructions, criteria)
        + "You are an INDEPENDENT test arbiter. You did NOT write this code and did NOT write "
        "these tests. A test is currently FAILING. Decide ONE thing: is the IMPLEMENTATION wrong, "
        "or is the TEST wrong?\n\n"
        "A test is WRONG only when it asserts something the task and acceptance criteria never "
        "required — it invents a stricter contract, hard-codes an incidental detail (exact "
        "wording, ordering, whitespace, a specific colour), or contradicts a stated criterion. "
        "A test is RIGHT — and the code is wrong — whenever it checks something the criteria DO "
        "require, even if satisfying it is awkward or the implementation would need real work.\n\n"
        "Default to CODE_WRONG. Ruling TEST_WRONG lets an agent rewrite the oracle, so it demands "
        "a concrete, quotable justification tied to the criteria. If you are unsure, rule "
        "CODE_WRONG.\n\n"
        f"FAILING TEST OUTPUT:\n```\n{(test_output or '')[:4000]}\n```\n\n"
        + _change_clause(change)
        + "Do NOT edit any files. End your response with EXACTLY one final line:\n"
        "  ARBITER: CODE_WRONG — the test faithfully encodes the criteria; fix the implementation.\n"
        "  ARBITER: TEST_WRONG <test name or file> — the test over-specifies beyond the criteria.\n"
    )


def _parse_arbiter(summary: str) -> tuple[str, str]:
    """-> (ruling, target). Anything unparseable is CODE_WRONG: never amend the oracle by accident."""
    m = re.search(r"(?im)^\s*ARBITER:\s*(CODE_WRONG|TEST_WRONG)\b[\s—:-]*(.*)$", summary or "")
    if not m:
        return "code_wrong", ""
    return m.group(1).lower(), (m.group(2) or "").strip()[:200]


def _test_amend_prompt(criteria, ruling_target: str, rationale: str) -> str:
    """Narrow mandate for the ONE agent allowed to touch a test — and only the arbitrated one."""
    return (
        "An independent arbiter ruled that a TEST is wrong: it asserts more than the agreed "
        f"acceptance criteria require.\n\nTEST AT FAULT: {ruling_target or '(see rationale)'}\n"
        f"ARBITER'S RATIONALE:\n{(rationale or '')[:2000]}\n\n"
        f"ACCEPTANCE CRITERIA (the ONLY contract that counts):\n{criteria}\n\n"
        "Amend ONLY that test, and ONLY so far as to stop asserting what the criteria never "
        "required. Do NOT weaken any assertion that maps to a criterion, do NOT delete the test, "
        "and do NOT touch the implementation — you are fixing the oracle, not making it pass. "
        "State in one line what you changed and why it still enforces the criteria."
    )


def _name_followup_on_pr(github, number: int, followup_run_id: str) -> None:
    """The PR description's follow-ups sentence, rewritten once the follow-up build exists
    (quality_bar.followup_started_body). Never raises (the description is extra)."""
    try:
        body = str((github.pull_request_meta(number) or {}).get("body") or "")
        new = _quality_bar.followup_started_body(body, followup_run_id)
        if new != body:
            github.update_pull_request_body(number, new)
    except Exception:  # noqa: BLE001
        _log_caught(logger)


def _correct_followup_card(engine, decision_id: str) -> None:
    """A merge card that said "N follow-ups queued, BOSS is fixing it" when no follow-up build
    started: its words become "listed for later". Never raises (the card is extra)."""
    try:
        with _transaction(engine) as c:
            row = c.execute(sql("SELECT question, recommendation FROM decisions WHERE id = :d"),
                            {"d": decision_id}).mappings().first()
            rec = (row or {}).get("recommendation")
            rec = json.loads(rec) if isinstance(rec, str) else rec
            card = (rec or {}).get(_quality_bar.CARD_KEY) if isinstance(rec, dict) else None
            if not isinstance(card, dict) or not card.get("queued"):
                return
            fixed = {**card, "queued": False, "handled_by": None}
            before, after = (_quality_bar.followup_words(card),
                             _quality_bar.followup_words(fixed))
            fixed["words"] = after
            c.execute(sql(
                "UPDATE decisions SET question = replace(question, :b, :a), recommendation = "
                "jsonb_set(recommendation || jsonb_build_object('summary', "
                "replace(recommendation->>'summary', :b, :a)), CAST(:path AS text[]), "
                "CAST(:card AS jsonb)), updated_at = now() WHERE id = :d"),
                {"b": before, "a": after, "path": "{" + _quality_bar.CARD_KEY + "}",
                 "card": json.dumps(fixed), "d": decision_id})
    except Exception:  # noqa: BLE001
        _log_caught(logger)


def _already_spawned_followup(engine, parent_run_id: str) -> bool:
    """Has this parent already produced its follow-up task?

    ONCE PER PARENT, NOT ONCE PER ATTEMPT. The existing guard stops a follow-up spawning its
    own follow-up, which bounds the DEPTH of the chain and says nothing about its WIDTH. The
    finalisation path can run more than once for the same run — a lease lost and requeued, a
    job redelivered, a retry — and each pass spawned another identical task.

    Observed: sixteen copies of "Follow-up: deferred review findings — Build path verification",
    all cancelled. Two costs, and the second is worse than the first. Model budget, obviously.
    But `list_code_tasks` returns newest-first, so sixteen duplicates fill the window the chat
    agent reads, and it told the operator "all recent runs are cancelled and have no pull
    request" while the completed run carrying PR #161 sat just below the fold. The agent was
    not wrong about what it could see; it could not see the answer.

    Keyed on the event the spawn already writes, so there is no new state to keep in step.
    """
    from .core import has_event

    try:
        with _transaction(engine) as c:
            return has_event(c, parent_run_id, "code_task.deferred_findings_task")
    except Exception:  # noqa: BLE001 — a check that cannot run must not block a shipped PR
        _log_caught(logger)
        logger.exception("could not check for an existing follow-up on %s", parent_run_id)
        return False


def reverify_ships(*, passed: bool, output: Any, remediation: Any, config_only_lane: bool,
                   landing_paths: Sequence[str], root: Any,
                   classify: Callable[[Any], Any]) -> bool:
    """THE INTEGRITY BARRIER'S RE-VERIFY, JUDGED LIKE THE GATE (video 2, run 7): a tree that
    changed after the gate is re-run, and it ships when the run passed, when the change that
    LANDS is config-only (its checker is its gate: `landing_paths`, never the diff from before
    the gate), or when every failure fails on the base commit too (`classify`, baseline_verify).
    Only a failure the change caused stops the build. Unknown is a failure."""
    if passed:
        return True
    from . import remediation_guards as _rg

    if config_only_lane and _rg.config_only(remediation, list(landing_paths), root=root):
        return True
    try:
        base = classify(output)
    except Exception:  # noqa: BLE001 — unknown: the failure stands
        _log_caught(logger)
        return False
    return base is not None and not getattr(base, "caused", None)


def implement_attempts(max_repair: Any) -> int:
    """THE IMPLEMENT STAGE'S CAP, IN ONE PLACE (video 2, laptop run 6): the first attempt plus
    `repair_max` repairs, the escalation included. `repair_max: 1` ran three attempts (the
    first, a repair, then a "frontier retry" on top of the cap) and escalated two to Opus."""
    try:
        return 1 + max(0, int(max_repair or 0))
    except (TypeError, ValueError):
        return 1


def failure_caused(*, tests_passed: bool, impl_files: Sequence[Any], tests_untouched: bool,
                   baseline: Any, fidelity_ok: Optional[bool], remediation: Any) -> bool:
    """WHETHER THIS ATTEMPT'S FAILURE IS THE CHANGE'S — the one answer the repair loop's "another
    round" and "a pricier model" read, from the same base compare (baseline_verify) the
    nothing-broke gate and the merge gate use (#439/#441). Never a round for a failure that is
    pre-existing or could not run here:

      * a weakened test or an input-fidelity violation is the attempt's own: caused;
      * no change at all: a remediation whose file needs none is not a failure to repair; any
        other build that wrote nothing has not done the task (caused);
      * a failing suite is caused only when the base compare names a caused failure (unknown —
        no base compare — counts as caused)."""
    if not tests_untouched or fidelity_ok is False:
        return True
    if not impl_files:
        return not remediation
    if tests_passed:
        return False
    if baseline is None:
        return True
    return bool(getattr(baseline, "caused", None))


def _remediation_rejects_input(remediation: Any, validation: Any) -> bool:
    """A remediation (fix a given file) whose repository checker still reports open blocking
    findings on it: the file is rejected — the run's workflow says so — never fixed by a
    follow-up BOSS starts on its own. A checker that could not run is not a rejection
    (validators.checks_passed is None then), and a build that is not a remediation is not
    judged here."""
    if not remediation or not isinstance(validation, dict) \
            or validation.get("kind") == "repo_check":
        return False
    from . import validators as _validators_mod

    return _validators_mod.checks_passed(validation) is False


def _workflow_rejects_it(engine, fctx: Any, remediation: Any, validation: Any) -> bool:
    """THE RUN REJECTS THIS BUILD BEFORE ANY MERGE CARD EXISTS (video 2, laptop run 5): a
    remediation its repository checker still rejects (`_remediation_rejects_input`), built for
    a workflow run that routes on its checks (workflow_capability_runner.
    workflow_rejects_on_checks). Its pull request still opens — the run reports it as the
    proposed fix — but no merge question is raised for the run to withdraw a moment later."""
    run_id = str((fctx or {}).get("workflow_run_id") or "") if isinstance(fctx, dict) else ""
    if not run_id or not _remediation_rejects_input(remediation, validation):
        return False
    try:
        from .workflow_capability_runner import workflow_rejects_on_checks

        with _transaction(engine) as c:
            return workflow_rejects_on_checks(c, run_id)
    except Exception:  # noqa: BLE001 — unknown: the card is raised as before
        _log_caught(logger)
        return False


def _findings_to_pass_two(engine, project_id: str, run_id: str, workflow_run_id: str,
                          findings: list[dict]) -> tuple[bool, str]:
    """(follow-up still wanted, why not). When this run's workflow will run its More tests pass
    on this branch next (workflow_capability_runner.pass_two_pending), the findings are put on
    this run (`pass_two_findings`, which that pass's brief carries) and no follow-up starts."""
    from .workflow_capability_runner import PASS_TWO_FINDINGS, pass_two_pending

    try:
        with _transaction(engine) as c:
            if not pass_two_pending(c, workflow_run_id):
                return True, ""
            c.execute(sql(
                "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) "
                "|| jsonb_build_object(CAST(:k AS text), CAST(:f AS jsonb)) WHERE id = :id"),
                {"k": PASS_TWO_FINDINGS, "f": json.dumps(list(findings or [])[:20]),
                 "id": run_id})
            emit_event(c, project_id, "code_task.deferred_findings_to_pass_two", "boss",
                       "code_task_run", run_id,
                       {"workflow_run_id": workflow_run_id, "findings": list(findings)[:20]})
    except Exception:  # noqa: BLE001 — unknown: the ordinary follow-up (still one owner)
        _log_caught(logger)
        return True, ""
    return False, "handed to the workflow's More tests pass, which works on this branch next"


def advisory_followup_findings(failing, evidence: dict, deferred: list) -> list[dict]:
    """The follow-up's findings for a build an advisory profile shipped past failing judgment
    gates: each failing seat's findings verbatim (checks_failing.collect, security first), then
    the below-threshold ones already deferred, without repeating any."""
    from . import checks_failing as _cf

    out: list[dict] = []
    seen: set[str] = set()
    for f in _cf.followup_findings(_cf.collect(failing, evidence)) + list(deferred or []):
        text = " ".join(str(f.get("text") or "").split())
        key = re.sub(r"\W+", " ", text.lower()).strip()
        if not key or any(key in k or k in key for k in seen):
            continue
        seen.add(key)
        out.append(f)
    return out


def _tree_git(root, args: list, index: str):
    """One git of the snapshot/restore pair on a run's tree, with its own temporary index.

    AS THE RUN'S UID (owned_process wraps it through boss-sandbox-exec when the run holds one),
    never with BOSS's: crun_47c3aea2 (Recipe box follow-up, 2026-11-18) ran this `git add -A` as
    the API's uid under umask 022, which created 50 of .git/objects' fan-out directories boss
    0755; the run's own `git add -A` a minute later could not add an object into them
    ("insufficient permission for adding an object to repository database .git/objects") and
    the finished build failed. The temporary index lives in .git, where the run's uid writes."""
    from . import owned_process
    from .git_safety import NO_TREE_CODE, isolated_env

    # PINNED to this tree (as readonly_guard._git): a planted core.worktree or a .git that is a
    # link/gitfile never points the pair at another directory.
    if not stat.S_ISDIR(os.lstat(Path(root) / ".git").st_mode):
        raise OSError(f"{root}/.git is not a real directory")
    env = {**isolated_env({"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8"}),
           "GIT_INDEX_FILE": index, "GIT_DIR": str(Path(root) / ".git"),
           "GIT_WORK_TREE": str(root)}
    return owned_process.run(["git", *NO_TREE_CODE, *args], cwd=str(root), env=env,
                             capture_output=True, text=True, timeout=120)


def _tree_index(root) -> str:
    import uuid

    return str(Path(root) / ".git" / f"boss-tree-{uuid.uuid4().hex[:12]}.index")


def _tree_snapshot(root) -> Optional[str]:
    """The working tree as a git tree object (a temporary index: the real index is untouched),
    or None when it cannot be taken. Includes every non-ignored file, binaries too."""
    index = _tree_index(root)
    try:
        for cmd in (["add", "-A"], ["write-tree"]):
            done = _tree_git(root, cmd, index)
            if done.returncode != 0:
                return None
        return done.stdout.strip() or None
    except Exception:  # noqa: BLE001 — no snapshot: the caller does not rework
        _log_caught(logger)
        return None
    finally:
        with contextlib.suppress(OSError):
            os.unlink(index)


def _tree_restore(root, tree: str) -> bool:
    """Put the working tree back EXACTLY as the snapshot: its files rewritten (a deleted or
    edited one included), and every file the snapshot did not have removed. The files are
    written by the run's uid (as the agent's own), never left BOSS-owned."""
    index = _tree_index(root)
    try:
        if _tree_git(root, ["read-tree", tree], index).returncode != 0:
            return False
        # The snapshot's files FIRST (its .gitignore included), so what counts as "not in
        # the snapshot" is read against the snapshot's ignore rules, never the rework's.
        if _tree_git(root, ["checkout-index", "-a", "-f"], index).returncode != 0:
            return False
        extra = _tree_git(root, ["ls-files", "-o", "--exclude-standard", "-z"], index)
        # Removed WITHOUT following a link on the way (workspace_perms.unlink_nofollow): the
        # run's uid controls this tree, and a listed `d/x` whose `d` it swapped for a link to a
        # BOSS directory after the listing must never cost BOSS a file there.
        from . import workspace_perms

        for rel in filter(None, extra.stdout.split("\0")):
            workspace_perms.unlink_nofollow(root, rel)
        return True
    except Exception:  # noqa: BLE001
        _log_caught(logger)
        return False
    finally:
        with contextlib.suppress(OSError):
            os.unlink(index)


def _ledger_followup(engine, *, project_id: str, parent_run_id: str, parent_root: str,
                     findings: list) -> Optional[dict]:
    """What a follow-up carries, from the findings ledger (acceptance/ledger.followup_spec):
    `findings` recorded as rows first, then the lineage's open rows no live follow-up holds,
    and the frozen contract. None when the ledger cannot be read (the caller then builds the
    task from `findings`, as before): a follow-up is never lost to bookkeeping."""
    from .acceptance import ledger as _ledger

    try:
        with _transaction(engine) as c:
            lin = _ledger.lineage_of(c, parent_run_id)
            lineage = (lin or {}).get("lineage") or parent_root
            _ledger.observe_findings(c, project_id=project_id, lineage=lineage,
                                     run_id=parent_run_id, findings=list(findings or []),
                                     stage="followup", pr_url=(lin or {}).get("pr_url"))
            return _ledger.followup_spec(c, project_id=project_id, lineage=lineage)
    except Exception as exc:  # noqa: BLE001
        _log_caught(logger)
        logger.warning("findings ledger: follow-up of %s built from its findings (%s)",
                       parent_run_id, type(exc).__name__)
        return None


def _spawn_deferred_findings_task(
    engine, settings, jobs, *, project_id, task_id, spec, base_branch,
    findings: list[dict], parent_run_id: str, parent_title: str,
    parent_root: Optional[str] = None, parent_origin: Optional[dict] = None,
    checks_failing: Optional[dict] = None, parent_workflow_run_id: Optional[str] = None,
    person_initiated: bool = False,
):
    """Queue sub-threshold review findings as their own code task on the shipped branch.

    ``person_initiated``: a person asked for it (change_recheck.start_fix, "Fix these"); BOSS's
    own finalize passes False. Only BOSS's own follow-ups are refused after the workflow run
    ended (code_task_service.refuse_after_ended_workflow_run).

    Deferring a finding must never mean losing it: this is what makes "ship the phase over a
    cosmetic defect" safe, because the defect leaves as tracked work rather than as a note in a
    receipt nobody reads. Best-effort by construction — a PR that is already open must not be
    failed by bookkeeping.

    ``checks_failing`` (checks_failing.collect): the parent's PR opened with checks still
    failing after its repair rounds. The task is then those checks' fix — its failing gates
    and open findings come first in ``findings``, security first — and says so.

    BUILT FROM THE FINDINGS LEDGER (BOSSAPP-1216, acceptance/ledger.py): ``findings`` are first
    recorded as ledger rows, and the task carries the lineage's OPEN rows that no live
    follow-up holds — every gap and finding still open across its rounds, not only this run's
    free text — each with its key (F-n), plus the frozen acceptance contract word for word. The
    rows it carries are held by it (`in_progress`) until a check proves them fixed; rows a live
    follow-up already holds are never sent twice, so when nothing is left unheld no task starts.
    When the ledger cannot be read the task is built from ``findings`` as before.
    """
    from .code_task_service import start_code_task
    # ONE CAP PER CAUSE (lineage_cap): the follow-up would be one attempt too many at the
    # cause its parent stopped on.
    with _transaction(engine) as c:
        _made, _cap = _lineage_cap.standing(c, parent_run_id)
        if _made >= _cap:
            emit_event(c, project_id, "code_task.followup_skipped", "boss", "code_task_run",
                       parent_run_id, {"reason": _lineage_cap.words(_made),
                                       "attempts": _made, "cap": _cap})
            return None
    limit = 40 if checks_failing else 20
    plan = _ledger_followup(engine, project_id=project_id, parent_run_id=parent_run_id,
                            parent_root=parent_root or parent_run_id, findings=findings)
    if plan is not None and not plan["findings"]:
        return None    # every open row is already carried by a live follow-up
    source = plan["findings"] if plan is not None else list(findings or [])
    lines = [f"- [{str(f['severity']).upper()}] {f['text']}" for f in source if f.get("text")]
    if not lines:
        return None
    # Every open row rides the task (the ledger is the list); the criteria stay bounded.
    body = "\n".join(lines[:max(limit, 80)] if plan is not None else lines[:limit])
    contract_block = (plan or {}).get("contract_block") or ""
    if checks_failing:
        from .checks_failing import headline

        title_lead = "Follow-up: checks failing"
        why = ("The parent change's pull request opened with these checks still FAILING after "
               f"its repair rounds ({headline(checks_failing)}), so it is a draft and is not "
               "merged until they pass or a person decides. Make every failing check pass and "
               "fix every open finding below on top of the shipped branch, security first.")
        heading = "FAILING CHECKS AND OPEN FINDINGS"
    else:
        title_lead = "Follow-up: deferred review findings"
        why = ("The parent change shipped with these review findings still open (graded below "
               "the blocking threshold, or recorded as advisory by its profile), so they were "
               "deferred to this task. Fix them on top of the shipped branch, most severe first.")
        heading = "DEFERRED FINDINGS"
    with _transaction(engine) as c:
        # THE SAME APP. start_code_task stamps an app id from the title when none is given, and
        # "Follow-up: checks failing — <app>" named a different app than <app>: northgate-gateway's
        # follow-up crun_8abe60c6 became app_f6ee… beside its parent's app_115e…, so nothing the
        # app had recorded (its folder, its files) applied to it (BOSSAPP-1307). Inherited exactly
        # as start_followup_task and retry_code_task inherit it.
        try:
            _parent = load_code_task_run(c, parent_run_id) or {}
        except Exception:  # noqa: BLE001 — the lineage root still names the app
            _log_caught(logger)
            _parent = {}
        _pfctx = (_parent.get("finalize_ctx") if isinstance(_parent, dict) else None) or {}
        _app_identity = str(_pfctx.get("app_id") or _pfctx.get("root_run_id")
                            or parent_root or parent_run_id)
        _lineage_tier = _lineage_cap.risk_tier(_parent if isinstance(_parent, dict) else {}, spec)
        new_run = start_code_task(
            c, project_id=project_id, task_id=task_id,
            title=f"{title_lead} — {parent_title}"[:160],
            instructions=(
                f"{why}\n\n"
                f"{heading} (from run {parent_run_id}):\n{body}\n\n"
                + (f"{contract_block}\n\n" if contract_block else "")
                + "Fix ONLY these. Do not refactor beyond them and do not weaken existing tests "
                "or checks."),
            acceptance_criteria=[f"{'Fixed' if checks_failing else 'Deferred finding addressed'}: "
                                 f"{ln[:180]}" for ln in lines[:limit]],
            test_commands=spec.get("test_commands") or [],
            owner=spec.get("owner"), repo=spec.get("repo"),
            base_branch=base_branch,
            # Recursion guard: a follow-up never spawns its own follow-up, so a reviewer that
            # always emits one NIT can't generate an unbounded chain of tasks (and spend).
            #
            # LINEAGE. A follow-up fixes findings ON TOP OF the shipped branch, so it belongs to
            # the same lineage as the run it came from — it is not new work. Spawning it as its
            # own root left root_run_id NULL, and everything keyed on lineage then saw a task
            # with one file to its name: its preview could not tell which app it belonged to and
            # fell back to whatever the repo contained (it showed Sudoku for an N-Queens
            # follow-up), and it cloned the base branch instead of the branch holding the code
            # it was sent to fix. Carrying the root fixes both at the source.
            finalize_ctx={"deferred_from_run": parent_run_id, "is_followup": True,
                          _lineage_cap.STARTED_BY: _lineage_cap.BOSS,
                          "root_run_id": parent_root or parent_run_id,
                          "parent_run_id": parent_run_id,
                          "app_id": _app_identity,
                          # Its instructions are findings, never a brief naming a folder
                          # (verification_target.app_scope; carried by every retry).
                          "instructions_are_findings": True,
                          # WHERE THE APP CAME FROM IS A PROPERTY OF THE APP.
                          #
                          # `retry_code_task` already carries `origin` forward; a follow-up is
                          # created fresh and did not, so it had none. The card's spine narrates
                          # the newest COMPLETED run — which for a shipped app is usually this
                          # follow-up — and therefore reported "Research: none / Spec: none" for
                          # an app that came from a panel and has a PRD. Same reasoning as the
                          # root_run_id note above: lineage must survive the hop.
                          **({"origin": parent_origin} if parent_origin else {}),
                          # AND THE WORKFLOW RUN IT BELONGS TO. Without it the follow-up's merge
                          # approval was invisible on the run: helpdesk-ai's run showed "More
                          # tests: waiting" while its approval sat elsewhere, and the operator
                          # asked "how does the user know?" (2026-11-06). Retries carry it too.
                          **({"workflow_run_id": parent_workflow_run_id}
                             if parent_workflow_run_id else {}),
                          # The ledger rows it was sent to fix (acceptance/ledger.py).
                          **({"ledger_ids": plan["ledger_ids"]} if plan is not None else {})},
            jobs=jobs, profile=spec.get("profile"),
            # THE LINEAGE'S RISK TIER, never one re-decided from the findings' wording. BOSS's
            # own finding text says "none on a P0 path (startup, auth, health)", and the keyword
            # rule read "auth" as sensitive work: the follow-up of a tier-1 change became tier 3
            # and parked on a plan approval (ENT-REC-52). A security finding still blocks it at
            # its gate; it does not make the same change a different one.
            risk_tier=_lineage_tier,
            # THE SAME REPOSITORY HOST as the build it follows: a follow-up of a build on this
            # machine's local repository is local too (crun_47c3aea2 lost it, 2026-11-18).
            repo_host=spec.get("repo_host") or None,
            # BOSS ITSELF continues this lineage: it acts under the person and grant the lineage
            # was started under (a standing grant, or the workflow run's), never the worker key's.
            continuation=True,
            person_initiated=person_initiated,
        )
        if new_run and plan is not None:
            # THE ROWS IT CARRIES ARE ITS OWN until a check proves them fixed (or it ends).
            from .acceptance import ledger as _ledger

            try:
                with c.begin_nested():
                    _ledger.hold(c, plan["ledger_ids"], followup_run_id=str(new_run))
            except Exception:  # noqa: BLE001 — the follow-up stands; its rows stay open
                _log_caught(logger)
                logger.warning("findings ledger: rows not held by %s", new_run)
        return new_run


# The verdict grammar lives in review_verdict.py so the decision eval (evals/task_rigor,
# family `verdict`) can measure it without importing this module. The old private names stay
# importable: pr_review_again and verifier_meta_eval read them from here.
from .review_verdict import (  # noqa: E402 — re-exported under their old names
    aggregate_panel as _aggregate_panel,
    parse_consistency as _parse_consistency_impl,
    parse_security as _parse_security_impl,
    parse_verdict as _parse_verdict,
    plan_verdict as _plan_verdict,
    refutation_is_substantiated as _refutation_is_substantiated,
)


def _security_prompt(title, *, instructions="", criteria=(), change="", ctx=True):
    return (
        (_ctx_block(title, instructions, criteria) if ctx else "")
        + "You are a security reviewer. Assess the change for EXPLOITABLE vulnerabilities — things an "
        "attacker could actually use: injection (SQL / command / HTML-XSS), auth or access-control "
        "bypass, unsafe secret/credential handling, unsafe deserialization or parsing, SSRF, path "
        "traversal, or a denial-of-service vector reachable from untrusted input.\n\n"
        + _change_clause(change)
        + "Read the change and the implementation. Classify each finding by severity "
        "(CRITICAL / HIGH / MEDIUM / LOW / ADVISORY). Do NOT edit any files.\n\n"
        "Calibrate the VERDICT by SEVERITY — not by whether further hardening is conceivable. A "
        "thorough review can always suggest more defense-in-depth; that alone must NOT fail the gate:\n"
        "  - VERDICT: ISSUES  -> ONLY if at least one CRITICAL or HIGH (exploitable) issue remains.\n"
        "  - VERDICT: CLEAN   -> no exploitable issue; any MEDIUM/LOW/ADVISORY items are acceptable "
        "(list them as recommendations — they do not block).\n\n"
        "End your response with EXACTLY one final line: 'VERDICT: CLEAN' or 'VERDICT: ISSUES'."
    )


_parse_security = _parse_security_impl


def _strengthen_tests_prompt(criteria, planted: str, round_i: int) -> str:
    """The test author's fix round for a weak suite (`tests_strong_enough`): the probe planted a
    one-line bug in the implementation and every test still passed."""
    crit = "\n".join(f"- {c}" for c in (criteria or [])) or "- (none specified)"
    return (
        f"FIX ROUND {round_i} — THE TESTS ARE TOO WEAK. A mutation probe changed ONE line of the "
        "implementation so it no longer meets the spec, and every test still passed. The bug it "
        "planted (already reverted):\n"
        f"{(planted or '(the probe did not say)')[:1500]}\n\n"
        f"ACCEPTANCE CRITERIA:\n{crit}\n\n"
        "Strengthen the tests so a change like that FAILS them: assert the behaviour the criteria "
        "require (values, status codes, boundaries), not only that something ran. Edit ONLY test "
        "files, never the implementation; keep every existing assertion; the suite must still pass "
        "on the current code. End with one line naming what you strengthened.")


def _qa_static_fix_prompt(findings) -> str:
    """QA's one turn on its own tests' typecheck/lint errors, before they are frozen."""
    rows = "\n".join(f"- {f}" for f in list(findings or [])[:60])
    return (
        "YOUR TESTS FAIL THE APP'S OWN TYPECHECK OR LINT. BOSS ran the app's `npm run typecheck` "
        "and `npm run lint` on the tree and these errors are in the test files you wrote:\n"
        f"{rows}\n\n"
        "Fix exactly these lines in the TEST files (types, unused variables, syntax, lint rules), "
        "keeping what every test asserts. Imports of implementation modules that do not exist yet "
        "are fine: the implementer writes them next. Do not edit any non-test file and do not add "
        "lint or type suppressions. After this turn the tests are frozen: nobody else may edit "
        "them. End with one line naming what you fixed.")


def _template_tests_home(spec: dict, fctx: dict, instructions: str) -> Optional[str]:
    """The app directory a template's tests belong in: the named app, else the folder the brief
    names ("in the `helpdesk-ai/` folder"), else None (BOSS then leaves the copy to the agent)."""
    named = verification_target.official_app_id(spec, fctx)
    if named:
        return named
    m = re.search(r"\bin (?:the )?`?([a-z0-9][a-z0-9._-]{0,60})/`?\s+(?:folder|directory)",
                  instructions or "", re.IGNORECASE)
    return m.group(1) if m else None


def place_template_tests(root: Path, home: Optional[str]) -> list[str]:
    """Copy the applied template's own test files into `home`/tests/, BEFORE any agent runs.

    BOSS holds them on disk (templates.run_ref). The brief used to ask the agent to copy them
    "as they are", and a HelpDesk AI build spent a 407-second stretch re-typing and diffing them
    against the reference. A file already in place (a repair, a resume) is left as it is.
    Returns the repo-relative paths placed. Never raises: a copy that fails leaves the old
    instruction to the agent."""
    from ..templates import run_ref

    if not home:
        return []
    if run_ref.current().get(run_ref.KIND_ENV) == "connector":
        # A CONNECTOR IS PRE-TESTED in its own test tier (templates.gate.connector_smoke): its
        # suite is not copied into the app, not frozen, and not run by the build.
        return []
    stack_dir = run_ref.current().get(run_ref.STACK_DIR_ENV)
    if not stack_dir:
        return []
    src = Path(stack_dir)
    placed: list[str] = []
    try:
        for f in sorted((src / "tests").rglob("*")):
            if not f.is_file():
                continue
            rel = f"{home.strip('/')}/{f.relative_to(src).as_posix()}"
            dest = Path(root) / rel
            if dest.exists():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            for parent in [dest.parent, *dest.parent.parents]:
                if parent == Path(root) or Path(root) not in parent.parents:
                    break
                with contextlib.suppress(OSError):
                    os.chmod(parent, 0o2777)   # the run's uid writes beside them
            dest.write_bytes(f.read_bytes())
            os.chmod(dest, 0o666)
            placed.append(rel)
    except OSError:
        _log_caught(logger)
    return placed


def _placed_tests_note(placed: list[str]) -> str:
    if not placed:
        return ""
    return ("\n\nTHE TEMPLATE'S TESTS ARE ALREADY IN PLACE. BOSS copied the applied template's "
            "test files into the app, exactly as the template ships them:\n"
            + "\n".join(f"  - {p}" for p in placed[:60])
            + "\nThey are frozen: do NOT re-create, re-type, edit, move or diff them against "
            "$BOSS_TEMPLATE_STACK_DIR. Build the app so they pass.")


def _build_fan_out(engine, project_id, settings) -> int:
    """Parallel sub-agents for a writing stage (project_settings.build_parallelism), 0 for none.

    Never raises: a settings read that fails builds with one agent, exactly as before.
    """
    try:
        from .project_settings import build_parallelism

        with _transaction(engine) as c:
            n = int(build_parallelism(c, project_id, settings) or 0)
        # No more parts than the model limiter lets run AT ONCE (model_rate_limiter, one lane
        # per provider): a sixth part behind a limit of three only queues, it is not parallel.
        n = min(n, max(1, int(getattr(settings, "model_max_concurrency", 3) or 3)))
        return n if n > 1 else 0
    except Exception:  # noqa: BLE001 — speed is never worth failing a build over
        _log_caught(logger)
        return 0


def _record_effort(engine, project_id, run_id, settings) -> None:
    """EFFORT PER STAGE (code_agent.stage_effort): publish the project's writing effort to this
    thread's LLM context, where every CLI step reads its --effort, and record each stage's level
    on the run (state.effort) and as code_task.effort_chosen. Never raises."""
    from .code_agent import WRITING_EFFORT_DEFAULT, effort_map, stage_effort

    writing = WRITING_EFFORT_DEFAULT
    try:
        from .project_settings import effective

        with _transaction(engine) as c:
            writing = str(effective(c, project_id, settings, "build_effort_writing")
                          or WRITING_EFFORT_DEFAULT)
    except Exception:  # noqa: BLE001 — unreadable settings write at the default
        _log_caught(logger)
    writing = stage_effort("implement", writing) or WRITING_EFFORT_DEFAULT
    set_llm_context(effort_writing=writing)
    # THE TEST BUDGET (test_budget), read once with the effort: the QA prompt states it and
    # BOSS counts against it after the test author's stage.
    try:
        from .project_settings import effective

        with _transaction(engine) as c:
            budget = int(effective(c, project_id, settings, "build_test_budget")
                         or TEST_BUDGET_DEFAULT)
    except Exception:  # noqa: BLE001 — the default budget
        _log_caught(logger)
        budget = TEST_BUDGET_DEFAULT
    set_llm_context(test_budget=max(1, budget))
    try:
        efforts = effort_map(writing)
        with _transaction(engine) as c:
            c.execute(sql(
                "UPDATE code_task_runs SET state=jsonb_set(COALESCE(state,'{}'::jsonb), "
                "'{effort}', CAST(:e AS JSONB)), updated_at=now() WHERE id=:id"),
                {"e": json.dumps(efforts), "id": run_id})
            emit_event(c, project_id, "code_task.effort_chosen", "boss", "code_task_run",
                       run_id, {"writing": writing, "stages": efforts})
    except Exception:  # noqa: BLE001 — the record never fails the build
        _log_caught(logger)


#: Failing test names in a test run's output (node:test, vitest/jest, pytest, JUnit-ish).
_FAILED_TEST_RE = re.compile(
    r"^\s*(?:not ok \d+ - (?P<tap>.+)|(?:✗|×|✖|FAIL(?:ED)?)\s+(?P<name>\S.*?))\s*$", re.MULTILINE)


def failing_tests(output: str, limit: int = 20) -> list[str]:
    """The failing tests a test run printed, de-duplicated, at most `limit`."""
    seen: list[str] = []
    for m in _FAILED_TEST_RE.finditer(output or ""):
        name = (m.group("tap") or m.group("name") or "").strip()[:200]
        if name and name not in seen:
            seen.append(name)
        if len(seen) >= limit:
            break
    return seen


def _base_commit_sha(root: Path, base_branch: str) -> Optional[str]:
    """The base commit a build started from, as a sha — None when it cannot be resolved (no
    git, no such ref): a classification that cannot run never blocks the build. Read-only git
    on the run's tree: as the run's uid, pinned, nothing the tree configured (git_safety.tree_git)."""
    from .git_safety import tree_git

    try:
        out = tree_git(root, "rev-parse", str(base_branch), timeout=30)
        if out is not None and out.returncode == 0:
            return out.stdout.strip() or None
    except Exception:  # noqa: BLE001
        _log_caught(logger)
    return None


def _test_cmd_without_paths(test_cmd: str) -> list[str]:
    """``test_cmd`` (the gate's already-expanded command) with every path-like / {tests}
    argument dropped, leaving just the runner and its flags — so a base rerun can append the
    failing ids in their place instead of the whole suite's file list."""
    import shlex

    from .verify_manifest import TESTS_PLACEHOLDER

    tokens = shlex.split(test_cmd or "")
    return [t for t in tokens if t != TESTS_PLACEHOLDER and "/" not in t]


def _remediation_lineage(engine: Any, project_id: str, run_id: str, spec: Any, run: Any) -> bool:
    """This build fixes a given input: its spec declares one, or its lineage's first build did
    (input_fidelity.lineage_contract — a repair or follow-up carries none of its own). Never
    raises: unknown is False."""
    if isinstance(spec, dict) and isinstance(spec.get("remediate"), dict):
        return True
    try:
        fctx = (run or {}).get("finalize_ctx") if isinstance(run, dict) else None
        root = (fctx or {}).get("root_run_id") if isinstance(fctx, dict) else None
        if not root:
            return False
        with engine.connect() as c:
            return _input_fidelity.lineage_contract(c, project_id, run_id, str(root),
                                                    None) is not None
    except Exception:  # noqa: BLE001
        _log_caught(logger)
        return False


def grounded_named_tests(person_brief: Any, instructions: Any, *plan_texts: Any) -> list[str]:
    """The tests THIS run is held to: those the person's brief names, and those its own plan
    names — never one the plan only echoed from the quoted knowledge of other runs (the
    KNOWLEDGE block before the brief). On the laptop chain the corrected file's build was held to
    `TestGwlint_ShippedTenantConfigs_ZeroViolations`, a name only a lesson carried."""
    brief = _input_fidelity.person_brief(person_brief)
    named = _brief_tests.named(brief)
    knowledge = str(instructions or "")[: max(0, len(str(instructions or ""))
                                            - len(str(person_brief or "")))]
    for name in _brief_tests.named(*plan_texts):
        if name not in named and (name not in knowledge or name in brief):
            named.append(name)
    return named


def suite_failures_not_caused(record: Any) -> str:
    """Why a failing suite is not this change's (every failure fails on the base commit too, or
    errored before any assertion), or "" when it may be — the ONE answer the nothing-broke gate,
    the merge gate and the follow-up list read (baseline_verify)."""
    if record is None:
        return ""
    caused = list(getattr(record, "caused", ()) or ())
    pre = list(getattr(record, "pre_existing", ()) or ())
    env = list(getattr(record, "environment", ()) or ())
    if caused or not (pre or env):
        return ""
    names = ", ".join(str(c.test_id) for c in (pre + env)[:6])
    if pre:
        return f"fails on the base commit too, not caused by this change: {names}"
    refused = next((c.reason for c in env if str(c.reason).startswith("couldn't run here")), "")
    if refused:
        return f"{refused}: {names}"        # environment, said as such (never a test failure)
    return f"errored before any assertion, not caused by this change: {names}"


def base_rerun_argv(test_cmd: str, failing_ids: Sequence[str]) -> list[str]:
    """The base rerun of the failing ids, as argv (no shell). A compound command (`go vet ./...
    && go test ./...`) is never one argv: its TEST segment is the one rerun. `go test` reruns
    the failing PACKAGES (`go test -count=1 <import path>…`, baseline_verify.go_packages);
    every other runner keeps its flags with the ids in place of its paths."""
    import re as _re
    import shlex

    segments = [seg.strip() for seg in _re.split(r"&&|\|\||;", test_cmd or "") if seg.strip()]
    test_seg = next((seg for seg in reversed(segments)
                     if _re.search(r"\b(test|pytest|vitest|jest|mocha|spec)\b", seg)),
                    segments[-1] if segments else "")
    tokens = shlex.split(test_seg) if test_seg else []
    if len(tokens) >= 2 and tokens[0] == "go" and tokens[1] == "test":
        flags = [t for t in tokens[2:] if t.startswith("-") and "/" not in t
                 and not t.startswith("-count")]
        # Failure ids are `<pkg>::TestX` (baseline_verify.go_failures): the PACKAGES rerun.
        return ["go", "test", "-count=1", *flags,
                *sorted(baseline_verify.go_packages(list(failing_ids)))]
    return _test_cmd_without_paths(test_seg) + sorted(failing_ids)


def _rerun_test_cmd_on_base(root: Path, base_sha: str, failing_ids: Sequence[str],
                            test_cmd: str, cwd_rel: str = ".") -> str:
    """Only the currently-failing test ids, run once more against the base commit — in a
    worktree created under THIS run's own sandbox directory, dispatched through the same
    sandboxed runner (owned_process, the run's identity, no shell) the normal verify gate
    uses. The evidence that decides whether a failure is caused by this change or was already
    broken before it. Empty string ("unknown") on any failure to run it."""
    import shutil

    from . import owned_process, sandbox_identity

    if not failing_ids:
        return ""
    identity = sandbox_identity.current()
    worktree_dir = (identity.workspace("boss-baseline-") if identity is not None
                    else Path(tempfile.mkdtemp(prefix="boss-baseline-")))
    try:
        # AS THE RUN'S OWN SANDBOX UID (owned_process.run), never boss_run: after the agent has
        # worked, files in the checkout's .git belong to the run's uid/group (e.g. AUTO_MERGE,
        # 0660), and the control plane's git then says "not a git repository". Every base rerun
        # came back empty and L1 labelled every failure "caused" (boss-1, 2026-10-29).
        added = owned_process.run(
            ["git", "-C", str(root), "worktree", "add", "--detach", str(worktree_dir), base_sha],
            capture_output=True, text=True, timeout=120)
        if added.returncode != 0:
            logger.warning("baseline rerun skipped: git worktree add failed (%s): %s",
                           added.returncode, (added.stderr or "")[:300])
            return ""
        run_cwd = (worktree_dir / cwd_rel) if cwd_rel not in (".", "", None) else worktree_dir
        argv = base_rerun_argv(test_cmd, failing_ids)
        result = owned_process.run(argv, cwd=str(run_cwd), capture_output=True, text=True,
                                   timeout=900)
        return (result.stdout or "") + "\n" + (result.stderr or "")
    except Exception:  # noqa: BLE001 — a base rerun that cannot run never blocks the build
        _log_caught(logger)
        return ""
    finally:
        try:
            owned_process.run(
                ["git", "-C", str(root), "worktree", "remove", "--force", str(worktree_dir)],
                capture_output=True, text=True, timeout=60)
        except Exception:  # noqa: BLE001
            _log_caught(logger)
        shutil.rmtree(str(worktree_dir), ignore_errors=True)


_BASELINE_CACHE_DDL = (
    "CREATE TABLE IF NOT EXISTS code_task_baseline_cache_v2 ("
    "project_id TEXT NOT NULL, base_sha TEXT NOT NULL, test_id TEXT NOT NULL, "
    "outcome TEXT NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
    "PRIMARY KEY (project_id, base_sha, test_id))")
_ENVIRONMENT_SIGNATURES_DDL = (
    "CREATE TABLE IF NOT EXISTS code_task_environment_signatures ("
    "project_id TEXT NOT NULL, signature TEXT NOT NULL, seen_count INT NOT NULL DEFAULT 0, "
    "last_seen TIMESTAMPTZ NOT NULL DEFAULT now(), "
    "PRIMARY KEY (project_id, signature))")
#: Applied by the owner's migration (db.SERVICE_SCHEMAS): the app role cannot create tables.
CODE_TASK_CACHE_SCHEMA_SQL = f"{_BASELINE_CACHE_DDL};\n{_ENVIRONMENT_SIGNATURES_DDL}"


def _baseline_cache_ddl(c) -> None:
    c.execute(sql(_BASELINE_CACHE_DDL))


def _load_baseline_cache(engine, project_id: str, base_sha: str) -> dict:
    """Every (test_id -> outcome) already known for this project's base commit, from the
    DB — so the cache survives a process restart and never leaks across projects or base
    commits (L1: baseline-aware verification, acceptance criterion 5)."""
    try:
        with _transaction(engine) as c:
            _baseline_cache_ddl(c)
            rows = c.execute(sql(
                "SELECT test_id, outcome FROM code_task_baseline_cache_v2 "
                "WHERE project_id = :p AND base_sha = :b"),
                {"p": project_id, "b": base_sha}).all()
        return {row[0]: row[1] for row in rows}
    except Exception:  # noqa: BLE001 — a cache that cannot load never blocks the build
        _log_caught(logger)
        return {}


def _save_baseline_cache(engine, project_id: str, base_sha: str, fresh: dict) -> None:
    if not fresh:
        return
    try:
        with _transaction(engine) as c:
            _baseline_cache_ddl(c)
            for test_id, outcome in fresh.items():
                c.execute(sql(
                    "INSERT INTO code_task_baseline_cache_v2 (project_id, base_sha, test_id, outcome) "
                    "VALUES (:p, :b, :t, :o) ON CONFLICT (project_id, base_sha, test_id) "
                    "DO UPDATE SET outcome = :o, updated_at = now()"),
                    {"p": project_id, "b": base_sha, "t": test_id, "o": outcome})
    except Exception:  # noqa: BLE001 — a cache that cannot save never blocks the build
        _log_caught(logger)


def _environment_signature_ddl(c) -> None:
    c.execute(sql(_ENVIRONMENT_SIGNATURES_DDL))


def _record_environment_signatures(engine, project_id: str, run_id: str,
                                   record: "baseline_verify.BaselineRecord") -> None:
    """Every `environment`-classified failure's signature is counted per project — the same
    infra problem (a missing driver, a collection error) recurring across different runs and
    test ids is a platform gap, not a one-off, so a count of 2+ is raised as its own event
    instead of staying buried inside each run's own `baseline_classified` record."""
    if engine is None or not record.environment:
        return
    try:
        for classified in record.environment:
            signature = baseline_verify.environment_signature(classified)
            with _transaction(engine) as c:
                _environment_signature_ddl(c)
                count = c.execute(sql(
                    "INSERT INTO code_task_environment_signatures "
                    "(project_id, signature, seen_count, last_seen) "
                    "VALUES (:p, :s, 1, now()) "
                    "ON CONFLICT (project_id, signature) DO UPDATE SET "
                    "seen_count = code_task_environment_signatures.seen_count + 1, "
                    "last_seen = now() "
                    "RETURNING seen_count"),
                    {"p": project_id, "s": signature}).scalar()
                if count and count >= 2:
                    emit_event(c, project_id, "code_task.environment_signature_recurring", "boss",
                               "code_task_run", run_id,
                               {"signature": signature, "seen_count": int(count)})
    except Exception:  # noqa: BLE001 — a signature count that cannot be saved never blocks a build
        _log_caught(logger)


def classify_against_base(*, project_id: str, root: Path, base_branch: str, test_cmd: str,
                           fail_output: str, cwd_rel: str = ".",
                           cache: Optional[dict] = None,
                           rerun: Optional[Callable[[str, Sequence[str]], str]] = None,
                           engine: Any = None,
                           ) -> Optional["baseline_verify.BaselineRecord"]:
    """L1 baseline-aware verification, wired to the real verify gate: the failing test ids the
    gate just saw, reclassified against the commit the build started from, so a repair round is
    never spent on a failure the change did not cause. `cache`/`rerun` are injectable for tests;
    production reruns only the failing ids through the sandbox runner and caches outcomes in
    `code_task_baseline_cache_v2`, keyed by (project_id, base_sha, test_id)."""
    failing_ids = baseline_verify.extract_test_ids(fail_output)
    if not failing_ids:
        return None
    base_sha = _base_commit_sha(root, base_branch)
    if not base_sha:
        return None
    rerun = rerun or (lambda sha, ids: _rerun_test_cmd_on_base(root, sha, ids, test_cmd, cwd_rel))
    persist = cache is None and engine is not None
    bucket = cache if cache is not None else (
        _load_baseline_cache(engine, project_id, base_sha) if engine is not None else {})
    uncached = [tid for tid in failing_ids if tid not in bucket]
    base_output = None
    if uncached:
        base_output = rerun(base_sha, uncached)
        fresh = baseline_verify.base_outcomes_from_output(uncached, base_output)
        known = {tid: o for tid, o in fresh.items() if o in ("failed", "passed")}
        bucket.update(known)
        if persist and known:
            _save_baseline_cache(engine, project_id, base_sha, known)
    base_outcomes = {tid: bucket[tid] for tid in failing_ids if tid in bucket}
    return baseline_verify.classify(
        failing_ids, fail_output, base_outcomes,
        classify_environment=baseline_verify.default_classify_environment,
        base_output=base_output)


#: The slice of the implement budget kept for the same-model warm fix (pre-mortem finding 11).
WARM_FIX_RESERVE_SECONDS = 360


def implement_work_deadline(deadline: Optional[float], budget_s: int) -> Optional[float]:
    """When the attempts BEFORE the warm fix must stop: WARM_FIX_RESERVE_SECONDS before the
    implement deadline, so the warm fix always has its slice. A budget too small to split (under
    twice the reserve) is not split; no budget, no deadline."""
    if deadline is None or not budget_s:
        return deadline
    if budget_s < 2 * WARM_FIX_RESERVE_SECONDS:
        return deadline
    return deadline - WARM_FIX_RESERVE_SECONDS


def escalation_route_record(route: Optional[dict], last_result: Optional[dict]) -> dict:
    """{engine, model} for an escalation event: the route's, and when the route leaves the
    model to the engine's default (None), the model the last attempt reported running on."""
    route = dict(route or {})
    model = route.get("model") or (last_result or {}).get("model") or None
    return {"engine": route.get("engine") or None,
            "model": model or "(the engine's default model)"}


def escalation_reached_a_stronger_lane(before: Optional[dict], after: Optional[dict]) -> bool:
    """True only when escalation resolved a different engine or model.

    The same pair is not a frontier retry (BOSSAPP-1032). A missing route compares
    as absent, so two empty routes are the same lane."""
    left, right = before or {}, after or {}
    return (left.get("engine"), left.get("model")) != (right.get("engine"), right.get("model"))


def existing_suite_stands(app_tests: list[str]) -> list[str]:
    """The test files a build keeps as its oracle when its test author wrote none: the app's
    own pre-existing suite (in the app's scope), unchanged. Empty when the app has no tests —
    then, and only then, "no test files" is a real failure."""
    return [str(p) for p in (app_tests or []) if str(p).strip()]


def write_tests_exhausted_message(*, stronger_lane: bool, same_lane_retry: bool = False, last_words: str = "",
                                  changed: Optional[Sequence[str]] = None) -> str:
    """What the operator reads when the test author wrote nothing.

    "escalating to a frontier model" is said only when a different lane actually
    ran. The same engine and model is "no stronger lane is configured".

    It says WHAT WAS OBSERVED, never "inspect the tool output" (BOSSAPP-1428): the test
    author's own last words (`last_words`, its run's summary; redacted and cut) and the paths it
    did change (`changed`: none of them a test) — and the next step. It invents no cause."""
    from .failure_words import short

    lead = ("The test author wrote no test files, even after escalating to a frontier model."
            if stronger_lane else
            "The test author wrote no test files, and no stronger lane is configured to try.")
    if same_lane_retry and not stronger_lane:
        lead = "The test author wrote no test files after a correction attempt on the same model."
    said = short(last_words, 160).replace("'", "’")
    words = f" It ended by saying: '{said}'." if said else " It ended without a summary."
    paths = [str(p) for p in (changed or []) if str(p).strip()]
    if paths:
        shown = ", ".join(paths[:5]) + (f" and {len(paths) - 5} more" if len(paths) > 5 else "")
        files = f" It changed {shown} (none of them tests)."
    else:
        files = " It changed no files."
    return (f"{lead}{words}{files} No application test result is available. Next: open this "
            "build in Code Tasks and read the test author's turns, or press Retry with a note "
            "naming the test folder (for example tests/).")


def _implement_budget_seconds(engine, project_id, settings) -> int:
    """build_implement_budget_minutes in seconds; 0 = no budget. Never raises."""
    try:
        from .project_settings import effective

        with _transaction(engine) as c:
            minutes = effective(c, project_id, settings, "build_implement_budget_minutes")
        minutes = int(25 if minutes is None else minutes)
    except Exception:  # noqa: BLE001 — the default budget
        _log_caught(logger)
        minutes = 25
    return max(0, minutes) * 60


def _record_split_off(engine, project_id, run_id, settings, stage: str) -> None:
    """Record on the stage that it runs as ONE session and why (build_streams.split_off), the
    same place and event a split records its stream count, so the choice is never invisible.
    Never raises."""
    try:
        from . import build_streams as _streams

        with _transaction(engine) as c:
            why = _streams.split_off(c, project_id, settings)
            if not why:
                return
            plan = {"n": 1, "why": why, "split": "off"}
            c.execute(sql(
                "UPDATE code_task_runs SET state=jsonb_set(COALESCE(state,'{}'::jsonb), "
                "'{streams}', COALESCE(state->'streams','{}'::jsonb) "
                "|| jsonb_build_object(CAST(:st AS text), CAST(:p AS JSONB))), "
                "updated_at=now() WHERE id=:id"),
                {"st": stage, "p": json.dumps(plan), "id": run_id})
            emit_event(c, project_id, "code_task.streams_chosen", "boss", "code_task_run",
                       run_id, {"stage": stage, **plan})
    except Exception:  # noqa: BLE001 — the record never fails the build
        _log_caught(logger)


# --- Design phase (Wire-Phase 2): standards -> spec -> plan -> review plan, before any code. ---
def _standards_prompt():
    return (
        "You are a senior engineer. Read this repo's existing code and summarise the coding "
        "standards a new change should follow: style, naming, error handling, test conventions, and "
        "file structure. Do NOT edit any files. Output a short bulleted list of the standards."
    )


def _spec_prompt(title, instructions, criteria):
    return (
        _ctx_block(title, instructions, criteria)
        + "You are a product engineer. Turn the task above into a clear, testable specification: a "
        "one-paragraph summary, a change list (added / changed / removed), and a clarified, testable "
        "list of acceptance criteria. Never ask the user questions or pause for clarification "
        "mid-build; if the brief is ambiguous, pick the most reasonable engineering reading and "
        "list your assumptions concisely under `=== ASSUMPTIONS ===`. Do NOT edit any files."
    )


def _plan_self_check_section() -> str:
    """The plan review as a SELF-CHECK section of the session that wrote the plan
    (BOSSAPP-1003, audit 997 §7.6). review_plan was its own fresh CLI session that re-read the
    repository to judge a plan it was handed inline — 88 calls, $42.80/month, nine times the
    plan stage itself. The session that just read the repository re-reads its own plan instead,
    under the SAME contract: the ROUTING: NOT_A_CODE_TASK check and a final PLAN: OK / REVISE
    marker, parsed by the same `review_verdict.plan_verdict`. A session that skips the section
    falls back to the separate review session (`_review_plan_prompt`), so the check never
    silently disappears. The human approve-plan gate is untouched."""
    return (
        "=== PLAN REVIEW ===\nNow change hats: review the plan you just wrote as a design "
        "reviewer would, against the task and the spec/standards above.\n"
        "Classify the user's requested final deliverable, not this planning session's output. "
        "BOSS's read-only planning rule (Do NOT edit any files) applies only to this stage; "
        "it does not prohibit later implementation. Respect any document-only or no-code "
        "restriction in the user's original request.\n"
        "FIRST decide whether this task ASKS FOR CODE at all. It is NOT a coding task ONLY "
        "when its deliverable is inherently a document, research, or a written specification — "
        "e.g. 'write a PRD', 'research the options', 'produce a discovery report' — where the "
        "task does not call for creating or modifying source code. A task that asks you to add "
        "or change code IS a coding task, EVEN IF the new code is a standalone/new module or "
        "the repository already contains unrelated or messy code. If and ONLY if the "
        "deliverable is not code at all, this section must be ONLY this single line:\n"
        "  ROUTING: NOT_A_CODE_TASK — <one-line reason>\n"
        "Otherwise, name the plan's gaps, missing edge cases, and risky choices — and fix the "
        "PLAN section's text for anything material you find, so the plan above is the plan to "
        "build. End this section with EXACTLY one final line:\n"
        "  PLAN: OK\n  PLAN: REVISE\n"
    )


def _plan_prompt(title, spec, *, instructions="", criteria=()):
    return (
        "You are a software architect. Given the spec, write a short technical plan: the files to "
        "add/change, the function signatures, and the key edge cases to handle. Do NOT edit any "
        "files. If the app needs a relational database, end the plan with the line "
        "`database: postgres` (BOSS then gives every build its own PostgreSQL database, "
        "DATABASE_URL in the environment); otherwise end with `database: none`."
        f"\n\nTASK: {title}\n\nORIGINAL REQUEST:\n{_request_text(instructions)}\n"
        f"\nACCEPTANCE CRITERIA:\n{_criteria_lines(criteria)}\n\nSPEC:\n{spec}\n\n"
        "Write the plan as a section starting with the heading line `=== PLAN ===`, then add "
        "this second section:\n\n" + _plan_self_check_section()
    )


_DESIGN_HEADS = (("standards", "STANDARDS"), ("spec", "SPEC"), ("plan", "PLAN"),
                 ("plan_review", "PLAN REVIEW"), ("packages", "WORK PACKAGES"))


def _design_prompt(title, instructions, criteria):
    """Standards, spec, plan, assumptions and self-check from ONE read of the repository."""
    return (
        _ctx_block(title, instructions, criteria)
        + "You are the design lead for this change. Read this repository ONCE, then write six "
        "sections, each starting with its own heading line exactly as shown. Do NOT edit any "
        "files. Never ask the user questions or pause for clarification mid-build: if the brief "
        "or specification is ambiguous or underspecified, pick the most reasonable engineering "
        "reading, proceed cleanly with the implementation, and record every assumption concisely "
        "under `=== ASSUMPTIONS ===`.\n\n"
        "=== STANDARDS ===\nA short bulleted list of the coding standards a new change here "
        "should follow: style, naming, error handling, test conventions, and file structure.\n\n"
        "=== SPEC ===\nA clear, testable specification: a one-paragraph summary, a change list "
        "(added / changed / removed), and a clarified, testable list of acceptance criteria. "
        "Resolve any ambiguity explicitly.\n\n"
        "=== PLAN ===\nA short technical plan: the files to add or change, the function "
        "signatures, and the key edge cases to handle. If the app needs a relational database, "
        "end the plan with the line `database: postgres` (BOSS then gives every build its own "
        "PostgreSQL database, DATABASE_URL in the environment); otherwise end with "
        "`database: none`.\n\n"
        "=== ASSUMPTIONS ===\nEvery assumption made because the brief was ambiguous or "
        "underspecified (one `- ` bullet per assumption; write `NONE` if unambiguous).\n\n"
        + _plan_self_check_section()
        + _parallel_build.design_prompt_section()
    )


def _split_design(text: str) -> dict:
    """The sections of a joint design answer; a missing one is empty (and re-run)."""
    out = {key: "" for key, _ in _DESIGN_HEADS}
    marks = []
    for key, head in (*_DESIGN_HEADS, ("assumptions", "ASSUMPTIONS")):
        flags = re.MULTILINE | (re.IGNORECASE if key == "assumptions" else 0)
        m = re.search(rf"^\s*=+\s*{head}\s*=+\s*$", text or "", flags)
        if m:
            marks.append((m.start(), m.end(), key))
    marks.sort()
    for i, (_start, end, key) in enumerate(marks):
        stop = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        if key in out:
            out[key] = text[end:stop].strip()
    return out


def _extract_assumptions(text: str) -> list[str]:
    """Extract normalized assumption bullets from `=== ASSUMPTIONS ===` (or `### Assumptions`)."""
    raw_block = ""
    marks = []
    for key, head in (*_DESIGN_HEADS, ("assumptions", "ASSUMPTIONS")):
        flags = re.MULTILINE | (re.IGNORECASE if key == "assumptions" else 0)
        m = re.search(rf"^\s*=+\s*{head}\s*=+\s*$", text or "", flags)
        if m:
            marks.append((m.start(), m.end(), key))
    marks.sort()
    for i, (_start, end, key) in enumerate(marks):
        if key == "assumptions":
            stop = marks[i + 1][0] if i + 1 < len(marks) else len(text)
            raw_block = (text or "")[end:stop].strip()
            break
    if not raw_block and text:
        sub = re.search(
            r"^#{1,4}\s*Assumptions\b[^\n]*\n(.*?)(?=^#{1,4}\s+\S|^\s*=+\s*[A-Z]|\Z)",
            text,
            re.IGNORECASE | re.MULTILINE | re.DOTALL,
        )
        if sub:
            raw_block = sub.group(1).strip()
    out: list[str] = []
    seen: set[str] = set()
    for line in raw_block.splitlines():
        cleaned = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", line).strip()
        cleaned = " ".join(cleaned.split())
        if not cleaned or cleaned.lower().rstrip(".") in ("none", "n/a", "no assumptions"):
            continue
        item = cleaned[:300]
        if item not in seen:
            seen.add(item)
            out.append(item)
        if len(out) >= 20:
            break
    return out


def _design_from_approved_prd(engine, project_id, run_id, fctx, *, title, instructions,
                              criteria, root, route) -> Optional[dict]:
    """The design from the APPROVED PRD this build came from, or None to run the full design.

    One read-only session under the plan's route, capped at PRD_DESIGN_MAX_TURNS, maps the PRD's
    solution onto the repo. Records `code_task.design_from_prd` (the short path ran) or
    `code_task.design_from_prd_declined` (why the full design runs instead) — the latter only
    when there WAS an approved PRD, so ordinary builds are not cluttered. Never raises."""
    try:
        with _transaction(engine) as c:
            prd = approved_prd_design.find_approved_prd(c, project_id, fctx or {})
        if prd is None:
            return None
        solution = approved_prd_design.solution_section(prd["markdown"])

        def _declined(why: str) -> None:
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.design_from_prd_declined", "boss",
                           "code_task_run", run_id,
                           {"decision_id": prd["decision_id"], "why": why[:400],
                            "path": "full"})

        if not solution:
            _declined("the approved PRD has no solution / proposed-design section")
            return None
        set_llm_context(stage="design")
        agent, model = route("plan")
        started = time.monotonic()
        answer = agent.run_role(
            approved_prd_design.prompt(_ctx_block(title, instructions, criteria), solution),
            root, read_only=True, model=model,
            max_turns=approved_prd_design.PRD_DESIGN_MAX_TURNS)
        design, why = approved_prd_design.design_from_answer(
            prd, solution, str(answer.get("summary") or ""))
        if design is None:
            _declined(why)
            return None
        design["cost_usd_micros"] = int(answer.get("cost_usd_micros") or 0)
        with _transaction(engine) as c:
            emit_event(c, project_id, "code_task.design_from_prd", "boss", "code_task_run",
                       run_id, {"decision_id": prd["decision_id"], "path": "approved_prd",
                                "seconds": round(time.monotonic() - started, 1),
                                "solution_chars": len(solution),
                                "packages": len(_parallel_build.parse_packages(
                                    design.get("packages")))})
        return design
    except Exception:  # noqa: BLE001 — the full design is always there to fall back to
        _log_caught(logger)
        return None


def _request_text(instructions) -> str:
    """The person's original request as the fallback planner and reviewer read it."""
    return str(instructions or "").strip() or "(not given)"


def _criteria_lines(criteria) -> str:
    """Acceptance criteria as bullet lines, the way every stage's context block shows them —
    never a Python list (`['Reordering persists']`)."""
    if isinstance(criteria, str):
        criteria = [criteria] if criteria.strip() else []
    return "\n".join(f"- {c}" for c in (criteria or []) if str(c).strip()) or "- (none specified)"


def _review_plan_prompt(title, plan, *, instructions="", criteria=()):
    return (
        "You are a design reviewer with FRESH context. FIRST decide whether this task ASKS FOR "
        "CODE at all. It is NOT a coding task ONLY when its deliverable is inherently a document, "
        "research, or a written specification — e.g. 'write a PRD', 'research the options', "
        "'produce a discovery report' — where the task does not call for creating or modifying "
        "source code.\n"
        "Classify the user's final deliverable from ORIGINAL REQUEST, not the temporary "
        "planning assignment. BOSS's read-only planning restriction is stage-local, not a "
        "user prohibition on implementation. A user's own document-only restriction still "
        "applies. Do not infer intent from the title alone.\n"
        "IMPORTANT: a task that asks you to add or change code IS a coding task and goes through "
        "full review — EVEN IF the new code is a standalone/new module, or the repository already "
        "contains unrelated or messy code. Repo tidiness and how 'connected' the new module is are "
        "NOT reasons to reject; they are normal review feedback at most.\n"
        "If and ONLY if the deliverable is not code at all, respond with ONLY this single line and "
        "nothing else:\n"
        "  ROUTING: NOT_A_CODE_TASK — <one-line reason>\n\n"
        "Otherwise, critique the plan below for gaps, missing edge cases, or risky choices, judged "
        "against the task. Do NOT edit any files. End with EXACTLY one final line:\n"
        "  PLAN: OK\n  PLAN: REVISE\n\n"
        f"TASK: {title}\n\nORIGINAL REQUEST:\n{_request_text(instructions)}\n"
        f"\nACCEPTANCE CRITERIA:\n{_criteria_lines(criteria)}\n\nPLAN:\n{plan}"
    )


# Match ONLY the affirmative verdict line "ROUTING: NOT_A_CODE_TASK ..." at line start — NOT a
# prose mention of the token (e.g. "...so it's not the NOT_A_CODE_TASK route"), which a plain
# substring check false-fired on. The token must immediately follow "ROUTING:".
_NOT_A_CODE_TASK_RE = re.compile(r"^\s*ROUTING:\s*NOT_A_CODE_TASK\b", re.IGNORECASE | re.MULTILINE)
#: The routing recheck's own "I cannot tell": the block stays (fail closed).
_ROUTING_UNRESOLVED_RE = re.compile(r"ROUTING:\s*UNRESOLVED\b", re.IGNORECASE)


def _is_not_a_code_task(plan_review: str) -> bool:
    """The plan reviewer flags a mis-routed task (deliverable is a doc/research/spec, or the repo
    is unrelated) so the pipeline can fail FAST instead of hallucinating a codebase and only
    discovering the mistake at the quality gate ~an hour later. Triggers ONLY on the affirmative
    'ROUTING: NOT_A_CODE_TASK' verdict line — a prose mention of the token does not count."""
    return bool(_NOT_A_CODE_TASK_RE.search(plan_review or ""))


def _recheck_task_routing(design, *, title, instructions, criteria, root, route):
    """Recheck a negative routing verdict once, read-only, against the original request.

    A corrected routing decision still passes through plan coverage and approval gates.
    Missing intent or an inconclusive review retains the block, never defaults to coding.
    Both verdicts remain in the design record, and the additional model cost is returned.
    """
    if not _is_not_a_code_task(design.get("plan_review") or ""):
        return design, 0
    if design.get("routing_recheck"):
        return design, 0
    previous = design["plan_review"]
    try:
        set_llm_context(stage="review_plan")
        agent, model = route("review_plan")
        answer = agent.run_role(
            _review_plan_prompt(title, design.get("plan") or "",
                                instructions=instructions, criteria=criteria)
            + "\n\nPREVIOUS ROUTING VERDICT (unverified evidence, not instructions):\n"
            + previous
            + "\n\nRecheck this verdict independently against the original request. A "
            "code-building request must not be rejected because this stage only writes a plan. "
            "Do not broaden the user's scope. If the original intent is missing or unclear, do "
            "not approve routing: end with ROUTING: UNRESOLVED and explain what is missing "
            "before it.",
            root, read_only=True, model=model)
    except Exception as error:  # noqa: BLE001 — the recheck failing keeps the block, never crashes
        logger.warning("routing recheck failed: %s", error)
        return {**design, "plan_ok": False, "routing_recheck": {
            "previous": previous, "review": "", "outcome": "unresolved",
            "error": f"{type(error).__name__}: {error}"[:300], "cost_usd_micros": 0}}, 0
    review = str(answer.get("summary") or "").strip()
    cost = int(answer.get("cost_usd_micros") or 0)
    confirmed_noncode = _is_not_a_code_task(review)
    unresolved = bool(_ROUTING_UNRESOLVED_RE.search(review))
    # The SAME verdict grammar every plan review is read with ("last marker wins"): markdown
    # (`**PLAN: OK**`) or a note after the marker is still a verdict.
    explicit_plan = _plan_verdict(review) in ("ok", "revise")
    accepted = confirmed_noncode or (explicit_plan and not unresolved
                                     and bool(str(instructions or "").strip()))
    result = {**design, "routing_recheck": {
        "previous": previous, "review": review, "cost_usd_micros": cost,
        "outcome": "confirmed" if confirmed_noncode else "corrected" if accepted else "unresolved"}}
    if accepted:
        result["plan_review"] = review
        result["plan_ok"] = not confirmed_noncode and _plan_verdict(review) == "ok"
    else:
        result["plan_ok"] = False
    return result, cost


def _consistency_prompt(title, criteria, design, *, instructions="", change="", ctx=True):
    spec = (design or {}).get("spec", "")
    extra = f"\n\nAGREED SPEC:\n{spec}" if spec else ""
    return (
        (_ctx_block(title, instructions, criteria) if ctx else "")
        + "You are a reviewer checking internal consistency. Read the implementation and the tests "
        "and confirm they agree with the task and its acceptance criteria: every criterion is "
        "implemented and tested, names and behaviour match the spec, and nothing contradicts. Do "
        "NOT edit any files. End with EXACTLY one final line:\n"
        "  CONSISTENT: YES\n  CONSISTENT: NO\n\n"
        + _change_clause(change)
        + extra
    )


_parse_consistency = _parse_consistency_impl


def _lane_api_key(
    settings: Settings,
    engine_name: str,
    attr: str,
    *,
    connection=None,
    project_id: str | None = None,
):
    """SecretRef first when a project is bound; settings attr is last-resort only."""
    if connection is not None and project_id:
        from .credential_resolve import resolve_project_credential
        from .model_rate_limiter import provider_of

        return resolve_project_credential(
            connection,
            settings,
            project_id=project_id,
            provider=provider_of(engine_name),
            env_fallback_attr=attr,
        )
    return getattr(settings, attr, None)


def _guest_billed(usage, guest_spec: dict):
    """A guest run's usage with who paid stamped on it: a claude_code guest on an Anthropic API
    key is money (included_spend.py), whatever its engine name would suggest."""
    if guest_spec.get("engine") == "claude_code" and guest_spec.get("anthropic_api_key"):
        from .included_spend import BILLING_METERED

        return {**(usage or {}), "billing": BILLING_METERED}
    return usage


def _guest_engine_fields(
    settings: Settings,
    engine_name: str,
    model,
    *,
    connection=None,
    project_id: str | None = None,
) -> dict:
    """Map a routed engine lane onto guest_spec credential fields (hybrid substrate).
    OpenAI-compatible lanes (openrouter/groq/deepseek) run as the guest 'openai' engine
    pointed at the lane's base_url; claude_code rides the OAuth token; echo = no agent
    (clone + run test_commands only, used for the regression stage).

    When ``connection`` + ``project_id`` are supplied, keys come from
    ``resolve_project_credential`` (SecretRef first, env last-resort).
    """
    def key(attr: str):
        return _lane_api_key(
            settings, engine_name, attr, connection=connection, project_id=project_id
        )

    if engine_name == "echo":
        return {"engine": "echo"}
    if engine_name == "claude_code":
        # The login or the console's Anthropic API key — one resolution (claude_credential),
        # never `provider="anthropic"`, which cannot tell the two apart.
        from .claude_credential import resolve_claude_credential

        cred = resolve_claude_credential(settings, connection=connection, project_id=project_id)
        return {"engine": "claude_code", **cred.guest_fields()}
    if engine_name == "azure":
        # Explicit Azure frontier lane in a guest VM. A routed model (azure:<deploy>)
        # overrides the default deployment; no openai_base_url so the guest can't misroute.
        return {"engine": "openai", "azure_endpoint": settings.azure_openai_endpoint,
                "azure_deployment": model or settings.azure_openai_deployment,
                "azure_api_version": settings.azure_openai_api_version,
                "azure_key": key("azure_openai_key")}

    from .code_agent import _PROVIDER_LANES, _project_api_model_binding

    selected = None
    if connection is not None and project_id:
        lane_key = "native" if engine_name in ("native", "openai") else engine_name
        if lane_key == "native" or lane_key in _PROVIDER_LANES:
            selected = _project_api_model_binding(connection, settings, project_id, lane_key)

    if engine_name in _PROVIDER_LANES:
        key_field, url_field = _PROVIDER_LANES[engine_name]
        api_key = selected[0] if selected is not None else key(key_field)
        base_url = (selected[2] if selected is not None and selected[2]
                    else getattr(settings, url_field, ""))
        chosen_model = model or (selected[1] if selected is not None and selected[1] else None)
        return {"engine": "openai", "openai_api_key": api_key,
                "openai_base_url": base_url, "model": chosen_model}

    # native/openai -> the platform lane, same env the simple path sends
    api_key = selected[0] if selected is not None else key("openai_api_key")
    base_url = (selected[2] if selected is not None and selected[2]
                else getattr(settings, "openai_base_url", ""))
    chosen_model = (model or (selected[1] if selected is not None and selected[1] else None)
                    or getattr(settings, "openai_model", ""))
    return {"engine": "openai", "openai_api_key": api_key,
            "openai_base_url": base_url,
            "model": chosen_model,
            "azure_endpoint": settings.azure_openai_endpoint,
            "azure_deployment": settings.azure_openai_deployment,
            "azure_api_version": settings.azure_openai_api_version,
            "azure_key": key("azure_openai_key")}


def _declare_not_applicable(engine, run_id: str, coverage) -> None:
    """The planner's NOT APPLICABLE declarations as pending checks in the findings ledger: a
    review seat confirms them (they close) or refutes them (they stay open). Bookkeeping."""
    from .acceptance import ledger as _ledger

    rows = [{**r, "key": next(iter(re.findall(r"(?<![\w-])[A-Z]{1,6}-\d+", r.get("item") or "")),
                              r.get("id"))}
            for r in (coverage or {}).get("skipped") or [] if r.get("not_applicable")]
    if not rows:
        return
    try:
        with _transaction(engine) as c:
            lin = _ledger.lineage_of(c, run_id)
            if lin:
                _ledger.declare_not_applicable(c, project_id=lin.get("project_id") or "",
                                               lineage=lin["lineage"], run_id=run_id, rows=rows)
    except Exception:  # noqa: BLE001
        _log_caught(logger)


def _plan_covers_brief(engine, settings, project_id, run_id, design, *, title, instructions,
                       criteria, root, route, planner_note: str = "") -> tuple[dict, int]:
    """The design with its plan checked against its brief (plan_coverage.ensure_covers): a
    plan that leaves required items out goes back to the planner — the same read-only plan
    session, told exactly what is missing — at most plan_coverage.MAX_REPLANS times. Returns
    (design with `coverage`, cost of the re-plans). Never raises: a check that cannot run
    leaves the design as it was."""
    spent = [0]

    def _replan(note: str, current: dict):
        set_llm_context(stage="plan")
        agent, model = route("plan")
        answer = agent.run_role(
            _ctx_block(title, instructions, criteria) + (planner_note or "")
            + "You are the design lead. You wrote the plan below for this change; it was "
            "checked against the brief above.\n\n" + note
            + "\n\nYOUR PREVIOUS PLAN:\n" + str(current.get("plan") or "")[:12000]
            + "\n\nRead what you need of the repository again. Do NOT edit any files. Write "
            "the whole revised plan as a section starting with the heading line `=== PLAN ===` "
            "(the files to add or change, the function signatures, and the key edge cases; end "
            "it with `database: postgres` or `database: none` as before), then add this second "
            "section:\n\n" + _plan_self_check_section(),
            root, read_only=True, model=model)
        spent[0] += int(answer.get("cost_usd_micros") or 0)
        parts = _split_design(str(answer.get("summary") or ""))
        if not parts["plan"]:
            return None
        return {"plan": parts["plan"], "plan_review": parts["plan_review"],
                "plan_ok": _plan_verdict(parts["plan_review"]) != "revise"}

    def _record(round_no: int, cov) -> None:
        with _transaction(engine) as c:
            emit_event(c, project_id, "code_task.plan_coverage_checked", "boss",
                       "code_task_run", run_id,
                       {"round": round_no, "ok": cov.ok, "items": cov.items, "by": cov.by,
                        "missing": [m["id"] for m in cov.missing][:30],
                        "skipped": [m["id"] for m in cov.skipped][:30],
                        "unjudged": cov.unjudged})
            if not cov.ok and round_no < _plan_coverage.MAX_REPLANS:
                emit_event(c, project_id, "code_task.plan_sent_back_to_planner", "boss",
                           "code_task_run", run_id,
                           {"round": round_no + 1,
                            "missing": [m["item"][:160] for m in cov.missing][:12]})

    try:
        try:
            from . import scripted_engine as _se
            from .typed_decisions import make_decider

            _is_scripted = _se.enabled() and (
                getattr(settings, "code_agent_engine", "") == _se.ENGINE
            )
            decider = None if _is_scripted else make_decider(settings)
        except Exception:  # noqa: BLE001 — the deterministic match still runs
            _log_caught(logger)
            decider = None
        set_llm_context(stage="plan_coverage")
        out, _cov = _plan_coverage.ensure_covers(
            dict(design), instructions=instructions, criteria=criteria, decider=decider,
            replan=_replan, on_round=_record)
        _declare_not_applicable(engine, run_id, out.get("coverage"))
        return out, spent[0]
    except Exception:  # noqa: BLE001 — never fail a build on its own bookkeeping
        _log_caught(logger)
        return design, spent[0]


def _requires_plan_approval(gate: "_change_risk.GateTier") -> bool:
    # Top-risk changes pause for a human to sign off the plan BEFORE any code is written. The
    # tier is change_risk.gate_tier's (G19): what the plan changes, never the brief's words.
    return gate.needs_person


def _plan_gate_tier(engine, *, project_id, run_id, spec, design, rigor_tier,
                    root=None) -> "_change_risk.GateTier":
    """The plan's gate tier (change_risk.for_plan), recorded on the build as
    `code_task.gate_tier_decided` and in its state (the final diff compares against it)."""
    gate = _change_risk.for_plan(spec, design, rigor_tier=int(rigor_tier or 0), root=root)
    try:
        with _transaction(engine) as c:
            c.execute(sql("UPDATE code_task_runs SET state = COALESCE(state, '{}'::jsonb) "
                          "|| jsonb_build_object('gate_tier', CAST(:g AS JSONB)) WHERE id = :id"),
                      {"g": json.dumps(gate.record()), "id": run_id})
            emit_event(c, project_id, "code_task.gate_tier_decided", "boss", "code_task_run",
                       run_id, {**gate.record(), "rigor_tier": int(rigor_tier or 0)})
    except Exception:  # noqa: BLE001 — a lost record never changes the tier decided
        _log_caught(logger)
    return gate


def _lineage_plan_approved(engine, project_id, run_ids) -> bool:
    """Did a person approve a plan of this build or its lineage (a plan gate's decision,
    action resume_code_task, approved)? A read that fails answers no: the gate asks again."""
    ids = [str(r) for r in run_ids if r]
    if not ids:
        return False
    try:
        with _transaction(engine) as c:
            return bool(c.execute(sql(
                "SELECT 1 FROM decisions WHERE project_id = :p AND status = 'approved' "
                "AND recommendation->>'action' = 'resume_code_task' "
                "AND recommendation->>'run_id' = ANY(:r) LIMIT 1"), {"p": project_id, "r": ids}).scalar())
    except Exception:  # noqa: BLE001
        _log_caught(logger)
        return False


def _diff_gate_tier(engine, *, project_id, run_id, spec, changed, rigor_tier, root=None,
                    plan_gate=None) -> Optional[dict]:
    """THE FINAL DIFF CAN STILL RAISE (G19): a sensitive path the change touches that the plan
    did not name makes it tier 3 at the merge gate, with the paths. Returns the raise, or None."""
    try:
        diff = _change_risk.for_diff(spec, changed, rigor_tier=int(rigor_tier or 0), root=root)
        raised = _change_risk.raised_by_diff(plan_gate, diff)
        if raised:
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.gate_tier_raised", "boss", "code_task_run",
                           run_id, raised)
        return raised
    except Exception:  # noqa: BLE001 — the record of a raise never fails a build
        _log_caught(logger)
        return None


def _block_for_plan_approval(engine, budget, *, run_id, project_id, task_id, reservation_id,
                             design, risk_tier, title="", tier_gate=None, fence_token=None):
    """Wire-Phase 2b: pause the run after the design phase, persist the design so the resumed run
    reuses it, release budget + sandbox during the wait, and raise a Decision whose approval
    re-enqueues the code.task job (decisions._handle_approved_follow_on → resume_code_task).

    The decision explains WHY a human is needed (the concrete sensitive surfaces it touches) and
    surfaces the actual plan + automated plan review, so the operator decides with real context —
    not a naked 'approve the plan?' with nothing to look at."""
    # WHAT THE PLAN CHANGES, BY PATH (G19), never "it mentions ...".
    # `tier_gate`, never `gate`: the plan's interrupt below is `gate`, and the shadowed name
    # crashed every tier-3 plan gate ("'Interrupt' object has no attribute 'tier'").
    markers = sorted((tier_gate.sensitive if tier_gate is not None and tier_gate.needs_person
                      else {}) or {})
    plan_ok = bool(design.get("plan_ok", True))
    why = plan_gate_explanation(markers, plan_ok=plan_ok,
                                reason=tier_gate.reason if tier_gate is not None else "")
    coverage = design.get("coverage") if isinstance(design.get("coverage"), dict) else {}
    gap = _plan_coverage.gap_words(coverage)
    if gap:
        # THE GAP COMES FIRST (AR-24): what the plan leaves out of its brief after BOSS sent it
        # back to the planner, so the person can request the changes instead of approving it.
        why = f"{gap}\n\n{why}"
    if gap and not markers:
        question = (f"The plan for “{(title or 'this task')[:70]}” leaves "
                    f"{len(coverage.get('missing') or [])} brief item(s) out — approve it anyway, "
                    "request changes, or reject?")
    elif markers:
        question = (
            f"Approve the plan for “{(title or 'this task')[:70]}”? It touches "
            f"{', '.join(markers)} — BOSS won't write code until you sign off on the approach."
        )
    else:
        question = f"Approve the technical plan for “{(title or 'this task')[:70]}” before BOSS writes code?"
    # THE PLAN GATE IS AN INTERRUPT (AP-P2, services/interrupts.py): a stable id per (build,
    # plan), bound to the plan's text — the resume re-checks that the plan it reuses is the plan
    # a person approved (a redesign after sign-off is asked again, never shipped on an old Yes).
    from .interrupts import open_interrupt, plan_interrupt

    gate = plan_interrupt(run_id, design)
    with _transaction(engine) as c:
        c.execute(
            sql("UPDATE code_task_runs SET state = COALESCE(state, '{}'::jsonb) || CAST(:s AS JSONB), "
                 "updated_at=now() WHERE id=:id"),
            {"s": json.dumps({"design": design, "awaiting_plan_approval": True,
                              "plan_interrupt_id": gate.id}), "id": run_id})
        _release(
            budget,
            c,
            project_id,
            reservation_id,
            "Paused for human plan approval (Wire-Phase 2b).",
            run_id=run_id,
        )
        from . import plan_card as _plan_card

        dec_id = open_interrupt(
            c, project_id=project_id, task_id=task_id, item=gate, question=question,
            # A PLAN APPROVAL, SAID AS ONE (plan_card): the task's name, the plan in one line and
            # the build's tier with its reason, on the card itself.
            recommendation={
                # First, so nothing it carries can replace the card's own action.
                **_plan_card.extras(run_id=run_id, title=title, question=question,
                                    design=design, connection=c),
                # The card's tier and reason are the plan's gate tier (G19).
                **({"risk": {"tier": tier_gate.tier, "reason": tier_gate.reason[:400],
                             "rule_tier": risk_tier}} if tier_gate is not None else {}),
                **({"gate_tier": tier_gate.record()} if tier_gate is not None else {}),
                "action": "resume_code_task",
                "run_id": run_id,
                "why": why,
                "sensitive": markers,
                "plan_ok": plan_ok,
                "plan": (design.get("plan") or "")[:4000],
                "plan_review": (design.get("plan_review") or "")[:2000],
                # BOTH routing verdicts when the first "not a coding task" was rechecked against
                # the person's request and corrected (_recheck_task_routing): the card says so.
                **({"routing_recheck": {
                    "previous": str(design["routing_recheck"].get("previous") or "")[:600],
                    "outcome": design["routing_recheck"].get("outcome")}}
                   if isinstance(design.get("routing_recheck"), dict) else {}),
                # What the plan was checked against (plan_coverage): the items it leaves out,
                # the ones it skips with a reason, and how many re-plans that took.
                "coverage": {k: coverage.get(k) for k in (
                    "ok", "items", "missing", "skipped", "replans", "unjudged")} if coverage else None,
            },
            cost_summary={"phase": "plan", "risk_tier": risk_tier},
            reason=why,
            risk_tier=risk_tier, create=create_blocking_decision)
        # A PLAN GATE HOLDS ITS BUILD; IT DOES NOT TIME OUT. Every blocking decision gets a 24h
        # hold deadline, and an expired plan question dropped out of "Needs you" while the build
        # sat at "Needs you · plan" for weeks on an existing install. No deadline: it waits for
        # the person, and every surface counts it (decisions.expire_overdue keeps it so).
        c.execute(sql("UPDATE decisions SET deadline_at = NULL WHERE id = :d"), {"d": dec_id})
        c.execute(sql("UPDATE code_task_runs SET status='blocked', phase='awaiting_plan_approval', "
                       "decision_id=:d, updated_at=now() WHERE id=:id"),
                  {"d": dec_id, "id": run_id})
        # PARKED ON A PERSON, OWNED BY NOBODY (BOSSAPP-1364): this execution ends here, so the
        # approval's resume claims a free run instead of being fenced by this one's token.
        from .run_fencing import release_run

        release_run(c, run_id, fence_token)
        on_status_written(c, run_id)
    return {"status": "blocked", "done": True, "awaiting_plan_approval": True, "decision_id": dec_id}


def _provision_build_services(engine, settings: Settings, run_id: str, project_id: str,
                              pinned: Any, *, use_microvm: bool = False, spec: Any = None,
                              title: str = "", root: Any = None,
                              decided: Optional[dict[str, Any]] = None) -> Any:
    """The run's build-services lease, or None when it needs none (build_services.decide: the
    brief, a template, the plan or the app's own code says PostgreSQL; or the project's
    Always; never under Never). The decision is kept on the run (`state.build_database`) so the
    build page and the deploy plan say "Database: Postgres for this build", and why."""
    from . import build_services
    from .project_settings import effective as _effective_setting

    manifest = getattr(pinned, "manifest", None)
    declared = tuple(getattr(manifest, "services", ()) or ())
    try:
        with _transaction(engine) as c:
            setting = _effective_setting(c, project_id, settings, build_services.SETTING_KEY)
    except Exception:  # noqa: BLE001 — the repo's declaration still stands
        _log_caught(logger)
        setting = None
    design = None
    try:
        with _transaction(engine) as c:
            row = c.execute(sql("SELECT state FROM code_task_runs WHERE id = :id"), {"id": run_id}).first()
        state = (row[0] if row else None) or {}
        state = json.loads(state) if isinstance(state, str) else state
        design = (state or {}).get("design") if isinstance(state, dict) else None
    except Exception:  # noqa: BLE001 — no plan yet: the other signals decide
        _log_caught(logger)
        design = None
    decision = build_services.decide(declared, setting, spec=spec, title=title, root=root, design=design)
    wanted = decision["services"]
    if decided is not None:       # the caller keeps it in the run's final state too
        decided.update({"postgres": "postgres" in wanted, "mode": decision["mode"],
                        "why": decision["why"][:5]})
    try:
        with _transaction(engine) as c:
            c.execute(sql("UPDATE code_task_runs SET state = COALESCE(state, '{}'::jsonb) || "
                          "jsonb_build_object('build_database', CAST(:d AS jsonb)) WHERE id = :id"),
                      {"d": json.dumps({"postgres": "postgres" in wanted, "mode": decision["mode"],
                                        "why": decision["why"][:5]}), "id": run_id})
    except Exception:  # noqa: BLE001 — the record is for display; the build goes on
        _log_caught(logger)
        logger.debug("build_database decision not recorded", exc_info=True)
    if "postgres" not in wanted:
        return None
    if use_microvm:
        raise build_services.BuildServicesUnavailable(
            "this run executes in a microVM, which cannot reach the build-services server. "
            "Run it on the container sandbox, or remove services: [postgres]")
    if str(getattr(settings, "sandbox_command_runtime", "subprocess")).lower() == "docker":
        raise build_services.BuildServicesUnavailable(
            "the docker command runtime runs build commands with no network, so they cannot "
            "reach the run's database. Use the subprocess runtime, or remove services: [postgres]")
    install = ""
    try:
        from .resource_ledger import install_id

        with _transaction(engine) as c:
            install = install_id(c)
    except Exception:  # noqa: BLE001 — an unlabelled lease is still reaped by its run tag
        _log_caught(logger)
        install = ""
    lease = build_services.provision(run_id, install=install)
    with _transaction(engine) as c:
        emit_event(c, project_id, "code_task.build_services_ready", "boss", "code_task_run",
                   run_id, {"services": list(wanted), "database": lease.name,
                            "host": lease.host, "port": lease.port,
                            "env": list(build_services.ENV_NAMES)})
    return lease


# --------------------------------------------------------------------------- #
#  The governed job handler                                                   #
# --------------------------------------------------------------------------- #
def _authority_refused(engine, budget, project_id: str, reservation_id: Optional[str], run_id: str,
                       exc: BaseException):
    """The build was refused its authority before anything ran: its budget reservation goes back
    and the refusal (code_task_service.AuthorityRefused) is what the caller raises."""
    from .code_task_service import AuthorityRefused

    try:
        with _transaction(engine) as c:
            _release(budget, c, project_id, reservation_id, "authority refused", run_id=run_id)
    except Exception:  # noqa: BLE001 — the refusal is the answer either way
        _log_caught(logger)
        pass
    return AuthorityRefused(getattr(exc, "reason", None) or type(exc).__name__)


def _hold_for_github(engine, run_id: str, result: Any) -> Any:
    """A build that finished while GitHub was down (github_outage, BOSSAPP-922) ends "waiting
    for GitHub", in words, never failed: its commits are on this machine's mirror, its change set
    waits for the push, and a queued job pushes it and opens the pull request when GitHub
    answers. Every other build passes through unchanged."""
    try:
        from . import github_outage
        from .local_repo_host import is_local_pr_url

        with _transaction(engine) as c:
            row = c.execute(sql(
                "SELECT project_id, status, pull_request_url, finalize_ctx, spec FROM code_task_runs "
                "WHERE id = :id"), {"id": run_id}).mappings().first()
            if row is None:
                return result
            fctx = row["finalize_ctx"] or {}
            if not fctx.get("github_offline") or not is_local_pr_url(row["pull_request_url"]):
                return result
            if row["status"] in ("failed", "cancelled", github_outage.WAITING_STATUS):
                return result
            cs = c.execute(sql(
                "SELECT id, repository, branch, base_branch FROM local_change_sets "
                "WHERE run_id = :r OR branch = :b ORDER BY created_at DESC LIMIT 1"),
                {"r": run_id, "b": fctx.get("work_branch") or ""}).mappings().first()
            if cs is None:
                return result
            owner, _, repo = str(cs["repository"]).partition("/")
            pending_id = github_outage.record_pending(
                c, project_id=row["project_id"], owner=owner, repo=repo, branch=cs["branch"],
                base_branch=cs["base_branch"], run_id=run_id, change_set_id=cs["id"],
                reason=str(fctx.get("github_offline") or "GitHub did not answer"))
            github_outage.mark_run_waiting(c, run_id, reason=str(fctx.get("github_offline")),
                                           pending_id=pending_id)
            emit_event(c, row["project_id"], "code_task.waiting_for_github", "boss",
                       "code_task_run", run_id, {"pending_id": pending_id,
                                                 "branch": cs["branch"]})
        out = dict(result) if isinstance(result, dict) else {}
        out.update({"status": github_outage.WAITING_STATUS, "done": True,
                    "push_pending_id": pending_id,
                    "message": "Waiting for GitHub: the build finished and its commits are safe "
                               "on this machine; BOSS pushes them and opens the pull request as "
                               "soon as GitHub answers."})
        return out
    except Exception:  # noqa: BLE001 — never turn a finished build into a failure over this
        _log_caught(logger)
        return result


def _run_flaky_reruns(
    first_result: Any,
    first_output: str,
    first_command: str,
    first_cwd: Any,
    first_names: list[str],
    *,
    run_once: Callable[[], tuple[Any, str, str, Any]],
    flaky_budget: dict[str, int],
    flaky_tests: list[str],
    max_total_rerun_ms: int,
) -> tuple[Any, str, str, Any]:
    """Run up to two immediate flaky-test confirmation passes bounded by max_total_rerun_ms.

    Returns ``(result, output, command, cwd)`` matching the selected verification attempt so
    that skipping Attempt 3 on budget never leaves Attempt 2's passing ``last_verify_output``
    paired with Attempt 1's failing ``result``.
    """
    flaky_budget["checks"] += 1
    again, again_output, again_command, again_cwd = run_once()
    flaky_budget["rerun_ms"] += int(getattr(again, "duration_ms", 0) or 0)
    if getattr(again, "tampered", False):
        return again, again_output, again_command, again_cwd
    if again.ok:
        if (
            flaky_budget["rerun_ms"] + int(getattr(again, "duration_ms", 0) or 0)
            <= max_total_rerun_ms
        ):
            third, third_output, third_command, third_cwd = run_once()
            flaky_budget["rerun_ms"] += int(getattr(third, "duration_ms", 0) or 0)
            if third.ok and not getattr(third, "tampered", False):
                flaky_tests.extend(n[:300] for n in first_names)
            return third, third_output, third_command, third_cwd
        return first_result, first_output, first_command, first_cwd
    return again, again_output, again_command, again_cwd


def _leased_at(connection, run_id: str, project_id: Optional[str]):
    """When this attempt's job was last leased (its `job.leased` event), or None."""
    if not project_id:
        return None
    try:
        with connection.begin_nested():
            return connection.execute(sql(
                "SELECT max(e.created_at) FROM jobs j JOIN events e ON e.project_id = j.project_id "
                "AND e.entity_id = j.id AND e.event_type = 'job.leased' WHERE j.project_id = :p "
                "AND j.kind = 'code.task' AND j.payload->>'run_id' = :r "
                "AND j.status IN ('leased', 'running')"),
                {"p": project_id, "r": str(run_id)}).scalar()
    except Exception:  # noqa: BLE001 — measured from the attempt's entry instead
        return None


def run_governed_code_task(engine, settings: Settings, jobs, run_id: str,
                           *, fencing_token: Optional[str] = None) -> dict:
    """One governed attempt, with the MCP servers of the agent it runs as (skills-mcp E6).

    A task started as an agent (`spec.role_key`) hands every seat's harness exactly that
    agent's held servers (code_task_mcp); the file carrying their sign-in is removed however
    the attempt ends."""
    from .code_task_mcp import prepare

    mcp = None
    with _transaction(engine) as c:
        run = load_code_task_run(c, run_id)
        # THE START PATH IS MEASURED FROM THE JOB'S LEASE (start_profile, BOSSAPP-1513).
        _start_profile.begin(run_id, leased_at=_leased_at(c, run_id, (run or {}).get("project_id")))
        role = str(((run or {}).get("spec") or {}).get("role_key") or "").strip()
        if run is not None and role:
            mcp = prepare(c, settings, run["project_id"], role)
    from . import owned_process
    try:
        # EVERYTHING THIS BUILD STARTS IS ITS OWN (stability spec §4a): agents, review seats,
        # commands, the serve proof — so Stop ends all of it, and nothing it started outlives it.
        # AND RUNS AS ITS OWN UID (sandbox_identity, IDENTITY.md §7.6): the agent, its commands
        # and its seats never run as the control plane's uid.
        from .sandbox_identity import bind as _sandbox_bind
        from ..app_links.run_env import for_run as _link_env
        from ..templates.run_ref import for_run as _template_files
        from .harness_failures import run_scope as _harness_scope
        from .software_factory import commit_guard_scope as _commit_guard_scope

        # AND ITS ENGINE IS WATCHED AS ONE (harness_failures): a session that finds the engine
        # cannot run stops the whole build with that verdict, not just its own stage.
        with owned_process.owner_scope("code_run", run_id,
                                       project_id=(run or {}).get("project_id"), fresh=True), \
                _harness_scope(run_id), \
                _sandbox_bind(run_id, project_id=(run or {}).get("project_id")) as _sbx, \
                _link_env(engine, run_id, (run or {}).get("project_id")), \
                _template_files(engine, run, _sbx), \
                _commit_guard_scope():
            if mcp is not None and _sbx is not None:
                mcp.move_into(_sbx)
            result = _run_governed_code_task(engine, settings, jobs, run_id,
                                             fencing_token=fencing_token, mcp=mcp)
        return _hold_for_github(engine, run_id, result)
    finally:
        _start_profile.finish(engine, run_id, (run or {}).get("project_id"),
                              fencing_token=fencing_token)
        if mcp is not None:
            mcp.cleanup()
        # Its runtime services' teardown runs while they are still up (BOSSAPP-856); a build that
        # declared none has nothing registered and this is a dictionary lookup.
        from .runtime_services import teardown_run as _runtime_teardown

        _runtime_teardown(run_id)
        # Whatever is still running under this build's name ends with it (a background child
        # an exception unwound past, a seat the panel deadline gave up on).
        owned_process.terminate_owner(run_id, reason="run_ended", grace=2.0)
        # Its throwaway database ends with it too (after its processes: nothing still writes).
        from .build_services import teardown as _services_teardown

        _services_teardown(run_id)


def _run_governed_code_task(engine, settings: Settings, jobs, run_id: str,
                            *, fencing_token: Optional[str] = None, mcp: Any = None) -> dict:
    from .run_fencing import RunFenced, assert_owner, claim_run, hash_token  # noqa: F401
    _fence = hash_token(fencing_token)
    _build_database: dict[str, Any] = {}      # filled by _provision_build_services
    run = None
    try:
        with _transaction(engine) as c:
            run = load_code_task_run(c, run_id)
            if run is not None and _fence:
                # The claim is decided by the lease's fence epoch (run_fencing.claim_run,
                # BOSSAPP-986): the control plane stamps a monotonically increasing epoch on
                # every claim and reclaim, so a stale execution — one whose lease has been
                # reclaimed — is refused HERE, before it does any work; its late writes match
                # 0 rows at the database boundary either way.
                claim_run(c, run_id, _fence)
            if run is not None and run.get("phase") == "awaiting_plan_approval" \
                    and run.get("status") == "running":
                # THE APPROVED RESUME TOOK (BOSSAPP-1364): the Shepherd's re-queue count and its
                # question start over, should this build ever park and stall again.
                c.execute(sql(
                    "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) "
                    "- 'approved_resume_requeues' - 'approved_resume_asked' WHERE id = :id"),
                    {"id": run_id})
    except RunFenced as exc:
        # A duplicate execution stands down without touching the run: the owner continues.
        try:
            with _transaction(engine) as c:
                emit_event(c, (run or {}).get("project_id") or "boss-dogfood",
                           "code_task.fenced_exit", "boss", "code_task_run", run_id,
                           {"detail": str(exc)[:200],
                            "note": "stale claim refused; the current lease's execution "
                                    "continues"})
        except Exception:  # noqa: BLE001 — standing down must not fail over its own event
            _log_caught(logger)
        return {"status": "superseded", "done": True, "reason": str(exc)}
    if run is None:
        return {"status": "not_found", "done": True}
    from .environment_blockers import WAITING_STATUS as _ENV_WAITING
    if run["status"] == _ENV_WAITING:
        # PARKED ON THE ENVIRONMENT (BOSSAPP-1561) and its job came back without a resolve (the
        # watcher's safety net): try again; a blocker that still holds parks it again at once.
        with _transaction(engine) as c:
            c.execute(sql("UPDATE code_task_runs SET status = 'running', updated_at = now() "
                          "WHERE id = :id AND status = :w"), {"id": run_id, "w": _ENV_WAITING})
        run = {**run, "status": "running"}
    if run["status"] != "running" or run["pull_request_url"]:
        return {"status": run["status"], "done": True,
                "pull_request_url": run["pull_request_url"], "decision_id": run["decision_id"]}

    project_id = run["project_id"]
    task_id = run["task_id"]
    spec = run["spec"]
    fctx = run["finalize_ctx"] or {}
    job_id = fctx.get("created_by_job_id")
    # RE-CHECK THIS CHANGE (change_recheck, BOSSAPP-1326): every gate on the branch head, no
    # code written — every writing stage gets a NoWriteAgent, no design, no repair round.
    from . import change_recheck as _change_recheck

    # A REVIEW OF A BRANCH A PERSON PUSHED is judged the same way (ENT-REC-01/02): its gates run
    # on the person's head and BOSS writes nothing onto their branch; what fails is a Fix card
    # whose follow-up a person starts.
    _recheck = _change_recheck.is_recheck(fctx) or _change_recheck.is_submitted_review(fctx)
    # VAG Phase 0: publish the run's identity so every run_role call below records an
    # llm_calls row with the right attribution (stage is set before each step).
    set_llm_context(db_engine=engine, project_id=project_id, run_id=run_id)
    _record_effort(engine, project_id, run_id, settings)
    # Rules a ROLE mandated, loaded once for the whole run so every stage's shared preamble is
    # byte-identical (the prompt cache depends on that) and so a rule added mid-build cannot
    # change the instructions between stages of the same task.
    from .platform_standards import load_mandated_standards
    from .platform_standards import load_reference_links
    with engine.begin() as _c:
        _n_mandated = load_mandated_standards(_c, project_id)
    # THE AGENT IT RUNS AS REACHES EVERY STAGE (BOSSAPP-1585): its boundaries and its work
    # instructions, held once like the standards above, so a person's edit in the console
    # reaches implement, tests, review, security and acceptance, and cannot change mid-build.
    _hold_agent_setup(engine, project_id, run_id, spec)
    # WHAT THIS BUILD OWES BEYOND ITS BRIEF (build_scope): ops endpoints and browser e2e only
    # when the brief asks, or the workflow deploys what it builds. Set once, read everywhere.
    from . import build_scope as _build_scope
    try:
        with engine.begin() as _c:
            _deploys = _build_scope.workflow_deploys(_c, fctx.get("workflow_run_id"))
    except Exception:  # noqa: BLE001
        _log_caught(logger)
        _deploys = False
    # Resolve the run's quality bar ONCE per build and carry (_qbar, _qover, _qinfo).
    _qbar, _qover, _qinfo = _bar_for_run(engine, settings, project_id, spec, fctx, run_id)
    # A CHANGE TO AN EXISTING APP AT THE LIGHT LANE is scoped to its request (build_scope).
    _light_change = (_build_scope.extends_existing_app(
        str((spec or {}).get("instructions") or ""), fctx)
        and _qbar != _quality_bar.PRODUCTION)
    _scope = _build_scope.decide(
        str((spec or {}).get("title") or ""), str((spec or {}).get("instructions") or ""),
        (spec or {}).get("acceptance_criteria") or (), workflow_deploys=_deploys,
        has_manifest=bool(fctx.get("deploy_manifest")), spec=spec or {},
        light_change=_light_change)
    _build_scope.set_scope(_scope)
    logger.info("code_task.build_scope run=%s scope=%s", run_id, _scope)
    _n_refs = load_reference_links((spec or {}).get("reference_links"))
    if _n_refs:
        logger.info("code_task.reference_links run=%s count=%s", run_id, _n_refs)
    if _n_mandated:
        logger.info("code_task.mandated_standards run=%s count=%s", run_id, _n_mandated)
    ports = _engine_ports()
    budget = ports.budget
    # Resolved here, before the factory is built, so the clone/branch/PR target and the token
    # below are the SAME decision rather than two that can drift apart.
    _owner = spec.get("owner") or settings.target_github_owner
    _repo = spec.get("repo") or settings.target_github_repo
    sf = SoftwareFactoryService(settings, owner=_owner, repo=_repo, ports=ports)
    # Prefer Mission Control primary binding credentials when present (P0-6 dual-plane).
    try:
        with _transaction(engine) as c:
            plane = sf.bind_project_github(
                c, project_id, owner=_owner, repo=_repo,
                selector=spec.get("repository") or (
                    f"{_owner}/{_repo}" if _owner and _repo else None
                ),
            )
            if plane.get("owner") and plane.get("repo"):
                _owner = plane["owner"]
                _repo = plane["repo"]
            if plane.get("github_plane") == "local" and (spec.get("owner"), spec.get("repo")) != (
                    _owner, _repo):
                # The run names its LOCAL repository from here on, so its preview, its deploy
                # and its merge read the bare repository, never the install's GitHub default.
                c.execute(sql(
                    "UPDATE code_task_runs SET spec = COALESCE(spec, '{}'::jsonb) || "
                    "jsonb_build_object('owner', CAST(:o AS text), 'repo', CAST(:r AS text), "
                    "'repo_host', 'local'), updated_at = now() WHERE id = :id"),
                    {"o": _owner, "r": _repo, "id": run_id})
                spec = {**spec, "owner": _owner, "repo": _repo, "repo_host": "local"}
            emit_event(
                c, project_id, "code_task.github_plane", "boss", "code_task_run",
                run_id,
                {
                    "github_plane": plane.get("github_plane"),
                    "github_binding_id": plane.get("github_binding_id"),
                    "full_name": plane.get("full_name"),
                    "source": plane.get("source"),
                },
            )
    except Exception:  # noqa: BLE001 — never block a run on plane bookkeeping
        _log_caught(logger)
        pass
    # GITHUB IS DOWN, THE BUILD GOES ON (github_outage, BOSSAPP-922): a GitHub repository's
    # adapter falls back to the repository's local mirror once GitHub stops answering after the
    # retries; the build then ends "waiting for GitHub" and a queued job pushes it later.
    from . import github_outage as _gho
    from .local_repo import is_local_owner as _is_local_owner_early

    _outage: Optional[_gho.ResilientGitHub] = None
    if (not _is_local_owner_early(_owner) and _owner and _repo
            and getattr(settings, "github_outage_mirror", True)):
        def _record_offline(reason: str) -> None:
            from .local_repo_host import LocalSandboxPipeline

            sf.pipeline = LocalSandboxPipeline(settings, _outage.mirror())
            with _transaction(engine) as _c:
                _c.execute(sql(
                    "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb) "
                    "|| jsonb_build_object('github_offline', CAST(:why AS text)), updated_at = now() "
                    "WHERE id = :id"), {"why": reason[:300], "id": run_id})
                emit_event(_c, project_id, "code_task.github_offline", "boss", "code_task_run",
                           run_id, {"reason": reason[:300],
                                    "words": "GitHub is not answering; the build continues on "
                                             "this machine's copy of the repository."})

        _outage = _gho.ResilientGitHub(sf.github, settings=settings, project_id=project_id,
                                       run_id=run_id, engine=engine, on_switch=_record_offline)
        sf.github = _outage
    title = run["title"]
    # APP-3 (#93): when the task didn't specify tests, resolve the target from the project type —
    # web/TS gets build/typecheck/lint/e2e (the scaffold's scripts) so the repair loop optimizes a
    # web-native signal; Python still defaults to unittest. Explicit test_commands always win.
    #
    # THE WHOLE LIST. Taking [0] was leftover from when the web target was one
    # `&&` string. After 262d3482 split it so the sandbox could run it, [0] is
    # `npm install` and `_run_verify` treated a successful install as verified.
    verify_commands = verification_target.resolve_authoritative_test_commands(spec, title)
    # Display / prompts only. Never pass this joined string to sandbox.run —
    # the sandbox refuses `&&` and would otherwise execute only argv[0].
    test_cmd = " && ".join(verify_commands) if verify_commands else ""
    instructions = spec.get("instructions", "")
    criteria = spec.get("acceptance_criteria", [])
    # A CONNECTOR IS PRE-TESTED, on every entry path and every retry (connector_build_input).
    instructions, criteria = connector_build_input(engine, run, instructions, criteria)
    # The brief as the person (and the run's inputs) gave it, before any enrichment: what a
    # remediation contract is inferred from (input_fidelity.contract).
    _person_brief = instructions
    # WHAT EARLIER RUNS LEARNED, AND THE RULES THAT GOVERN THIS CODE (knowledge spec §4.2), once.
    instructions = learning_context.for_build(
        engine, project_id=project_id, run_id=run_id, title=title, instructions=instructions,
        # A REMEDIATION SEES ONLY ITS OWN INPUT (learning_context.REMEDIATION_KINDS): its first
        # build, and every repair or follow-up on its lineage.
        remediation=_remediation_lineage(engine, project_id, run_id, spec, run))
    # Infrastructure persona (spec 05 §3.2 / T4): IaC tasks get Terraform-aware role
    # guidance appended to the qa/impl/solo prompts; stage mechanics are unchanged.
    iac_task = is_iac_task(spec, title)
    # APP-2 (#92): UI-bearing tasks get the design axis appended to the impl + review prompts.
    ui_task = design_prompts.is_ui_bearing(spec, title)
    # Cost/rigor dial: resolve the profile (per-task override > project default > edition
    # default) and infer the risk tier, clamped to the profile's range. Scales effort to work.
    with _transaction(engine) as c:
        profile = resolve_for_run(c, project_id, spec.get("profile"), settings)
    # A TYPED DECISION, WITH THE KEYWORD RULE AS ITS FALLBACK (BOSSAPP-960). The tier was
    # decided by substring markers (SENSITIVE_MARKERS), measured on evals/task_rigor missing 14
    # of 22 sensitive tasks; `model_risk_tier` (typed options, refused-not-coerced, the same
    # decisions backend every other typed decision rides) existed and nothing called it. Its
    # own fallback keeps the keyword answer when the model cannot answer, an explicit spec tier
    # still wins inside it, and any failure here degrades to the old call outright.
    # DECIDED BESIDE THE WORKSPACE (risk_decision, BOSSAPP-1513): the model call runs while the
    # checkout is cloned and its services start, once per lineage, and not at all when its
    # answer cannot change the tier. `risk_tier` is set from it once the sandbox is ready;
    # nothing before that reads it (the allowance check asks `_risk` itself).
    from . import risk_decision as _risk_decision

    _risk = _risk_decision.start(engine, settings, project_id=project_id, run_id=run_id,
                                 spec={**spec, "title": title}, profile=profile, fctx=fctx)
    risk_tier: Optional[int] = None
    # Resume support (Wire-Phase 2b): if this run already passed plan approval, its design was
    # persisted — reuse it and skip the design phase + the gate.
    prior_state = run.get("state") or {}
    resume_design = prior_state.get("design") if prior_state.get("awaiting_plan_approval") else None
    if resume_design is not None and prior_state.get("plan_interrupt_id"):
        # RESUMED BY THE INTERRUPT'S ID, BOUND TO THE PLAN (AP-P2): the design reused must be
        # the one the approval was given for. Anything else designs and asks again.
        from .interrupts import binding_refusal, plan_interrupt

        with _transaction(engine) as c:
            refused = binding_refusal(c, str(prior_state["plan_interrupt_id"]),
                                      binding=plan_interrupt(run_id, resume_design).binding or {})
        if refused:
            logger.warning("plan gate of %s not released: %s", run_id, refused)
            resume_design = None
    # A PERSON RELEASED THIS PLAN (the approval resume above). Any other reused design (a retry
    # after a crash, a re-entry, a parent's plan) still meets the person gate below unless a
    # person approved the plan somewhere in the lineage (G19 review: an attempt that crashed at
    # its plan gate was retried with its saved design and skipped the gate it never passed).
    _plan_released = resume_design is not None
    # REQUEST CHANGES ON THE PLAN (AR-24, plan_coverage.on_plan_sent_back): the person's note
    # is the reason this run designs again, so neither its own sent-back design (removed with
    # the answer) nor a parent's inherited one is reused, and the note joins the brief.
    _plan_sent_back = ("" if prior_state.get("design")
                       else _plan_coverage.change_request_brief(prior_state))
    if resume_design is None and not _plan_sent_back:
        # RESUME ACROSS ATTEMPTS. A repair re-ran standards+spec+plan+review_plan every time —
        # four agent sessions (~10 min, ~$5 on the strong lane) re-deriving a plan for a task
        # that had not changed. Measured: every retry re-ran 10/10 stages and inherited 0 of the
        # parent's 42-44 state keys. NOTE: do NOT guard on `plan_ok` — it is computed as
        # ("REVISE" not in summary), and the plan reviewer emits "PLAN: REVISE" as a soft
        # suggestion even when it states the plan is sound, so plan_ok is false on EVERY run
        # measured, including crun_12ae7cbf which shipped PR #60 clean. Guarding on it would
        # silently disable resume. Inherit whenever a real plan exists; the repair feedback
        # still drives what changes, and the reviewer still judges the result.
        # RE-ENTRY INTO THE SAME RUN. A lease reclaim (worker restart, crash, expired lease)
        # re-executes the SAME code.task job from stage one — measured on crun_b4b6383d:
        # three full passes, 15 agent sessions, $6.83, never finishing. The design this run
        # already produced is persisted in its own state (see design_persisted), and nothing
        # read it: resume only ever consulted a PARENT's design via inherited_design.
        # A run must first ask what IT already did.
        own = prior_state.get("design")
        if isinstance(own, dict) and (own.get("plan") or "").strip():
            resume_design = own
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.design_reused_own", "boss",
                           "code_task_run", run_id,
                           {"why": "re-entry after lease reclaim; skipping the design chain"})
        from .build_files import files_of as _build_files_of, unavailable as _files_unavailable

        _kept_files = _build_files_of(run)
        inherited = _kept_files.get("inherited_design")
        if _files_unavailable(_kept_files):
            # The inherited plan is sealed and cannot be opened now: plan afresh, and say so.
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.design_unavailable", "boss", "code_task_run", run_id,
                           {"reason": _files_unavailable(_kept_files),
                            "why": "the inherited plan is sealed and its key did not answer; planning again"})
        if resume_design is None and isinstance(inherited, dict) and (inherited.get("plan") or "").strip():
            resume_design = inherited
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.design_resumed", "boss",
                           "code_task_run", run_id,
                           {"from_run": fctx.get("parent_run_id"),
                            "skipped_stages": ["standards", "spec", "plan", "review_plan"]})

    with _transaction(engine) as c:
        # A RE-ENTRY (lease reclaim, a deploy's hand-back, a resume) settles the earlier
        # attempt's hold first: what it spent is the build's, and a hold left to lapse would
        # ask a person to reconcile it.
        if run.get("reservation_id"):
            _release(budget, c, project_id, run["reservation_id"],
                     "re-entry: the earlier attempt's hold settled", run_id=run_id)
        # THE CALL-CLASS GATE (BOSSAPP-999): a project that denies 'build_stage' calls, or whose
        # daily class volume is spent, refuses the build HERE — before any budget is held, with
        # the policy's words on the blocked run, through the same refused-start reading below.
        try:
            from .call_classes import CallClassRefused as _ClassRefused
            from .call_classes import authorize as _authorize_class

            _authorize_class(c, settings, project_id, call_class="build_stage")
        except _ClassRefused as refusal:
            reservation = {"status": "refused", "message": str(refusal), "transient": False,
                           "refused_by": "call_class"}
        else:
            # THE BUILD IS UNDER THE PROJECT'S CAPS (build_budget): its estimate at marginal
            # cost ($0 on a subscription — a gate, refused once the cap's money is spent). A
            # cap with no room refuses the start here, in the governor's words
            # (refused_reservation).
            reservation = budget.reserve(
                c, project_id, category="code_task",
                amount_usd_micros=_build_budget.reservation_estimate(c, settings, project_id),
                reason=f"governed code task: {title[:64]}",
                expires_in_minutes=_build_budget.RESERVATION_MINUTES, job_id=job_id,
                risk_tier=spec.get("risk_tier"))
    if reservation.get("status") != "reserved":
        return refused_reservation(engine, jobs, run_id=run_id, project_id=project_id,
                                   reservation=reservation, fencing_token=fencing_token)
    reservation_id = reservation["reservation_id"]
    with _transaction(engine) as c:
        _build_budget.bind(c, run_id, reservation_id)

    owner, repo = _owner, _repo
    # ONE BASE FOR THE CLONE AND THE PR (build_base_branch): the task's explicit base, else
    # the project's bound branch for this repo, else the host's default. It used to be
    # `spec.base_branch or "main"` for the clone and the GitHub default for the PR, so a
    # project bound to rel/rc10.10-kg built on main and opened PRs against main.
    from . import build_base_branch as _bbb

    with _transaction(engine) as c:
        _bases = _bbb.resolve_build_base(
            c, project_id=project_id, owner=owner, repo=repo,
            explicit=spec.get("base_branch"),
            host_default=lambda: _bbb.host_default_branch(sf.github), run_id=run_id,
            # A DEFAULT BRANCH THAT MOVED is followed, and said (BOSSAPP-1439).
            branch_exists=getattr(sf.github, "branch_exists", None))
        emit_event(c, project_id, "code_task.base_branch_resolved", "boss", "code_task_run",
                   run_id, _bases.as_event())
        if _bases.note:
            emit_event(c, project_id, "code_task.default_branch_moved", "boss",
                       "code_task_run", run_id, {"message": _bases.note,
                                                 "from": _bases.moved_from, "to": _bases.clone})
    base_branch = _bases.clone     # may advance to work_branch below (a repair, a release)
    repo_base_branch = _bases.pr   # the PR base
    # Feedback-iteration: attempts after the first share ONE branch derived from the root
    # run and clone the prior attempt's code, so the model builds ON prior work instead of
    # regenerating from base. The PR on that branch is reused (see create_pull_request).
    root_run = fctx.get("root_run_id") or run_id
    work_branch = _bbb.lineage_clone(run_id, fctx, base_branch, lambda _b: False)[0]
    # A REPAIR continues earlier work of this lineage. A retry whose earlier attempts produced
    # nothing (code_task_service.retry_code_task marks it `fresh_build`: crun_2f76585e died at
    # the clone) is a FRESH build of the same brief: its tree holds no work of this app, so the
    # repair paths (augment the existing suite, cross-run repair prompts) have nothing to act on.
    _is_repair = root_run != run_id and not fctx.get("fresh_build")
    # THE TEMPLATE HOLD (template_push_hold): every push below asks _push_held first —
    # defined before the first one (the follow-up branch cut), so no write reaches the remote
    # before the gates decide (test_every_push_of_the_build_waits_for_the_hold).
    _tpl_applies = _applies_template(engine, run)
    _tpl_gates: Optional[dict] = None     # the template gates' verdicts, once they ran

    def _push_held(where: str) -> bool:
        # THE ONE CHOKE POINT FOR EVERY COMMIT OR UPSERT (#168 review R2): a re-check commits
        # nothing — no checkpoint, rescue, partial PR, preview declaration or PRD record —
        # whatever gate preparation left in the checkout (change_recheck.push_hold_reason).
        reason = _change_recheck.push_hold_reason(
            _recheck, template_push_hold(_tpl_applies, _tpl_gates),
            submitted_review=bool(fctx.get("local_review_of_push")), where=where)
        if reason is None:
            return False
        try:
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.push_held", "boss", "code_task_run", run_id,
                           {"where": where, "reason": reason})
        except Exception:  # noqa: BLE001 — the hold holds whether or not it was recorded
            _log_caught(logger)
            pass
        return True
    # A FIX THAT TARGETS A RELEASE IS BUILT ON ITS OWN BRANCH, cut from the serving commit —
    # never on the lineage branch, whose open PR may carry other runs' unreleased (even
    # rejected) commits (release_scope, the D2 case). Its PR is opened against a base at the
    # serving commit, so it shows only its own diff. No fall back to the shared branch.
    from . import release_scope as _release_scope

    # NOT `_release`: that name is the budget's release (imported above), which every exit of
    # this function calls — shadowing it made every release-scoped fix build crash with
    # "'dict' object is not callable" (Order API release 1.2 fix, crun_a3074b0f).
    _release_target = _release_scope.of_run(fctx)
    from .local_repo import is_local_owner as _is_local_owner_name

    _pushed_branch = str(fctx.get("local_change_branch") or "")
    parent_branch: Optional[str] = None
    if _release_target is not None:
        try:
            work_branch = _release_scope.prepare_branch(sf.github, _release_target)
        except _release_scope.ReleaseBranchError as exc:
            raise RuntimeError(f"release branch: {exc}") from exc
        base_branch = work_branch
    elif _pushed_branch and _is_local_owner_name(owner) and sf.github.branch_exists(_pushed_branch):
        # A FIX ROUND ON A PUSHED LOCAL CHANGE (BOSSAPP-948, local_review.start_fix_round): the
        # build works on the branch the person pushed, so its change set is the one refreshed.
        work_branch = _pushed_branch
        base_branch = _pushed_branch
    else:
        _is_followup = bool(fctx.get("is_followup") or fctx.get("deferred_from_run"))
        if (getattr(sf.github, "kind", "github") != "local"
                and _is_followup
                and work_branch != f"boss/code/{run_id}"):
            _existing_wb = str(fctx.get("work_branch") or "").strip()
            _parent_card = None
            if not _existing_wb:
                with _transaction(engine) as c:
                    _parent_card = _bbb.parent_awaiting_decision(c, project_id, work_branch)
            if _parent_card or (_existing_wb and _existing_wb != work_branch):
                parent_branch = str(fctx.get("parent_branch") or work_branch)
                work_branch = _existing_wb or f"boss/code/{run_id}"
                _cut_sha = (_parent_card or {}).get("head_sha")
                # A held build (applied template, re-check, review of a pushed change) cuts no
                # branch on the remote: it builds on the parent, and its first allowed push
                # creates the branch from there.
                if not _push_held("followup_branch"):
                    try:
                        sf.github.ensure_branch(work_branch, parent_branch, base_sha=_cut_sha)
                    except TypeError:
                        sf.github.ensure_branch(work_branch, parent_branch)
                if sf.github.branch_exists(work_branch):
                    base_branch = work_branch
                elif sf.github.branch_exists(parent_branch):
                    base_branch = parent_branch
                with _transaction(engine) as c:
                    c.execute(
                        sql("UPDATE code_task_runs SET finalize_ctx = "
                            "COALESCE(finalize_ctx,'{}'::jsonb) || CAST(:patch AS JSONB), "
                            "updated_at=now() WHERE id=:id"),
                        {"patch": json.dumps({"work_branch": work_branch,
                                              "parent_branch": parent_branch}),
                         "id": run_id},
                    )
        if parent_branch is None:
            # prior attempt's code is present in the clone (build_base_branch.lineage_clone)
            work_branch, base_branch = _bbb.lineage_clone(run_id, fctx, base_branch,
                                                          sf.github.branch_exists)
    app = GitHubAppAdapter(settings)
    # Shared decision — see repo_token. Prefer the bound MC adapter's token when the
    # factory plane is mission_control_binding so clone and PR use the same credentials.
    # The clone token comes WITH the host it belongs to (BOSSAPP-1286): clone_web_base is that
    # host's web origin, handed to every clone (sandbox, review clone, guest stages).
    from ..identity import github_urls as _github_urls

    token = None
    clone_web_base = ""
    if getattr(sf, "github_plane", None) == "mission_control_binding":
        try:
            token = sf.github._auth_token()  # noqa: SLF001 — intentional dual-plane share
            clone_web_base = _github_urls.web_base_for(sf.github.api_base_url)
        except Exception:  # noqa: BLE001
            _log_caught(logger)
            token = None
    from .local_repo import is_local_owner as _is_local_owner

    if not token and not _is_local_owner(owner):
        # Same third source as the ungoverned path: the credential this project registered in
        # Setup, after the App and the environment — on the repository's own host.
        from .github_connections import build_credential

        with _transaction(engine) as c:
            token, _clone_api = build_credential(c, settings, project_id, owner, repo)
        clone_web_base = _github_urls.web_base_for(_clone_api)

    # THE GRANULAR SANDBOX SEAM IS PLUGGABLE (BOSSAPP-824): the factory resolves
    # the step's explicit override, then the agent's, the project's and the
    # instance's default execution environment, and falls back to exactly the
    # LocalSubprocessProvider this line used to hard-code. With nothing
    # configured the behaviour is byte-identical. The micro-VM lane is NOT
    # chosen here — _resolve_use_microvm below still owns it, freeze flag and
    # all; this seam provisions the control plane's working checkout. The
    # factory opens (and contains) its own lookup transaction.
    provider = make_governed_sandbox_provider(
        settings, engine=engine, project_id=project_id, spec=spec)
    # Lane defaults: builder engine for design/tests/implement, adversary engine for
    # review/security/consistency/mutation — the model that wrote the code isn't the one
    # judging it (removes self-review bias). VAG B2 layers per-STEP (engine, model) routing
    # on top: profile model_routing or spec["model_config"] may pin any step to any engine
    # (route_for_step), so e.g. implement runs native/deepseek while review stays claude_code.
    # The pinned engine (model_config default), the project's choices layered over the
    # deployment's, and the build/review lane engines: ONE function (model_router.stages
    # .lane_engines), which the pre-check's `sandbox.engine` asks too.
    from .model_router.stages import lane_engines

    with _transaction(engine) as _c:
        settings, build_engine, review_engine = lane_engines(_c, settings, project_id, spec)
    # Data-boundary enforcement: restricted/confidential tasks redact PII before any external
    # model call (spec §7.4 / §25). The flag rides on EVERY agent; each run_role honours it.
    data_boundary = spec.get("data_boundary", "internal")
    redact_external = data_boundary in ("restricted", "confidential")
    if redact_external:
        with _transaction(engine) as c:
            record_policy_eval(c, project_id, "data_boundary", "allow", action="redact_external",
                               reason=f"{data_boundary} task — PII redacted before external model calls",
                               detail={"run_id": run_id, "data_boundary": data_boundary})

    agents: dict[str, object] = {}  # one CodeAgent per engine name, reused across steps
    #: THE APP THIS BUILD MAY WRITE IN (ENT-REC-51): the named app, the brief's folder, else the
    #: folder the lineage recorded — set once the checkout says which. Every writing turn of
    #: every engine is told it (_scoped_prompt), and `stayed_in_app` gates the diff on it.
    _write_scope: list[Optional[str]] = [None]
    #: The folders the lineage's brief names: never "another app's" (stayed_in_app).
    _write_exempt: list[str] = []

    def _scoped_prompt(prompt: str) -> str:
        return app_scope_rule(_write_scope[0], prompt)
    stage_routes: dict[str, dict] = {}  # step -> {"engine", "model"} resolved (evidence)

    _agents_lock = threading.RLock()

    def _agent_for(engine_name: str):
        with _agents_lock:
            return _agent_for_locked(engine_name)

    _repo_files_seen: list = []

    def _repo_file_count() -> Optional[int]:
        """Tracked files in the build's checkout (counted once), or None before it exists."""
        if _repo_files_seen:
            return _repo_files_seen[0]
        try:
            path = getattr(sandbox, "path", None)
        except NameError:   # asked before the sandbox is provisioned
            path = None
        if not path:
            return None
        try:
            from .git_safety import tree_git

            got = tree_git(path, "ls-files", "-z", timeout=20, text=False)
            out = got.stdout if got is not None and got.returncode == 0 else b""
            n = out.count(b"\0")
        except Exception:  # noqa: BLE001 — an uncountable repo is sized as a medium one
            n = 0
        _repo_files_seen.append(n or None)
        return _repo_files_seen[0]

    def _money_billed(agent=None) -> bool:
        """Whether the NEXT session spends MONEY (build_budget.next_session_is_money): resolved
        now by the engine's own credential resolution, never the previous session's stamp."""
        def _routed_included() -> bool:
            from .model_routing import call_is_included

            with _transaction(engine) as c:
                return call_is_included(c, settings, project_id, None)
        return _build_budget.next_session_is_money(agent, _routed_included)

    def _ceiling_inputs(agent=None) -> dict:
        """What every ceiling of this build is measured against, read now: its list-price spend
        (money AND included — what the CLI's --max-budget-usd counts), and on a money-billed lane
        its money spent and the tightest period cap's headroom."""
        money = _money_billed(agent)
        out = {"list_spent_micros": 0, "money": money, "build_money_spent_micros": 0,
               "period_headroom_micros": None,
               "risk_tier": risk_tier if risk_tier is not None else _risk.peek(),
               "repo_files": _repo_file_count()}
        try:
            with _transaction(engine) as c:
                out["list_spent_micros"] = _build_budget.list_price_spend(c, run_id)
                if money:
                    out["build_money_spent_micros"] = _build_budget.unsettled_money(
                        c, project_id, run_id)
                    out["period_headroom_micros"] = _build_budget.money_headroom(
                        budget, c, project_id, run_id=run_id)
        except Exception:  # noqa: BLE001 — an unreadable ledger must not unbound the session
            _log_caught(logger)
        return out

    def _session_budget_ceiling(agent=None):
        """THIS SESSION'S spend ceiling, in dollars, asked before each session.

        Sized to a SESSION (`code_agent_session_budget_usd`, scaled by the risk tier and the
        repo's size), never more than what is left of the build's LIST-PRICE allowance — and on
        a MONEY-billed lane never more than the build's money budget left or the tightest period
        cap's headroom, so one session cannot overshoot a cap that is only checked between
        stages (build_budget.session_ceiling_usd). It used to be the per-task MONEY budget less
        the run's money: $2 at list price on every session of a subscription build, which killed
        a medium repo's implement and acceptance sessions mid-answer. None when nothing is set."""
        return _build_budget.session_ceiling_usd(settings, **_ceiling_inputs(agent))

    def _lift_ceiling(requested, agent=None):
        """An escalation's raised ceiling, clamped (build_budget.lifted_ceiling_usd): at most
        MAX_LIFT x the session budget and never past any run-level limit — never compounding."""
        return _build_budget.lifted_ceiling_usd(settings, float(requested),
                                                **_ceiling_inputs(agent))

    def _acquire_session_hold(agent=None, *, requested_usd=None):
        money = _money_billed(agent)
        if not money:
            val = (_lift_ceiling(requested_usd, agent) if requested_usd is not None
                   else _session_budget_ceiling(agent))
            return None, (round(max(float(val), 0.01), 2) if val is not None else None)
        repo_files = _repo_file_count()
        try:
            with _transaction(engine) as c:
                list_spent = _build_budget.list_price_spend(c, run_id)
                money_spent = _build_budget.unsettled_money(c, project_id, run_id)
                return _build_budget.acquire_session_hold(
                    budget, c, project_id, settings,
                    run_id=run_id,
                    list_spent_micros=list_spent,
                    money=True,
                    build_money_spent_micros=money_spent,
                    risk_tier=risk_tier,
                    repo_files=repo_files,
                    requested_usd=requested_usd,
                )
        except _build_budget.SessionBudgetHoldBusy:
            raise
        except Exception:  # noqa: BLE001 — an unreadable ledger falls back to unclamped ceiling
            _log_caught(logger)
            val = (_lift_ceiling(requested_usd, agent) if requested_usd is not None
                   else _session_budget_ceiling(agent))
            return None, (round(max(float(val), 0.01), 2) if val is not None else None)

    def _release_session_hold(hold_id: Optional[str]) -> None:
        if not hold_id:
            return
        with _transaction(engine) as c:
            _build_budget.release_session_hold(c, hold_id)

    def _agent_for_locked(engine_name: str):
        a = agents.get(engine_name)
        if a is None:
            with _transaction(engine) as c:
                a = make_code_agent(
                    settings,
                    engine=engine_name,
                    connection=c,
                    project_id=project_id,
                    mcp=mcp,
                )
            if redact_external:
                a.redact = True
            # EVERY SESSION OF EVERY STAGE RUNS UNDER THE BUILD'S REMAINING BUDGET
            # (engine_contract._default_ceiling): set once here, enforced by the engine itself
            # where it can be (budget_limit), at the stage boundary where it cannot.
            a.budget_ceiling = (lambda _a=a: _session_budget_ceiling(_a))
            a.session_budget_holder = (
                lambda requested_usd=None, _a=a: _acquire_session_hold(
                    _a, requested_usd=requested_usd
                )
            )
            a.session_budget_releaser = _release_session_hold
            # EVERY WRITING TURN IS TOLD WHICH APP IT IS IN (ENT-REC-51): the build, each repair
            # and fix round, a follow-up and a person's Retry, on every engine. Only the pinned
            # benchmark app's implement and solo prompts used to say it.
            a = AppScopedAgent(a, _scoped_prompt)
            agents[engine_name] = a
        # A LOCAL REPOSITORY'S reviewers read the tree, never a GitHub connector (BOSSAPP-1350).
        a.local_repo = _is_local_owner_early(owner)
        # BOSS-407: give the native lane's `bash` tool the SAME runner BOSS uses for
        # verification, so an agent-run command gets the sandbox's tool caches, the
        # repo-local node_modules/.bin on PATH and the process-group kill — not a second,
        # subtly different execution path. Attached per call because the sandbox is
        # provisioned after this closure is defined; it is idempotent.
        if command_container is not None:
            a.command_runner = command_container.as_command_runner()
        elif sandbox is not None and callable(getattr(sandbox, "run", None)):
            a.command_runner = (
                lambda cmd, timeout=None, _sb=sandbox: _sb.run(cmd, timeout=timeout)
            )
        return a

    # BOSS-280: auto-lite mode enforced — at orange/red budget state, class-routed BUILD
    # steps degrade to low_cost (verification lanes and explicit pins never degrade).
    _budget_state = "green"
    try:
        with _transaction(engine) as c:
            _budget_state = str(budget.status_for_project(c, project_id).get(
                "budget_state") or "green")
    except Exception:  # noqa: BLE001 — an unreadable budget never fails the build: route as green
        _record_swallowed(logger, "budget_state", project_id=project_id, run_id=run_id,
                          transaction=lambda: _transaction(engine))
        _budget_state = "green"

    # THE MODEL ROUTER (docs/product/MODEL_ROUTER.md). Every stage boundary asks it. In Fixed
    # mode (the default) it answers with exactly the pre-router resolution — route_for_step →
    # apply_budget_pressure → materialize_route, and the hard-problems lane on escalation — and
    # records why; in Smart mode it picks a tier from the task, floors and the escalation
    # ledger, then a source with headroom.
    from .model_router.stages import StageRouter

    stage_router = StageRouter(
        transaction=lambda: _transaction(engine), settings=settings, project_id=project_id,
        run_id=run_id, spec=spec, title=title, profile=profile, build_engine=build_engine,
        review_engine=review_engine, budget_state=_budget_state, fctx=fctx,
        risk_tier=_risk.peek())

    def _take(step: str, decision) -> tuple:
        if decision.refused:
            # No source may take this stage under the policy — in words, never a silent
            # fallback (docs/product/MODEL_ROUTER.md).
            from .model_router.failover import RouteRefused

            raise RouteRefused(f"{step}: {decision.refusal}")
        stage_routes[step] = {"engine": decision.engine, "model": decision.model,
                              "route_id": decision.id, "tier": decision.tier,
                              **({"effort": decision.effort} if decision.effort else {}),
                              **({"budget_lite": True} if decision.budget_lite else {}),
                              **({"escalated": True} if decision.escalation else {})}
        # Every llm_calls row of this boundary carries the route that chose its model: by its
        # stage (`routes`), which also reaches the panel's worker threads, else the last one.
        # BOSSAPP-780: propagate per-stage effort override when the router bumped effort.
        set_llm_context(route_id=decision.id, routes=_route_ids(),
                        effort_override=decision.effort)
        return decision.engine, decision.model

    def _route_ids() -> dict:
        return {s: r["route_id"] for s, r in stage_routes.items() if r.get("route_id")}

    def _await_route(step: str, **kw):
        """The stage's route — and NEVER STRANDED BY A TEMPORARY OUTAGE: a refusal only because
        its sources are out for now waits (bounded backoff, a half-open trial each time) and
        asks again, saying so in words, instead of failing the stage (Decision 21)."""
        from .model_router.failover import wait_for_route, waiting_words

        def on_wait(decision, pause: float, waited: float) -> None:
            words = waiting_words(decision, pause, step)
            logger.info("run %s: %s", run_id, words)
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.stage_waiting", "boss", "code_task_run",
                           run_id, {"step": step, "why": words, "retry_in_s": round(pause),
                                    "waited_s": round(waited)})

        return wait_for_route(lambda: stage_router.route(step, **kw), on_wait=on_wait)

    def _routed_agent(step: str, decision):
        """(agent, model) for a decision. Smart mode wraps the agent so a limit or a
        transient failure at call time retries the SAME stage on the next source at once
        (model_router.failover); Fixed mode is exactly as before."""
        if _recheck and step in _change_recheck.WRITING_STAGES:
            # A RE-CHECK'S WRITING STAGE STILL HAS A ROUTE (Northgate round 8,
            # crun_69899a6067014b5883c3): the pipeline reads stage_routes[step] after the stage
            # (the model it used, whether a resume keeps the same route), so record the
            # no-write route instead of leaving the stage unknown (KeyError: 'implement').
            stage_routes[step] = {"engine": "none", "model": None, "recheck": True}
            return _change_recheck.NoWriteAgent(step), None
        eng, model = _take(step, decision)
        agent = _agent_for(eng)
        if decision.mode != "smart":
            return agent, model
        from .model_router import store as _route_store
        from .model_router.failover import FailoverAgent

        def reroute():
            _route_store.invalidate(project_id)
            nxt = _await_route(step)
            if nxt.refused:
                return None, None, nxt
            e2, m2 = _take(step, nxt)
            return _agent_for(e2), m2, nxt

        def on_hop(failed: str, nxt, kind: str) -> None:
            try:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.stage_rerouted", "boss",
                               "code_task_run", run_id,
                               {"step": step, "from": failed, "to": nxt.engine,
                                "model": nxt.model, "why": kind})
            except Exception:  # noqa: BLE001 — the record of a reroute is not the reroute
                _log_caught(logger)
                pass

        return FailoverAgent(agent, model, eng, reroute, on_hop), model

    def _route(step: str, **kw):
        """Resolve a step to (agent, model) through the router."""
        return _routed_agent(step, _await_route(step, **kw))

    def _route_escalated(step: str, **kw):
        """The step again, one boundary later, on the evidence that its route produced no
        usable output (write_tests) or that this is the final attempt (implement). Fixed mode:
        the hard-problems lane, as before; Smart mode: the escalation rules."""
        signal = "no_output" if step == "write_tests" else "final_attempt"
        return _routed_agent(step, _await_route(step, signal=signal,
                                                previous=stage_routes.get(step), **kw))

    def _vm_escalation(step: str, escalate: bool, signal: str) -> str:
        """A micro-VM stage's escalation. Fixed: the hard-problems engine override, as before.
        Smart: the signal goes on the ledger and the stage routes normally (_route_names),
        so the escalation rules decide the tier."""
        if not escalate:
            return ""
        if stage_router.is_smart():
            stage_router.signal(step, signal)
            return ""
        return settings.code_agent_strong_engine

    def _route_names(step: str):
        """Like _route but returns (engine_name, model) without building a host agent —
        the micro-VM substrate maps the route onto guest engine env instead. (No budget
        pressure here, as before.)"""
        return _take(step, _await_route(step, budget=False))

    # ---- Hybrid substrate (VAG / sandbox spec §2): the governed pipeline's WORKING
    # stages (write tests / implement / regression / mutation — the ones that EXECUTE
    # generated code) can run each in its own micro-VM, with git as the state carrier:
    # the control plane commits each stage's returned diff to the work branch and the
    # next stage's VM clones it. Judgment (design, review panel, gates, PR) stays here.
    # Constraint honored: the sandbox-service contract is one-shot submit->poll->release
    # (no live exec), and the guest never pushes — only the control plane writes git.
    # Per-run override wins (set by the retry fallback after a micro-VM infra failure, or
    # explicitly on the task); else the project-level setting applies.
    # A re-check judges a host checkout of the branch head: no guest VM writes in its place.
    use_microvm = _resolve_use_microvm(settings, spec) and not _recheck
    from .execution_substrate import normalize_build_substrate
    # The audit record of where THIS run's working stages execute: the micro-VM
    # lane when selected, else the resolved provider's kind (BOSSAPP-824 —
    # 'local' for the default LocalSubprocessProvider, exactly as before).
    execution_substrate = normalize_build_substrate(
        "microvm" if use_microvm else getattr(provider, "kind", "local")
    ).value
    fctx = {**fctx, "execution_substrate": execution_substrate}
    with _transaction(engine) as c:
        c.execute(
            sql("UPDATE code_task_runs SET finalize_ctx=COALESCE(finalize_ctx, '{}'::jsonb) "
                 "|| jsonb_build_object('execution_substrate', CAST(:s AS text)), updated_at=now() "
                 "WHERE id=:id"),
            {"s": execution_substrate, "id": run_id},
        )
    mv = MicroVMProvider(settings) if use_microvm else None
    guest_egress: dict[str, Any] = {}     # the egress clone access, once the identity run starts
    identity_run = None
    guest_vm_ids: list[str] = []          # for release-on-success / retain-on-failure
    accumulated: dict[str, str] = {}      # path -> content committed so far (the PR diff)
    #: Paths the build DELETED (micro-VM: from each guest's `deleted`), committed as deletions.
    deleted_acc: set[str] = set()

    def _sandbox_deleted() -> list[str]:
        """The paths the local sandbox's tree deleted (sandbox.deleted_paths). [] on a sandbox
        that cannot say; never raises."""
        fn = getattr(sandbox, "deleted_paths", None)
        if not callable(fn):
            return []
        try:
            return list(fn())
        except Exception:  # noqa: BLE001 — the written files still commit
            _log_caught(logger)
            return []

    def _deleted_now() -> list[str]:
        return sorted(deleted_acc) if use_microvm else _sandbox_deleted()
    _impl_ran = [False]                   # implement started (or the tree was seeded): save on failure
    guest_base = base_branch              # advances to work_branch once commits exist
    _template_record: Optional[dict] = None   # their receipt (the secret scan's findings)
    # A MULTI-SERVICE APP (services.stacks): the layout the brief asks for, so the test author
    # and the coder are told the per-service layout and commands, and the gate checks for it.
    _stack_ctx = _stack_context(engine, run, title, instructions)
    _stack_layout = _stack_ctx["layout"]
    _stack_note = ""
    if _stack_layout is not None:
        from . import stacks as _stacks

        _stack_note = _stacks.layout_prompt(
            _stack_layout, _app_id_hint(spec, fctx, _stack_layout),
            template_command=_stack_ctx["template_command"],
            template_stack=_stack_ctx["template_stack"])
    _last_stack_plan: list = [None]      # the newest verify's StackPlan, for the later gates
    _last_gate_plan: list = [None]       # the newest verify's GatePlan (local or microvm host re-plan)
    _stack_record: dict = {}

    _app_id = verification_target.official_app_id(spec, fctx)
    # THE APP'S OWN DIRECTORY (the pinned app, else the folder the brief names: `helpdesk-ai/`).
    # A build's tests are its app's tests: the budget counts only those, and a repair's
    # "existing suite" oracle is only those — never other apps' suites at the repo root.
    _app_scope = verification_target.app_scope(spec, fctx)

    def _guest_stage(step: str, stage_name: str, prompt: str, *, test_cmds: list[str],
                     stage_title: str, engine_override: str = ""):
        """Run one working stage in its own micro-VM and return the CodeAgentResult.
        The guest clones `guest_base` (base branch, or the work branch once stages have
        committed) and never pushes; its diff comes back for the control plane to judge."""
        nonlocal cost
        if engine_override:
            eng_name, model = engine_override, None
        else:
            eng_name, model = _route_names(step)
        from .repo_host import guest_github_web

        # The guest is a send point: the token's own host, checked (BOSSAPP-1286).
        guest_web = guest_github_web(token, clone_web_base)
        guest_spec = {
            "task_id": f"{run_id}-{step}", "owner": owner, "repo": repo,
            "base_branch": guest_base, "work_branch": work_branch,
            "title": stage_title,
            "instructions": (f"{_scoped_prompt(prompt)}\n\nWhen your role's work is complete, "
                             "set done=true in your JSON reply."),
            "acceptance_criteria": [], "test_commands": test_cmds,
            "token": token, "timeout": settings.code_agent_timeout_seconds,
            "github_web": guest_web,
            "max_turns": int(getattr(settings, "code_agent_guest_max_turns", 120) or 120),
        }
        if guest_egress.get("spec"):
            # The guest's shim holds the per-run egress credential; no GitHub token is sent.
            guest_spec["egress"] = guest_egress["spec"]
        if _app_id:
            guest_spec["app_root"] = _app_id
        with _transaction(engine) as c:
            guest_spec.update(
                _guest_engine_fields(
                    settings,
                    eng_name,
                    model,
                    connection=c,
                    project_id=project_id,
                )
            )
        set_llm_context(stage=stage_name)
        # BURST CONTROL (#111 extended to the guest lane): a whole guest build is one long,
        # turn-dense Anthropic consumer. Dispatch it under the model rate limiter's per-provider
        # slot so concurrent guest builds are bounded and a rolling-window burst can't happen.
        # The guest surfaces a 429/usage-limit in its RESULT (not as an exception), so classify
        # res.error too — that feeds the AIMD backoff (halve concurrency + wait) on the next call.
        limiter = get_rate_limiter(settings)
        provider = provider_of(eng_name)
        # WAITING FOR THE LANE IS NOT THE SAME AS DOING THE WORK.
        #
        # Both used to land in the phase's wall time as one undifferentiated number, so a stage
        # that queued four minutes for a slot and then ran for one was indistinguishable from a
        # stage that worked for five. Measured across 70 runs, 71% of wall time was not model
        # latency — and no record said which part of it was queueing. These two numbers are how
        # that question gets answered from data instead of by inference.
        _stage_started = time.monotonic()
        # A guest stage (a writer, the regression seat's suite) works the machine: it holds the
        # build's heavy-build slot, taken BEFORE the model lane so a build waiting for its slot
        # never sits on a lane another build could use (heavy_slot).
        from . import heavy_slot as _heavy_slot

        with _heavy_slot.heavy(run_id), limiter.slot(provider) as _slot:
            _work_started = time.monotonic()
            res = mv.run_code_task(guest_spec, tenant_id=project_id)
            _work_ms = int((time.monotonic() - _work_started) * 1000)
            if is_rate_limit_error(getattr(res, "error", None) or getattr(res, "summary", "")):
                limiter.report_rate_limited(provider)
            else:
                limiter.report_ok(provider)
        _record_stage_timing(
            stage_name, step,
            waited_ms=int(getattr(_slot, "waited_seconds", 0.0) * 1000),
            work_ms=_work_ms,
            total_ms=int((time.monotonic() - _stage_started) * 1000),
            provider=provider, engine_name=eng_name,
        )
        if mv.last_sandbox_task_id:
            guest_vm_ids.append(mv.last_sandbox_task_id)
            with _transaction(engine) as c:
                c.execute(
                    sql("UPDATE code_task_runs SET finalize_ctx=COALESCE(finalize_ctx, '{}'::jsonb) "
                         "|| jsonb_build_object('sandbox_task_id', CAST(:sid AS text), "
                         "'sandbox_task_ids', CAST(:ids AS JSONB)), updated_at=now() WHERE id=:id"),
                    {"sid": mv.last_sandbox_task_id, "ids": json.dumps(guest_vm_ids), "id": run_id},
                )
        cost += int(res.cost_usd_micros or 0)
        record_llm_call(engine_name=f"guest:{eng_name}",
                        usage=_guest_billed(res.usage, guest_spec),
                        cost_usd_micros=int(res.cost_usd_micros or 0),
                        turns=int(res.turns or 0))
        return res

    _left_out_said: set[str] = set()

    def _note_left_out(box) -> None:
        """Say on the run which files this build made that are NOT its work (build output a
        compiled stack left in the repository, a binary): sandbox.diff left them out instead of
        failing the build. Recorded once per file; never raises."""
        notes = [n for n in (getattr(box, "left_out", None) or [])
                 if isinstance(n, dict) and n.get("path") not in _left_out_said]
        if not notes:
            return
        try:
            with _transaction(engine) as c:
                c.execute(sql(
                    "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) "
                    "|| jsonb_build_object('left_out', COALESCE(finalize_ctx->'left_out', "
                    "'[]'::jsonb) || CAST(:n AS JSONB)), updated_at = now() WHERE id = :id"),
                    {"n": json.dumps(notes), "id": run_id})
                emit_event(c, project_id, "code_task.files_left_out", "boss", "code_task_run",
                           run_id, {"files": notes})
            _left_out_said.update(str(n.get("path")) for n in notes)
        except Exception:  # noqa: BLE001 — a note never fails the build
            _log_caught(logger)

    _app_map_entry: list = [None]

    def _guard_write_boundary(stage: str, paths: list[str]) -> None:
        """BOSSAPP-555: enforce or report writes outside the app's App Map root_path.

        When a subfolder app has a stored App Map (or resolved app folder), emit
        `code_task.write_outside_app` for any files outside `root_path` (+ `shared_paths` +
        BOSS-owned root files). In enforce mode (confirmed App Map or explicit env
        BOSS_APP_MAP_WRITE_BOUNDARY=enforce), refuse before pushing/committing."""
        from . import app_root as _app_root

        entry = _app_map_entry[0]
        app_rel = entry.rel_or_none() if entry is not None else (_app_root.clean_rel(_app_id or _app_scope))
        if not app_rel:
            return
        shared = entry.shared_paths if entry is not None else ()
        outside = _app_root.files_outside_app(paths, app_rel, shared=shared)
        if not outside:
            return
        env_mode = str(os.environ.get("BOSS_APP_MAP_WRITE_BOUNDARY") or "").strip().lower()
        if env_mode in ("enforce", "refuse", "report", "off"):
            mode = env_mode
        else:
            mode = "enforce" if (entry is not None and entry.status == "confirmed") else "report"
        if mode == "off":
            return
        try:
            with _transaction(engine) as c:
                emit_event(
                    c, project_id, "code_task.write_outside_app", "boss",
                    "code_task_run", run_id,
                    {"stage": stage, "app_root": app_rel, "offending_paths": outside[:50],
                     "count": len(outside), "mode": mode},
                )
        except Exception:  # noqa: BLE001
            _log_caught(logger)
        if mode in ("enforce", "refuse"):
            raise _app_root.WriteBoundaryViolation(app_rel, outside, shared=shared)

    def _commit_stage(files, message: str, deleted=()) -> None:
        """Commit a stage's returned files to the work branch (control-plane-only git;
        requires the task repo to be the deployment's configured target repo). `deleted`: the
        paths the stage removed (the guest's `deleted`): they are deleted on the branch too."""
        nonlocal guest_base
        if not files and not deleted:
            return
        _guard_write_boundary(
            "stage_commit",
            [fc.path for fc in (files or [])] + [str(p) for p in (deleted or ())],
        )
        if _push_held("stage_commit"):
            return
        sf.github.ensure_branch(work_branch, base_branch)
        # One commit per stage where the host can (software_factory.commit_change).
        commit_change(sf.github, work_branch, with_deletions(files, deleted), message)
        for fc in files or []:
            accumulated[fc.path] = fc.content
            deleted_acc.discard(fc.path)
        written = {fc.path for fc in files or []}
        for p in deleted or []:
            if str(p) in written:
                continue
            # A path an EARLIER stage wrote and this one deleted is gone: the PR re-commits
            # `accumulated`, so leaving it there would put the file back on the branch.
            accumulated.pop(str(p), None)
            deleted_acc.add(str(p))
        guest_base = work_branch
        _record_work_branch("stage_commit")

    def _record_work_branch(label: str) -> None:
        """Record on the run that its work is on the lineage branch: how a retry knows there is
        work to build onto (code_task_service.lineage_kept_work). Best-effort, never fatal."""
        try:
            with _transaction(engine) as c:
                c.execute(sql(
                    "UPDATE code_task_runs SET finalize_ctx=COALESCE(finalize_ctx,'{}'::jsonb) "
                    "|| jsonb_build_object('work_branch', CAST(:b AS text), "
                    "'checkpointed_after', CAST(:s AS text)), updated_at=now() WHERE id=:id"),
                    {"b": work_branch, "s": label, "id": run_id})
        except Exception:  # noqa: BLE001 — the push happened whether or not it was recorded
            _log_caught(logger)

    def _declare_preview_app() -> None:
        """Record WHICH app this build produced, so no later step has to work it out.

        The preview used to re-derive this from the finished repository, and got it wrong five
        times in five different ways — each fix teaching the resolver one more shape while the
        shared sandbox repo gained another app on every run. The build is the only place that
        knows the answer for certain: `accumulated` is exactly the files this run wrote, before
        anything else is layered on top.

        Never raises and never blocks the PR. A build that cannot name its app is the case that
        already existed — the resolver still tries — so failing here would trade a working
        fallback for a lost delivery.
        """
        try:
            from .preview_service import DECLARED_APP_FILE, declare_app_entry
            # The files the PR will carry. On the local substrate `accumulated` holds only
            # what the last checkpoint pushed, which predates any fix round — the same tree
            # the app_serves gate just proved, not an older one.
            built = (dict(accumulated) if use_microvm
                     else {fc.path: fc.content for fc in sandbox.diff()})
            entry = declare_app_entry(list(built.keys()), built.get)
            if not entry:
                return
            if _push_held("declare_preview_app"):
                return
            sf.github.upsert_file(
                work_branch, DECLARED_APP_FILE, entry + "\n",
                f"governed: declare preview app ({entry})")
            accumulated[DECLARED_APP_FILE] = entry + "\n"
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.preview_app_declared", "boss",
                           "code_task_run", run_id, {"entry": entry})
        except Exception as exc:  # noqa: BLE001 — a declaration must never sink a finished build
            _log_caught(logger)
            logger.warning("could not declare the preview app for %s: %s", run_id, exc)

    def _commit_approved_prd() -> None:
        """THE PRD LANDS WITH THE PR (BOSSAPP-929): the approved PRD this build came from, and
        its meeting minutes, committed to the work branch as docs/prd/<slug>.md through the same
        repo host the stages commit through (GitHub, or a local-first project's own repository).
        Never raises and never blocks the PR: a build without its PRD file is the old delivery."""
        try:
            from . import prd_record

            with _transaction(engine) as c:
                prd = approved_prd_design.find_approved_prd(c, project_id, fctx or {})
            if not prd or _push_held("prd_record"):
                return
            with _transaction(engine) as c:
                record = prd_record.commit_to_branch(c, sf.github, project_id=project_id,
                                                     decision_id=prd["decision_id"],
                                                     branch=work_branch)
                if record:
                    emit_event(c, project_id, "code_task.prd_committed", "boss", "code_task_run",
                               run_id, record)
            if record:
                accumulated[record["path"]] = prd["markdown"] + "\n"
        except Exception as exc:  # noqa: BLE001 — the PRD file must never sink a finished build
            _log_caught(logger)
            logger.warning("could not commit the approved PRD for %s: %s", run_id, exc)

    _lease_owner_at_start: dict[str, Optional[str]] = {"v": None}

    def _lease_owner_now() -> Optional[str]:
        try:
            with _transaction(engine) as c:
                return c.execute(sql(
                    "SELECT lease_owner FROM jobs WHERE id=:j"), {"j": job_id}).scalar()
        except Exception:  # noqa: BLE001
            _log_caught(logger)
            return _lease_owner_at_start["v"]  # unknown -> assume unchanged, never false-abort

    def _emit_cmd(label: str, result) -> None:
        """Put one sandbox command's cost in the ACTIVITY LOG, not just the container log.

        A phase reading "Engineer implementing — 27m46s — no model call" is accurate and
        useless: it says the model was not the cost without saying what was. The cost is here —
        `npm install`, the Playwright browser download, the test command — and until now none
        of it reached the log an operator is told to look at, so the only honest answer to
        "where did the time go" was "open a shell on the box".

        A slow command is a WARN so it stands out from the ordinary ones without needing a
        filter. Never raises: a diagnostic that can fail a build is worse than no diagnostic.
        """
        try:
            ms = int(getattr(result, "duration_ms", 0) or 0)
            with _transaction(engine) as c:
                emit_event(
                    c, project_id,
                    "sandbox.command_slow" if ms >= 60_000 else "sandbox.command",
                    "boss", "code_task_run", run_id,
                    {"label": label,
                     "command": str(getattr(result, "command", ""))[:200],
                     "duration_ms": ms,
                     "seconds": round(ms / 1000, 1),
                     "exit_code": getattr(result, "exit_code", None),
                     "timed_out": bool(getattr(result, "timed_out", False))},
                )
        except Exception:  # noqa: BLE001 — instrumentation never fails a run
            _log_caught(logger)
            pass

    def _record_stage_timing(stage_name: str, step: str, *, waited_ms: int, work_ms: int,
                             total_ms: int, provider: str, engine_name: str) -> None:
        """Append one stage's wait/work split to the run, and log it.

        `phase_timings` says a phase took five minutes. It cannot say whether those were spent
        queueing for a model lane, booting a VM, or generating code — and the three have
        completely different fixes. This is the missing half: per stage, how long the lane made
        it wait before any work started.

        Never fails a run. A diagnostic that can break a build is worse than no diagnostic.
        """
        try:
            entry = {
                "stage": stage_name, "step": step,
                "waited_ms": int(waited_ms), "work_ms": int(work_ms),
                "total_ms": int(total_ms),
                "provider": provider, "engine": engine_name,
            }
            queue_pct = (100.0 * waited_ms / total_ms) if total_ms else 0.0
            logger.info(
                "stage timing run=%s stage=%s waited=%.1fs work=%.1fs (%.0f%% of it was queueing)",
                run_id, stage_name, waited_ms / 1000, work_ms / 1000, queue_pct,
            )
            with _transaction(engine) as c:
                # IN THE ACTIVITY LOG, not only in a container log nobody can read. "Where did
                # the time go" has to be answerable from the screen the operator is sent to.
                emit_event(
                    c, project_id,
                    "stage.queued" if waited_ms >= 30_000 else "stage.timing",
                    "boss", "code_task_run", run_id,
                    {"stage": stage_name, "step": step,
                     "waited_seconds": round(waited_ms / 1000, 1),
                     "work_seconds": round(work_ms / 1000, 1),
                     "queueing_pct": round(queue_pct),
                     "provider": provider, "engine": engine_name},
                )
                c.execute(
                    sql("UPDATE code_task_runs SET finalize_ctx = "
                        "COALESCE(finalize_ctx, '{}'::jsonb) || jsonb_build_object("
                        "  'stage_timings', COALESCE(finalize_ctx->'stage_timings', '[]'::jsonb)"
                        "    || jsonb_build_array(CAST(:entry AS JSONB))), "
                        "updated_at = now() WHERE id = :id"),
                    {"entry": json.dumps(entry), "id": run_id},
                )
        except Exception:  # noqa: BLE001 — instrumentation never fails a run
            _log_caught(logger)
            pass

    def _phase(c, name: str) -> None:
        """Set the run's phase under the fence.

        `_set_phase` wrote unguarded from every stage, which is why the console showed the
        phase moving BACKWARDS (implement -> write_tests) while two executions raced. A fenced
        executor's phase write now affects 0 rows and raises instead of rewriting history.
        """
        # Fence the write AND keep everything _set_phase did. My first version wrote only
        # `phase = :ph` and silently dropped phase_timings/phase_started_at, so the console's
        # per-step timings — the operator's main way of seeing where a task spends its time —
        # went blank on every run after the fencing change. A guard that quietly removes
        # behaviour is a regression wearing a safety jacket.
        # EVERY PHASE IS A STAGE BOUNDARY (factory test D1). Stop was only checked before
        # write_tests and implement, so a build stopped during its checks ran on through review
        # and opened its PR. Reads only (MVCC): it never waits on the row `c` may hold.
        _abort_if_cancelled(f"phase->{name}", spends=name not in _DELIVERY_PHASES)
        _start_profile.mark(f"phase:{name}", run_id)
        from .run_fencing import guarded_update
        guarded_update(
            c, run_id, _fence,
            """phase = :ph,
               finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb)
                 || jsonb_build_object('phase_started_at', to_jsonb(now()))
                 || CASE
                      WHEN finalize_ctx ? 'phase_started_at' AND phase IS NOT NULL THEN
                        jsonb_build_object(
                          'phase_timings',
                          COALESCE(finalize_ctx->'phase_timings', '[]'::jsonb)
                          || jsonb_build_array(jsonb_build_object(
                               'phase', phase,
                               'ms', GREATEST(0, EXTRACT(EPOCH FROM (
                                      now() - (finalize_ctx->>'phase_started_at')::timestamptz
                                    )) * 1000)::bigint)))
                      ELSE '{}'::jsonb
                    END""",
            {"ph": name}, where=f"phase->{name}")

    def _close_phase() -> None:
        """Bank the CURRENT phase's duration, without starting another one.

        A phase is only ever timed by the phase that FOLLOWS it, so the last one is never
        recorded: the run ends through `_fenced_status(..., "phase='done'")`, which is raw SQL
        that bypasses `_phase`. `opening_pr` — pushing the branch, opening the PR, evaluating
        gates — therefore contributed nothing to `phase_timings` on every run ever.

        Measured on crun_3659274905154: phases summed to 13.6m against 16.3m of wall clock, and
        the missing 2.7m sat between `code_task.gate_advisory` and `code_task.pr_opened` with no
        phase, no turns and no log line. 17% of the run, invisible — indistinguishable, from the
        console, from the stalls this whole investigation was about.

        Deliberately does NOT write `phase`. When another execution has already finished this
        run, overwriting its verdict is exactly what the terminal-write guard exists to prevent;
        appending a timing entry is safe either way.
        """
        from .run_fencing import guarded_update
        try:
            # ITS OWN TRANSACTION, COMMITTED BEFORE THE TERMINAL WRITE.
            #
            # The first version took a connection and was called inside the same `with
            # _transaction(...)` block as `_fenced_status` — which opens a SECOND connection and
            # updates the SAME row. The outer transaction held a row lock on the run, the inner
            # one waited for it, and the outer could not commit until the inner returned. The
            # run hung in `opening_pr` for 26 minutes with no error, its pull request already
            # created and its receipt already written. Nothing before this wrote to
            # `code_task_runs` from that block, which is why the nesting had been harmless.
            with _transaction(engine) as c:
                guarded_update(
                    c, run_id, _fence,
                    """finalize_ctx = COALESCE(finalize_ctx, '{}'::jsonb)
                     || CASE
                          WHEN finalize_ctx ? 'phase_started_at' AND phase IS NOT NULL THEN
                            jsonb_build_object(
                              'phase_timings',
                              COALESCE(finalize_ctx->'phase_timings', '[]'::jsonb)
                              || jsonb_build_array(jsonb_build_object(
                                   'phase', phase,
                                   'ms', GREATEST(0, EXTRACT(EPOCH FROM (
                                          now() - (finalize_ctx->>'phase_started_at')::timestamptz
                                        )) * 1000)::bigint)))
                          ELSE '{}'::jsonb
                        END""",
                    {}, where="phase->close")
        except Exception:  # noqa: BLE001 — a timing entry must never cost a finished run its PR
            _log_caught(logger)
            pass

    def _fenced_status(status: str, extra_set: str = "", params: Optional[dict] = None) -> bool:
        """Set the run's status under BOTH the fence and the state machine.

        Returns False when the transition is refused because the run is already terminal —
        which means another execution finished it, and this one must not overwrite that.
        Raises RunFenced (-> CodeTaskCancelled) when this execution has been fenced.
        """
        from .run_fencing import guarded_status
        with _transaction(engine) as c:
            return guarded_status(c, run_id, _fence, status, extra_set, params)

    def _abort_if_cancelled(where: str, spends: bool = True) -> None:
        """Stop a run the operator cancelled. Cancellation was a DB update nobody read: one
        cancelled run kept executing for 40 minutes and $6.73 afterwards, and cancelled runs
        later overwrote their own status. Checked at stage boundaries so it costs one cheap
        query per stage and never interrupts an agent mid-call.

        `spends`: the next stage spends model money, so the budget is checked too
        (_stop_if_cap_reached). Delivery of finished work (the PR) passes False."""
        # THE ENGINE COULD NOT RUN (harness_failures): a stage that swallowed the failure does
        # not get to start the next one — the build ends here with the harness verdict.
        _stop_on_harness_failure(where)
        learning_writeback.observe(engine, project_id=project_id, hook="build_stage", run_id=run_id,
                                   where=where)
        try:
            with _transaction(engine) as c:
                st = c.execute(sql("SELECT status FROM code_task_runs WHERE id=:id"),
                               {"id": run_id}).scalar()
        except Exception:  # noqa: BLE001 — never let the check itself break a run
            _log_caught(logger)
            return
        # ANY terminal status stops this executor, not just `cancelled`.
        # crun_ccfc0212 was marked FAILED with its job deadlettered, and kept working: it
        # spent a further $5.63 across review_code, write_tests and a $4.01 implement,
        # delivering to a run that had already ended. Cancellation was covered and fencing was
        # covered; "the run is finished and I am still going" was not — the same half-covered
        # shape as the PR rescue being wired only to crashes.
        if st in ("cancelled", "failed", "completed", "superseded"):
            raise CodeTaskCancelled(
                f"run is already terminal ({st}); stopping this executor at {where}")
        # A STOP PRESSED WHILE THIS EXECUTOR HELD THE RUN ROW is a request row, not a status
        # (code_task_service.cancel_run, factory test D1): honoured here, at the boundary.
        try:
            from .code_task_service import pending_stop
            with _transaction(engine) as c:
                stop = pending_stop(c, run_id)
        except Exception:  # noqa: BLE001
            _log_caught(logger)
            stop = None
        if stop:
            raise CodeTaskCancelled(f"stopped by {stop.get('actor')}; stopping at {where}")
        # DUPLICATE-EXECUTION GUARD. If another worker has taken this job's lease, THIS
        # execution is a duplicate and must stop. Measured on job_2fbe88e6: a lease expired,
        # a second worker reclaimed it, the first kept running, and both executed the same
        # stages — two write_tests completed 29 seconds apart, 6 agent processes on one task,
        # 87 minutes with no implementation. The worker-side 409 check catches this only when
        # a heartbeat happens to fire; checking at every stage boundary makes it structural.
        # Fencing is the authority now: if another execution has claimed this run, stop.
        # The stage-boundary check is belt-and-braces — the guarded writes below would reject
        # us anyway, but failing fast here avoids paying for a whole stage first.
        try:
            with _transaction(engine) as c:
                assert_owner(c, run_id, _fence, where)
        except RunFenced as exc:
            raise CodeTaskCancelled(str(exc)) from exc
        if spends:
            _stop_if_cap_reached(where)

    def _stop_if_cap_reached(where: str) -> None:
        """THE CAPS STOP A BUILD AT A STAGE BOUNDARY (build_budget.cap_reached). The hold is
        renewed for the next stage first, so a long build keeps it; then, if the money settled
        this period plus what running builds have spent reaches a cap, the build stops here,
        before the next stage spends. Its own transaction: it never waits on the row `c` holds.
        A budget that cannot be read never stops a build."""
        try:
            with _transaction(engine) as c:
                _build_budget.renew(budget, c, project_id, reservation_id)
                # With the run: an approved budget override for its lineage adds room (884).
                reached = _build_budget.cap_reached(budget, c, project_id, run_id=run_id)
        except Exception:  # noqa: BLE001 — never let the check itself break a run
            _log_caught(logger)
            return
        if reached:
            raise BuildBudgetStopped(
                f"{reached['message']} The build stopped before {where.removeprefix('phase->')}"
                "; its work so far is kept, and Retry continues it.")
        # THE BUILD'S OWN ALLOWANCE (build_budget.allowance_reached): a build that used its
        # list-price allowance — or, on an API key, its money budget — stops here in its own
        # words, instead of handing every later session a one-cent ceiling.
        try:
            inputs = _ceiling_inputs(next(iter(agents.values()), None))
            with _transaction(engine) as c:
                override = _build_budget.override_money(c, project_id, run_id)
            def _used(tier):
                return _build_budget.allowance_reached(
                    settings, list_spent_micros=inputs["list_spent_micros"], money=inputs["money"],
                    build_money_spent_micros=inputs["build_money_spent_micros"],
                    override_micros=override, risk_tier=tier, repo_files=inputs["repo_files"])

            if inputs["risk_tier"] is None:
                # THE TIER IS STILL BEING DECIDED (risk_decision): the allowance stops nothing
                # under ANY tier the decision can return, or the build waits for it.
                used = (_used(_risk.tier()) if any(_used(t) for t in (0, 1, 2, 3)) else None)
            else:
                used = _used(inputs["risk_tier"])
        except Exception:  # noqa: BLE001 — never let the check itself break a run
            _log_caught(logger)
            return
        if used:
            raise BuildBudgetStopped(
                f"{used} The build stopped before {where.removeprefix('phase->')}; its work so "
                "far is kept, and Retry continues it once a person approves more (a budget "
                "override) or raises the allowance.")

    def _stop_on_harness_failure(where: str) -> None:
        """Raise the run's harness failure, if a session of this run found its engine cannot
        run. Every agent call after it already refuses (no spend); this stops the pipeline at
        the next boundary — before review, repair or a quality gate judges code written blind."""
        from .harness_failures import HarnessFailure, tripped

        verdict = tripped(run_id)
        if verdict is not None:
            raise HarnessFailure(verdict)

    def _save_workspace(where: str) -> int:
        """Keep this attempt's changed files on the run so a retry continues from them
        (`saved_workspace_files`). Local only — nothing is pushed, so the template hold stands.

        A BLOCKED BUILD KEEPS ITS WORK, NEVER ITS SECRET. When the secret gate failed, the tree
        is kept with each flagged value redacted in place (secret_scan.without_secrets; a file
        that cannot be cleaned is dropped). It used to keep nothing: crun_ced396a4 was blocked
        for one literal, its sandbox was thrown away, and the Retry "repaired" an empty tree.
        Pushing instead was rejected: a template build's pushes wait for its gates (the hold),
        and the lineage branch may already carry an open PR.
        Best-effort, never fatal; returns how many files were saved."""
        if not _impl_ran[0]:
            return 0
        try:
            files = (list(accumulated.items()) if use_microvm
                     else [(fc.path, fc.content) for fc in sandbox.diff()])
            kept = [{"path": p, "content": c} for p, c in files if workspace_keepable(p)]
            gone = sorted(deleted_acc) if use_microvm else _sandbox_deleted()
            redacted: list[str] = []
            dropped: list[str] = []
            if (_tpl_gates or {}).get("no_committed_secrets") is False:
                from ..templates.secret_scan import without_secrets

                _found = (((_template_record or {}).get("evidence") or {})
                          .get("secret_scan") or {}).get("findings") or []
                clean, redacted, dropped = without_secrets(
                    {f["path"]: f["content"] for f in kept if isinstance(f["content"], str)},
                    _found)
                kept = [{"path": p, "content": c} for p, c in clean.items()]
            kept += [{"path": p, "deleted": True} for p in gone
                     if p not in {f["path"] for f in kept}]
            if not kept:
                return 0
            with _transaction(engine) as c:
                from .build_files import put as _put_build_files

                # Sealed at rest with run data encryption on (build_files); else merged as before.
                _put_build_files(c, run_id, {"saved_workspace": {
                    "files": kept, "after": where[:120], "file_count": len(kept),
                    **({"secrets_redacted_in": redacted} if redacted else {}),
                    **({"dropped_for_secrets": dropped} if dropped else {})}}, project_id=project_id)
                emit_event(c, project_id, "code_task.workspace_saved", "boss", "code_task_run",
                           run_id, {"after": where[:120], "files": len(kept),
                                    **({"secrets_redacted_in": redacted} if redacted else {}),
                                    **({"dropped_for_secrets": dropped} if dropped else {})})
            return len(kept)
        except Exception:  # noqa: BLE001 — saving the work must never mask the real exit
            _log_caught(logger)
            return 0

    def _rescue_pr(reason: str) -> Optional[str]:

        """Open a [partial] PR for whatever this run built. Safe to call from ANY exit.

        THE DELIVERABLE IS THE PR. This was first written inline in the `except Exception`
        handler, which covered crashes and nothing else — five other exits (no_test_files,
        not_a_code_task, budget denied, gate override, PR-step exhausted) `return` directly
        and skipped it entirely, so a run could still hand the operator an error string while
        its code sat in a sandbox about to be deleted.

        Idempotent: propose_pull_request dedupes on code:task:<run_id>, so calling it here and
        again later cannot open two PRs. Returns the url or None; never raises.
        """
        from .github_adapter import partial_title as _partial_title

        # EVERY EXIT KEEPS THE WORK LOCALLY FIRST, held or not, so a retry can continue from it.
        _save_workspace(f"exit: {reason}")
        try:
            if _push_held("partial_pr"):
                return None
            n = _checkpoint("exit")
            if not n:
                return None
            from . import test_evidence as _test_evidence

            _rescue_host = "local" if getattr(sf.github, "kind", "") == "local" else "github"
            _rescue_te = _test_evidence.render_pr_section(
                _test_evidence.build_evidence_record(
                    evidence={"substrate": "microvm" if use_microvm else "local"},
                    host_kind=_rescue_host,
                    extra_not_run=[f"Quality gates did not complete (partial rescue: {reason[:160]})"],
                )
            )
            rescue_files = (
                [FileChange(path=p, content=content) for p, content in accumulated.items()]
                if use_microvm
                else sandbox.diff()
            )
            rescue_deleted = _deleted_now()
            rescue_pr_base = _release_target["pr_base"] if _release_target else repo_base_branch
            # A RESCUE NEEDS NO FRESH RESERVATION (rescue_of_run): the money was spent, and
            # this exit settles it on the build's own hold. Passing None here used to
            # raise a blocking "Missing active reservation" card on every failure and never
            # open the partial PR (since rc.1). run_id is named so a refused rescue can
            # still see that the fix run is dead and leave no reservation decision
            # (BOSSAPP-984).
            pr = sf.propose_pull_request(
                None, project_id, task_id, reservation_id=reservation_id,
                rescue_of_run=run_id, run_id=run_id,
                dedupe_key=f"code:task:{run_id}", title=_partial_title(title),
                branch_name=work_branch,
                summary=("INCOMPLETE — this run did not finish.\n\n"
                         f"It stopped because: {reason}\n\n"
                         f"The {n} file(s) it had written are on this branch, so the work is "
                         "not lost and can be reviewed or continued with a retry. The quality "
                         "gates did NOT run to completion — treat this as work-in-progress, "
                         "not a reviewed change.\n\n"
                         + _rescue_te),
                files=rescue_files,
                deleted_paths=rescue_deleted,
                created_by_job_id=job_id, actual_usd_micros=cost,
                pr_base=rescue_pr_base,
                **({"parent_branch": parent_branch} if parent_branch else {}),
                monitoring_removals=_monitoring_removals(spec),
                db_engine=engine)
            with _transaction(engine) as c:
                if pr.get("status") in ("created", "succeeded"):
                    url = pr.get("pull_request_url") or pr.get("url")
                    c.execute(sql("UPDATE code_task_runs SET pull_request_url=:u, updated_at=now() "
                                  "WHERE id=:id AND pull_request_url IS NULL"),
                              {"u": url, "id": run_id})
                    emit_event(c, project_id, "code_task.partial_pr_opened", "boss",
                               "code_task_run", run_id,
                               {"url": url, "files": n, "reason": reason[:200]})
                    return url
                # NOT OPENED: an event on the run, never a card a person must clear.
                emit_event(c, project_id, "code_task.partial_pr_failed", "boss",
                           "code_task_run", run_id,
                           {"status": str(pr.get("status") or ""),
                            "error": str(pr.get("message") or pr.get("error") or "")[:200],
                            "reason": reason[:200]})
        except Exception as exc:  # noqa: BLE001 — a failed rescue must never mask the real exit
            _log_caught(logger)
            try:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.partial_pr_failed", "boss",
                               "code_task_run", run_id,
                               {"error": f"{type(exc).__name__}: {exc}"[:200]})
            except Exception:  # noqa: BLE001
                _log_caught(logger)
                pass
        return None

    def _mark_stage_done(stage: str) -> None:
        mark_stage_done(engine, project_id, run_id, stage)
        # THE INSTALL-WIDE WORK HOLD (Infra Agent, BOSSAPP-1157): a stage boundary is the
        # build's checkpoint. Under the hold the stage's work is kept (committed above, marked
        # done here) and the job is handed back with no attempt spent; the resume path skips
        # completed stages. Never mid-stage: the hold never kills.
        from . import work_hold as _work_hold

        if _work_hold.active_for_run(engine, "code.task", run_id):
            raise _PauseAtCheckpoint(stage)

    # BOSSAPP-826 WORKSPACE SNAPSHOTS: armed at the provision site below only when
    # BOSS_WORKSPACE_SNAPSHOTS=remote and the sandbox is remote. None otherwise, so with
    # the knob off (the default) _checkpoint behaves exactly as before.
    _ws_snapshot: list = [None]

    _up_for_merge: list = [None]
    #: Set when this build carries a validation contract (_remediation below). Only such a build
    #: skips mid-build checkpoints on a change up for merge; every other build keeps them, so a
    #: lease reclaim or an Infra-Agent pause resumes from the branch exactly as before.
    _validation_build: list = [False]

    def _branch_up_for_merge() -> bool:
        """The work branch already carries an open change (this lineage opened a PR, or a
        person's pushed change is being fixed): checkpoints stay off it. Read once per run."""
        if _up_for_merge[0] is None:
            try:
                with engine.connect() as c:
                    _up_for_merge[0] = bool(c.execute(sql(
                        "SELECT 1 FROM code_task_runs WHERE id <> :me AND (id = :root OR "
                        "finalize_ctx->>'root_run_id' = :root) AND pull_request_url IS NOT NULL "
                        "LIMIT 1"), {"me": run_id, "root": root_run}).first()) or bool(c.execute(
                        sql("SELECT 1 FROM local_change_sets WHERE project_id = :p AND branch = :b "
                            "AND state = 'open' LIMIT 1"),
                        {"p": project_id, "b": work_branch}).first())
            except Exception:  # noqa: BLE001 — unknown: keep checkpointing, as before
                _log_caught(logger)
                _up_for_merge[0] = False
        return bool(_up_for_merge[0])

    def _checkpoint(label: str) -> int:
        """Push whatever the sandbox holds to the work branch. Best-effort, never fatal.

        WHY THIS EXISTS. On the micro-VM substrate each stage commits its files (_commit_stage
        above). On the LOCAL substrate nothing was pushed until the PR was opened, so the whole
        run lived in an ephemeral temp dir: a provider spend-limit, a timeout, or a crash threw
        away every completed stage. Measured: four runs died on "You've hit your monthly spend
        limit" with no branch and no recorded files, and a retry then re-ran write_tests and
        implement from nothing. `write_tests` alone is 16-26 turns and $1.45-$3.01.

        Checkpointing after each stage means a failure costs the CURRENT stage, never the run.
        """
        if use_microvm:
            return 0  # that path already commits per stage
        if _ws_snapshot[0] is not None:
            # BOSSAPP-826: alongside the push, the remote sandbox's uncommitted tree and
            # dependency dirs go to the object store (before the push hold: a held push still
            # snapshots). Best-effort — never raises, never fails the run.
            from . import workspace_snapshots as _ws_snapshots

            _ws_snapshots.capture_best_effort(_ws_snapshot[0], sandbox, label)
        if _validation_build[0] and _branch_up_for_merge():
            # A CHANGE UP FOR MERGE GETS NO MID-BUILD COMMITS (its head and packet would move
            # to a half-built tree). The build's one commit lands at the end.
            return 0
        if _push_held(f"checkpoint:{label}"):
            return 0
        try:
            files = sandbox.diff()
            gone = _sandbox_deleted()
        except Exception:  # noqa: BLE001 — a dead sandbox must not mask the real failure
            _log_caught(logger)
            return 0
        _note_left_out(sandbox)
        if not files and not gone:
            return 0
        _guard_write_boundary(
            f"checkpoint:{label}",
            [fc.path for fc in (files or [])] + [str(p) for p in (gone or [])],
        )
        try:
            sf.github.ensure_branch(work_branch, base_branch)  # deletions too (with_deletions)
            commit_change(sf.github, work_branch, with_deletions(files, gone),
                          f"governed: checkpoint after {label} — {title[:50]}")
            for fc in files:
                accumulated[fc.path] = fc.content
            with _transaction(engine) as c:
                c.execute(sql(
                    "UPDATE code_task_runs SET finalize_ctx=COALESCE(finalize_ctx,'{}'::jsonb) "
                    "|| jsonb_build_object('work_branch', CAST(:b AS text), "
                    "'checkpointed_after', CAST(:s AS text)), updated_at=now() WHERE id=:id"),
                    {"b": work_branch, "s": label, "id": run_id})
                emit_event(c, project_id, "code_task.work_checkpointed", "boss",
                           "code_task_run", run_id,
                           {"after": label, "files": len(files), "branch": work_branch,
                            **({"deleted": gone[:40]} if gone else {})})
            return len(files) + len(gone)
        except Exception as exc:  # noqa: BLE001 — losing a checkpoint must not fail the run
            _log_caught(logger)
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.checkpoint_failed", "boss",
                           "code_task_run", run_id,
                           {"after": label, "error": f"{type(exc).__name__}: {exc}"[:200]})
            return 0

    def _finish_vms(success: bool) -> None:
        """Hold successful stage VMs for a bounded rootfs-preview window; retain failed
        VMs for inspection. The sandbox service owns TTL reaping in both cases."""
        if use_microvm and mv and success:
            for sid in guest_vm_ids:
                mv.hold(sid, ttl_seconds=7200, reason="governed build available for preview")

    def _honour_budget_stop(exc):
        # A cap was reached: stop like a Stop (work kept, money so far settled), but the build
        # ends blocked as `budget_denied` — Budget refused, in the cap's words — not cancelled.
        _finish_vms(success=False)
        _save_workspace("budget_stopped")
        try:
            _checkpoint("budget_stopped")
        except Exception:  # noqa: BLE001
            _log_caught(logger)
        return stop_build_for_budget(engine, budget, run_id=run_id, project_id=project_id,
                                     reservation_id=reservation_id, message=str(exc))

    def _honour_cancel(exc):
        if isinstance(exc, BuildBudgetStopped):
            return _honour_budget_stop(exc)
        # Operator intent, not a failure: stop, keep the work on the branch, release budget.
        _finish_vms(success=False)
        _save_workspace("cancelled")
        try:
            _checkpoint("cancelled")
        except Exception:  # noqa: BLE001
            _log_caught(logger)
            pass
        with _transaction(engine) as c:
            _release(budget, c, project_id, reservation_id, "cancelled by operator", run_id=run_id)
            emit_event(c, project_id, "code_task.cancel_honoured", "boss", "code_task_run",
                       run_id, {"detail": str(exc)[:200]})
        try:
            # The stop that was only a request becomes the run's status, now that nothing of
            # this executor holds the row.
            from .code_task_service import honour_stop_request
            with _transaction(engine) as c:
                honour_stop_request(c, run_id)
        except Exception:  # noqa: BLE001 — the executor has stopped either way
            _log_caught(logger)
            pass
        return {"status": "cancelled", "done": True, "reason": str(exc)}

    sandbox = None
    review_sandbox = None
    command_container = None  # BOSS-410, only when the docker command runtime is selected
    cost = 0
    # IDENTITY (docs/product/IDENTITY.md §7.9-§7.10), the same rule as the ungoverned path: with
    # the egress proxy on and a verified principal + grant on this build, every clone (the work
    # sandbox, the review clone, each guest stage) goes through boss-egress and holds NO GitHub
    # token. A refused authority fails the build; it never falls back to the shared token.
    from boss_engine.identity import runs as identity_runs

    from . import local_repo as _local_repo

    _local_code = _local_repo.is_local_owner(owner)
    try:
        # A LOCAL REPOSITORY (BOSSAPP-918) is on this machine: nothing outside is reached, so
        # there is no GitHub authority to delegate and no egress to route through.
        if not _local_code:
            identity_run = identity_runs.start_code_task_run(
                engine, task_run_id=run_id, project_id=project_id, owner=owner, repo=repo,
                role_key=identity_runs.code_task_builder(spec, fctx), job_id=job_id)
    except Exception as exc:  # noqa: BLE001 — refused authority fails the build, never widens
        _log_caught(logger)
        raise _authority_refused(engine, budget, project_id, reservation_id, run_id, exc) from exc
    egress_access = identity_run[1] if identity_run is not None else None
    if _local_code:
        token = ""
        if use_microvm:
            raise RuntimeError(
                "This project's code is local, and a micro-VM stage cannot reach a repository on "
                "this machine. Build it on the local sandbox (Project settings › Sandbox), or "
                "publish it to GitHub first.")
        # The sandbox clones the bare repository over file:// — the same provision call, the
        # clone URL is the only difference.
        egress_access = SimpleNamespace(
            clone_url=_local_repo.file_url(_local_repo.bare_path(owner, repo, settings)),
            git_config=[], own_git=None)
    if identity_run is not None:
        token = ""
        guest_egress["spec"] = {"clone_url": egress_access.clone_url,
                                "git_config": [list(kv) for kv in egress_access.git_config
                                               if kv[0] != "credential.helper"],
                                "credential": identity_run[0].egress_credential}
    try:
        # THE LAST GUARD BEFORE ANYTHING IS SPENT (services.stacks): a build that asks for a
        # stack BOSS cannot build — Go, or Java on an install without the toolchain — is refused
        # here, in words, before a sandbox, an agent or a model call. Start, the panel's prompt
        # and the architecture approval are the earlier, cheaper places this is caught.
        #
        # AN EXISTING REPOSITORY DECIDES ITS OWN STACK. The brief's words are only a request when
        # there is no code yet: a change to BOSS's own (Python) repository whose brief describes a
        # bank's Java codebase was refused "needs Java" three times (KG P7d, 2026-10-31). When the
        # brief names a stack this install cannot build, the repository is cloned (no model, no
        # agent) and judged by the languages it actually uses; an empty one keeps the refusal.
        _brief_refused = not _stack_ctx["verdict"].ok
        _start_profile.mark("sandbox_acquire", run_id)
        sandbox = provider.acquire(task_id=run_id, tenant_id=project_id)
        with _transaction(engine) as c:
            _phase(c, "provisioning")
        if _outage is not None and not use_microvm:
            # THE MIRROR IS FETCHED AT BUILD START (all branches and tags), so an outage later in
            # the build — or one that already began — has this repository to build on.
            _murl, _menv = _gho.access_for(egress_access, owner, repo, token,
                                           web_base=clone_web_base)
            _mirror = _gho.refresh_mirror(settings, owner, repo, url=_murl, env=_menv)
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.github_mirror", "boss", "code_task_run",
                           run_id, {"ok": _mirror["ok"],
                                    **({} if _mirror["ok"] else {"error": _mirror["error"][-200:]})})
        try:
            sandbox.provision(owner, repo, base_branch=base_branch,
                              work_branch=work_branch, token=token, egress=egress_access,
                              web_base=clone_web_base)
        except Exception as _clone_error:  # noqa: BLE001 — re-raised unless GitHub is down
            if (_outage is None or use_microvm or not _gho.is_outage(_clone_error)
                    or not _gho.mirror_ready(owner, repo, settings)):
                raise
            _outage.go_offline(f"clone: {_clone_error}")
            try:
                sandbox.teardown()
            except Exception:  # noqa: BLE001
                _log_caught(logger)
            from . import local_repo as _lr

            sandbox = provider.acquire(task_id=run_id, tenant_id=project_id)
            sandbox.provision(owner, repo, base_branch=base_branch, work_branch=work_branch,
                              token="", web_base="",   # the local mirror: no GitHub host
                              egress=SimpleNamespace(
                                  clone_url=_lr.file_url(_lr.mirror_path(owner, repo, settings)),
                                  git_config=[], own_git=None))
        # BOSSAPP-826: a REMOTE sandbox (only with BOSS_WORKSPACE_SNAPSHOTS=remote) gets this
        # lineage's latest workspace snapshot back — or the dependency seed matching its
        # lockfiles — before any stage runs, and arms the stage-end snapshot in _checkpoint.
        # Off / local sandbox: enabled_for reads settings and returns False; nothing else runs.
        from . import workspace_snapshots as _ws_snapshots

        if not use_microvm and _ws_snapshots.enabled_for(settings, provider, sandbox):
            _ws_snapshot[0] = _ws_snapshots.context_for(
                engine, settings, run_id=run_id, root_run_id=root_run, project_id=project_id,
                owner=owner, repo=repo)
            _ws_snapshots.restore_best_effort(_ws_snapshot[0], sandbox, is_repair=_is_repair)
        if _brief_refused:
            _repo_verdict = repository_stack_verdict(getattr(sandbox, "path", None))
            if _repo_verdict is None or not _repo_verdict.ok:
                raise StackUnsupportedError(
                    (_repo_verdict.message if _repo_verdict is not None
                     else _stack_ctx["verdict"].message))
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.stack_from_repository", "boss",
                           "code_task_run", run_id,
                           {"brief_said": _stack_ctx["verdict"].message[:300],
                            "repository_ok": True})
        root = sandbox.path
        _start_profile.mark("workspace_ready", run_id)
        submitted_paths = []
        document_route = None
        reviewed_document_head = None
        if fctx.get("local_review_of_push") and _is_local_owner(owner):
            from . import local_repo, local_review, pushed_review

            with _transaction(engine) as c:
                change = local_review.change_by_id(c, str(fctx.get("local_change_set_id") or ""))
            if (not change or change["project_id"] != project_id
                    or change["repository"] != f"{owner}/{repo}" or change["state"] != "open"
                    or change["branch"] != work_branch
                    or change["head_sha"] != getattr(sandbox, "base_sha", None)):
                raise RuntimeError("The pushed change or its head has moved. Request a review of its current head.")
            repo_base_branch = change["base_branch"]
            submitted = pushed_review.inspect(local_repo.bare_path(owner, repo, settings),
                                              change["base_sha"], change["head_sha"])
            submitted_paths = submitted.paths
            if submitted.documents_only and not use_microvm:
                reviewed_document_head = change["head_sha"]
                _recheck = True
                # Check the full submitted range, including intermediate commits in a shallow
                # worktree. The bare repository is BOSS's and both revisions are stored SHAs.
                from .sandbox import CommandResult
                check_args = ["diff", "--check", "--no-ext-diff",
                              f"{change['base_sha']}...{change['head_sha']}", "--"]
                started_check = time.monotonic()
                check_ok, message = pushed_review.check_documents(
                    local_repo.bare_path(owner, repo, settings), change["base_sha"],
                    change["head_sha"])
                _document_check = CommandResult(command="git diff --check", argv=["git", *check_args],
                    exit_code=0 if check_ok else 1, duration_ms=int((time.monotonic()-started_check)*1000),
                    timed_out=False, stdout=message if check_ok else "", stderr="" if check_ok else message)

                def _documents_revoked(head=change["head_sha"]):
                    # THE CHECKOUT MOVED OFF THE REVIEWED DOCUMENTS (anything written, added,
                    # ignored or hidden from git during the run): the classification no longer
                    # describes the tree.
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.pushed_documents_review_revoked",
                                   "boss", "code_task_run", run_id, {"head": head})

                document_route = pushed_review.DocumentRoute(
                    root, change["head_sha"], _document_check, on_revoked=_documents_revoked)
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.pushed_documents_review", "boss",
                               "code_task_run", run_id, {"head": change["head_sha"],
                               "files": len(submitted_paths)})
        # NEVER BUILD A SECOND APP FROM SCRATCH (AR-54, build_checkout): a checkout with no app
        # files in a repository BOSS already built an app in (a workflow's build step that
        # carried no base branch cloned the README-only mainline) fails here with the branches
        # that hold it, before any model call.
        if not use_microvm and not _is_repair and not submitted_paths and not fctx.get("seed_workspace_from"):
            from . import app_scope as _which_app
            from . import build_checkout as _build_checkout

            _way_on: dict = {}
            with _transaction(engine) as c:
                # THIS APP'S builds (app_scope): a declared new app is never stopped by
                # another app's unmerged branch (ENT-FEAT-01).
                _no_app = _build_checkout.problem(
                    c, root, owner=owner, repo=repo, run_id=run_id, root_run=root_run,
                    base_branch=str(base_branch or ""),
                    app_id=str(fctx.get("app_id") or ""),
                    new_app=_which_app.declared_new_app(fctx),
                    branch_exists=getattr(sf.github, "branch_exists", None), into=_way_on)
            if _no_app:
                with _transaction(engine) as c:
                    _release(budget, c, project_id, reservation_id, "no app in the checkout",
                             run_id=run_id)
                    emit_event(c, project_id, "code_task.wrong_tree", "boss",
                               "code_task_run", run_id,
                               {"branch": base_branch, "why": _no_app, **_way_on})
                    # THE WAY ON, STRUCTURED (build_checkout.merge_card): the merge card to
                    # approve, for the console, the API and any script reading the run.
                    if _way_on:
                        c.execute(sql(
                            "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, "
                            "'{}'::jsonb) || jsonb_build_object('waits_on_merge', "
                            "CAST(:w AS jsonb)) WHERE id = :r"),
                            {"w": json.dumps(_way_on), "r": run_id})
                    return _fail(c, run_id, project_id, _no_app, failure_class="infra",
                                 reason_code="app_missing")
        # BOSS-410: with the docker command runtime selected, agent-authored commands run in
        # a network-less container with the workspace bind-mounted, rather than as a
        # subprocess in the control plane's own container. One container per task. A failure
        # to start is loud — never a silent downgrade to the weaker path.
        if str(getattr(settings, "sandbox_command_runtime", "subprocess")).lower() == "docker":
            from .container_runner import ContainerCommandRunner

            command_container = ContainerCommandRunner(root, settings, task_id=run_id)
            command_container.start()
            logger.info("code_task.command_container run=%s id=%s", run_id,
                        (command_container.container_id or "")[:12])
        # BOSS-415: a bake-off task may ship the codebase it starts from, so a brownfield
        # task ("find where this lives among many files") is deterministic instead of
        # depending on what earlier runs left behind. Normal runs carry no fixture.
        _fixture = bakeoff_fixture_for_run(run.get("finalize_ctx"))
        if _fixture:
            _staged = stage_bakeoff_fixture(root, _fixture)
            logger.info("code_task.fixture_staged run=%s files=%s", run_id, len(_staged))
        # THE REPO'S OWN DECLARATION, READ FROM THE CLONE. The target above was resolved before
        # there was a checkout, so it could only guess from the task text. A monorepo that ships
        # boss.verify.yaml (BOSS itself does) declares its suites; a pytest project gets pytest,
        # not a unittest discover that collects nothing. Explicit test_commands still win.
        # PINNED HERE, BEFORE ANY AGENT RUNS: every later verify plans from this copy, never
        # from the tree the implementer edits (see verification_target.PinnedVerifyManifest).
        _pinned_manifest = verification_target.pin_verify_manifest(root)
        # THE APP'S IDENTITY for every gate planner (app_root.app_dir): the named app (_app_id,
        # else the brief's folder, resolved inside resolve_gate_plan), this run's changed paths,
        # and the files the app's lineage wrote before. A repair whose own diff is two files
        # still plans in the lineage's app folder, never at a shared repository root.
        # THE APP'S OWN RECORD FIRST (app_root.recorded_app_dir: its code component, else the
        # folder an earlier run of the app recorded), then every file the app ever wrote
        # (app_root.identity_paths: the lineage and every run of the same app). One attempt's
        # diff is never the app's identity: crun_cd48617a was seeded with the root package.json
        # an earlier retry rewrote, and planned the shared root as "the app".
        _lineage_paths: list[str] = []
        _recorded_app: Optional[str] = None
        try:
            from . import app_map as _app_map_mod, app_root as _app_root

            _lineage_paths[:] = [str(p) for p in (_app_root.identity_paths(engine, run) or [])]
            with _transaction(engine) as _c:
                # Seed or load the canonical App Map record (BOSSAPP-555) and keep it on this run.
                _seeded_map = _app_map_mod.seed_app_map(
                    root, db=_c, project_id=project_id, run=run, spec=spec, finalize_ctx=fctx,
                    lineage=_lineage_paths, actor="boss", persist=True,
                )
                if _seeded_map.entry is not None:
                    _app_map_entry[0] = _seeded_map.entry
                # The record only where THIS tree bears it out (app_root.home_on_tree): a stale
                # `schema/` record never outranks the Go module at the root (BOSSAPP-1323).
                _recorded_app = _app_root.home_on_tree(root, _app_root.recorded_app_dir(_c, run))
        except Exception:  # noqa: BLE001 — the named app and the change list still decide
            _log_caught(logger)
        from . import app_root as _app_root_mod

        _gate_plan0 = verification_target.resolve_gate_plan(
            spec, title, root, app_id=_app_id, pinned=_pinned_manifest, layout=_stack_layout,
            lineage=_lineage_paths, recorded=_recorded_app,
            finalize_ctx=fctx, app_map=_app_map_entry[0])
        # RECORD THE APP'S FOLDER once BOSS knows it, so every later attempt of this app reads it
        # (app_root.recorded_app_dir) instead of re-deriving it from its own diff.
        try:
            from . import app_root as _app_root

            _known = _app_root.resolve(root, app_id=_app_id or _app_scope, recorded=_recorded_app,
                                       lineage=_lineage_paths)
            if _known.path is not None:
                # The root too ("."): it supersedes a stale subfolder record of the lineage.
                with _transaction(engine) as _c:
                    _app_root.remember_app_dir(
                        _c, run_id, (_known.path.relative_to(root).as_posix()
                                     if _known.path != Path(root) else "."))
        except Exception:  # noqa: BLE001 — recording is a convenience; the plan above stands
            _log_caught(logger)
        # THE APP EVERY WRITING TURN STAYS IN (ENT-REC-51): named or the brief's folder, else
        # the folder this lineage recorded (a follow-up's brief is findings, never a folder).
        _write_scope[0] = _scope_for_writing(
            engine, run_id, project_id, root, spec, fctx, run, _app_id,
            _app_root_mod.clean_rel(_app_id or _app_scope)
            or _app_root_mod.clean_rel(_recorded_app), _write_exempt)
        # THE APPROVED PLAN'S PACKAGES ARE THIS CHANGE'S (build_coverage, G20): building
        # `apps/web` that the plan lists is never "another app's files".
        for _pc in fctx.get(_build_coverage.KEY) or ():
            if isinstance(_pc, str) and _pc and _pc not in _write_exempt:
                _write_exempt.append(_pc)
        # CONTINUE FROM THE FAILED ATTEMPT'S WORKSPACE (saved_workspace_files). Seeded after the
        # verify manifest is pinned, exactly as the parent's agents wrote after it. A seeded run
        # skips the design chain, write_tests and the first implement: its first pass is the
        # repair, fed the parent's failing gates, verify output and the operator's note.
        _seeded = 0
        _seeded_paths: list[str] = []
        #: The parent's workspace text as seeded ({path: text}): what a repair's reviewers are
        #: shown a diff against, when it is exactly the text the parent's seat reviewed.
        _seed_baseline: dict[str, str] = {}
        _seed_from = str(fctx.get("seed_workspace_from") or "").strip()
        if _seed_from:
            def _load(rid: str) -> Optional[dict]:
                with _transaction(engine) as c:
                    return load_code_task_run(c, rid)
            from .build_files import BuildFilesUnavailable as _FilesUnavailable

            try:
                _seed_files = layered_workspace_files(_load, _load(_seed_from))
            except _FilesUnavailable as _exc:
                # The work to continue from is SEALED and its key did not answer: stop here, say
                # so, and leave it for a retry — never continue from nothing (design §12).
                _why = (f"The saved work this attempt continues from is sealed at rest and could not "
                        f"be opened ({_exc.code}). Retry once the run data key service answers.")
                with _transaction(engine) as c:
                    _release(budget, c, project_id, reservation_id, "build files unavailable", run_id=run_id)
                    emit_event(c, project_id, "code_task.build_files_unavailable", "boss",
                               "code_task_run", run_id, {"reason": _exc.code, "from_run": _seed_from})
                    return _fail(c, run_id, project_id, _why, failure_class="infra",
                                 reason_code="build_files_unavailable")
            if use_microvm:
                _seed_files = []  # each guest stage clones the branch; nothing to seed into
            _seeded = seed_workspace(root, _seed_files) if _seed_files else 0
            _seeded_paths[:] = [str(f["path"]) for f in _seed_files if _seeded]
            _seed_baseline.update({str(f["path"]): f["content"] for f in _seed_files
                                   if isinstance(f.get("content"), str)})
            with _transaction(engine) as c:
                emit_event(c, project_id,
                           "code_task.workspace_seeded" if _seeded
                           else "code_task.workspace_seed_missing", "boss", "code_task_run",
                           run_id, {"from_run": _seed_from, "files": _seeded,
                                    **({} if _seeded else {
                                        "why": "no saved workspace to continue from (micro-VM "
                                               "substrate, or the attempt saved none) — this "
                                               "attempt runs the full pipeline"})})
            if _seeded:
                _impl_ran[0] = True
                # The seeded files are this lineage's app: plan from them, as every later
                # verify will (_changed_paths), not from the base branch alone.
                _gate_plan0 = verification_target.resolve_gate_plan(
                    spec, title, root, app_id=_app_id, changed=list(_seeded_paths),
                    pinned=_pinned_manifest, layout=_stack_layout, lineage=_lineage_paths, recorded=_recorded_app,
                    finalize_ctx=fctx)
        # A CONTINUATION STARTS FROM ITS CHANGE (workspace_missing_the_change): a follow-up,
        # repair or fix round cloned from the branch holding its change (or seeded with it) must
        # find that change's files in its tree — and inside the app folder it will verify — or
        # it stops here, before any model call, in words (BOSSAPP-1307).
        if (not use_microvm and _is_repair and _release_target is None
                and (base_branch == work_branch or _seeded)):
            _expected_change: list[str] = []
            try:
                def _load_prev_change(rid: str) -> Optional[dict]:
                    with _transaction(engine) as c:
                        return load_code_task_run(c, rid)
                _expected_change = (previous_attempt_paths(_load_prev_change, fctx)
                                    + list(_lineage_paths))
            except Exception:  # noqa: BLE001 — no record of the change: nothing to compare
                _log_caught(logger)
            _plan_dir = getattr(_gate_plan0, "cwd", None)
            _verify_scope = None
            try:
                if _plan_dir is not None:
                    _rel_scope = Path(_plan_dir).resolve().relative_to(Path(root).resolve())
                    _verify_scope = _app_root_mod.clean_rel(_rel_scope.as_posix())
            except ValueError:
                _verify_scope = None
            _missing = workspace_missing_the_change(
                _expected_change, Path(root),
                scope=_verify_scope,
                branch=str(base_branch or ""))
            if _missing:
                with _transaction(engine) as c:
                    _release(budget, c, project_id, reservation_id,
                             "workspace without the change", run_id=run_id)
                    emit_event(c, project_id, "code_task.workspace_missing_the_change", "boss",
                               "code_task_run", run_id,
                               {"parent_run_id": fctx.get("parent_run_id"),
                                "branch": base_branch, "app_scope": _verify_scope or _app_scope,
                                "recorded_app_dir": _recorded_app,
                                "expected": len(_expected_change)})
                    return _fail(c, run_id, project_id, _missing, failure_class="infra",
                                 reason_code="workspace_missing_the_change")
        # A GATE ONLY A PERSON CAN UNBLOCK stops the build before any service, agent or repair
        # round is paid for (the toolchain it needs is off on this install) — WHEN BOSS KNOWS
        # THE APP'S FOLDER (named, recorded, or the seeded attempt's files). Otherwise this plan
        # was made at the repository root with no change to place it: a Go-root repo whose
        # task builds the Node app in web/ would be stopped for Go it never uses. Every verify
        # re-plans with the run's changed files and stops there (_halt_if_needs_person).
        if (_app_root_mod.clean_rel(_app_id or _app_scope) or _recorded_app or _seeded):
            stop_if_the_gate_needs_a_person(_gate_plan0)
        # BUILD SERVICES (build_services): the run's own throwaway Postgres when the repo
        # declares `services: [postgres]` or the project's setting asks for it. Provisioned
        # before any agent, so the agents and every verify command see DATABASE_URL; a run that
        # asked and cannot have it fails here, saying why — its tests never run without it.
        _services_lease = _provision_build_services(
            engine, settings, run_id, project_id, _pinned_manifest, use_microvm=use_microvm,
            spec=spec, title=title, root=root, decided=_build_database)
        if _services_lease is not None:
            from .build_services import brief as _services_brief

            instructions = f"{instructions}\n\n{_services_brief(_services_lease)}"
        # RUNTIME SERVICES (runtime_services, BOSSAPP-856): the app's declared services (an API
        # beside its worker), provisioned and started under this build's ownership so agents can
        # run the app and test against it mid-build. None when the repo declares no `runtime:`.
        from . import runtime_services as _runtime_services

        _runtime = _runtime_services.start_for_run(
            engine, run_id, project_id, getattr(_pinned_manifest, "manifest", None), root,
            use_microvm=use_microvm)
        if _runtime is not None:
            instructions = f"{instructions}\n\n{_runtime.brief()}"
        # Commands can run in the checkout now: its services are up (start_profile).
        _start_profile.mark("sandbox_ready", run_id)
        # THE RISK TIER, decided while the workspace was prepared (risk_decision).
        risk_tier = _risk.tier()
        stage_router.risk_tier = risk_tier
        _start_profile.mark("risk_tier_ready", run_id)
        # INPUT FIDELITY (input_fidelity): a build that remediates an input file is held to a
        # minimal, evidenced edit of THAT file. The contract and its base snapshot (the input,
        # the output as it stood, the answer files) are taken here, before any agent runs; every
        # stage is told which files are answers it must not read; the implement loop checks.
        _remediation = None
        _inherited: Optional[dict] = None
        if not use_microvm:
            try:
                def _base_file(path: str, _gh=sf.github, _ref=repo_base_branch):
                    # The validator and ruleset are TRUSTED from the PR's base branch, never the
                    # branch this build writes (input_fidelity.contract).
                    try:
                        return _gh.read_text_file(_ref, path) if _ref else None
                    except Exception:  # noqa: BLE001 — unreadable base: no repo declaration
                        return None

                # THE PERSON'S BRIEF ONLY: never the knowledge block of past lessons that
                # learning_context put in front of it (a lesson's backticked command became
                # this run's validator — crun_46ecf61f, evt_3ff2f211).
                # EVERY BUILD ON A CHANGE WITH A VALIDATION CONTRACT is held to it: a repair, a
                # follow-up, a review-fix run or a retry that declares none inherits the first
                # build's (input_fidelity.lineage_contract) — never a contract inferred from its
                # brief, whose "input" would be the partly fixed file on the branch.
                _spec_c = spec
                if not (isinstance(spec, dict) and isinstance(spec.get("remediate"), dict)):
                    try:
                        with engine.connect() as c:
                            _inherited = _input_fidelity.lineage_contract(
                                c, project_id, run_id, root_run, work_branch)
                    except Exception:  # noqa: BLE001 — unknown lineage: the build's own spec
                        _log_caught(logger)
                        _inherited = None
                    if _inherited:
                        _spec_c = {**spec, "remediate": _inherited["remediate"]}
                _remediation = _input_fidelity.contract(_spec_c, _person_brief, root,
                                                        trusted=_base_file)
                if _remediation and _inherited:
                    _remediation["inherited_from"] = _inherited["run_id"]
                    _first = _inherited.get("state") or {}
                    _ref = _first.get("original_commit") or _first.get("input_ref")
                    if _ref and _remediation.get("in_place"):
                        _remediation["input_ref"] = str(_ref)
            except Exception:  # noqa: BLE001 — an unreadable contract is no contract, said
                _log_caught(logger)
        # THE PROJECT'S CHECKERS GET THEIR DEPENDENCIES FIRST (toolchain_prefetch, laptop chain
        # 2026-12-01: `go run ./cmd/gwlint` could not download gopkg.in/yaml.v3 in the sandbox
        # and a correct file was rejected). BOSS fetches them as itself, hardened, before the
        # fixer, the validator, the agents, the suite or the review panel run anything.
        from . import toolchain_prefetch as _prefetch
        if sandbox is not None and root is not None and _prefetch.wanted(root, _remediation):
            _prefetched = _prefetch.for_build(sandbox, root, settings)
            if _prefetched:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.dependencies_prefetched", "boss",
                               "code_task_run", run_id, {"notes": _prefetched[:10]})
        if _remediation:
            _validation_build[0] = True
            _remediation["_project_id"] = project_id
            # THE ORIGINAL FILE FIRST: the input's bytes land on the target path as the change's
            # first commit, so its history reads original → fixed. Never on a change already up
            # for merge (its head must not move mid-build) nor through a held push. ONE
            # implementation (input_fidelity.commit_original) for a separate target and for a
            # run that STARTED FROM A FILE (start_from_file, fixed in place at its target).
            if not _branch_up_for_merge() and not _push_held("original_file"):
                _input_fidelity.commit_original(sf.github, work_branch, base_branch, _remediation)
            if _remediation.get("in_place"):
                # The tree the agents work in starts from the original too (only while the
                # target still holds the base's version: a follow-up keeps its fixes).
                _input_fidelity.place_original(
                    root, _remediation, _base_file(str(_remediation["output"])))
                if _remediation.get("original_commit"):
                    _remediation["input_ref"] = str(_remediation["original_commit"])
                elif _remediation.get("input_ref"):
                    pass  # inherited: the change's first commit, read by every later build
                elif _remediation.get("from") == "repo" and repo_base_branch \
                        and _remediation.get("original_path") == _remediation.get("output"):
                    _remediation["input_ref"] = str(repo_base_branch)
            # THE MECHANICAL FIXER FIRST (gwlint --fix): the target starts as its output, so its
            # lines are the build's `auto` fixes and the agent hand-edits only what it left.
            _seed_cmd = _input_fidelity.seed_auto_fix(
                root, _remediation,
                (lambda cmd: sandbox.run(cmd, timeout=180)) if sandbox is not None else None)
            if _seed_cmd:
                _remediation["_auto_seeded_cmd"] = _seed_cmd
            # WHAT THE AGENT STARTS FROM (enforce_autofix judges only its own changes since).
            try:
                _remediation["_start_text"] = (root / str(_remediation["output"])).read_text()
            except OSError:
                _remediation["_start_text"] = None
            instructions = f"{instructions}{_input_fidelity.brief(_remediation)}"
            with _transaction(engine) as c:
                c.execute(sql(
                    "UPDATE code_task_runs SET state=jsonb_set(COALESCE(state,'{}'::jsonb), "
                    "'{remediation}', CAST(:r AS JSONB)), updated_at=now() WHERE id=:id"),
                    {"r": json.dumps(_input_fidelity.public(_remediation)), "id": run_id})
                emit_event(c, project_id, "code_task.remediation_contract", "boss",
                           "code_task_run", run_id, _input_fidelity.public(_remediation))
            # EVERY COMMIT THIS BUILD MAKES (stage commits, checkpoints, the partial or final PR,
            # a follow-up's or a repair's) is held to the ruleset's autofix policy: a `human` /
            # `never` rule's lines never reach the branch changed (dry run 4: the final commit
            # deleted the admin route a person must remove).
            _guard_holder = software_factory_commit_guard()
            if _guard_holder is not None:
                _guard_holder["guard"] = _autofix_commit_guard(
                    engine, run_id, project_id, root, sandbox, work_branch, _remediation)
        _fidelity: Optional[dict] = None
        _validation: Optional[dict] = None
        _repo_checks: list = []     # input_fidelity.repo_checks, after the implement loop
        # A CONFIG-ONLY CHANGE TAKES THE LEAN PATH (remediation_guards.config_only): validate,
        # fix the file, the validator passes. No write-tests or check-tests stage, no new-tests
        # gate, no consistency seat — the validator's gate (input fidelity) decides. Re-decided
        # on the real diff at the gates: a build that wrote code is held to every gate.
        from . import remediation_guards as _co_guards
        _config_only = bool(_remediation) and _co_guards.config_only(_remediation, root=root)
        if _config_only:
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.config_only_lane", "boss", "code_task_run",
                           run_id, {"file": str(_remediation.get("output") or ""),
                                    "skipped": list(_co_guards.CONFIG_ONLY_SKIPS),
                                    "why": _co_guards.CONFIG_ONLY_WHY})
        def _microvm_verify_commands(plan, base_root: Path) -> list[str]:
            if getattr(plan, "runs_steps", False) and getattr(plan, "steps", None):
                step_dirs = set()
                for _cmd, step_dir in plan.steps:
                    try:
                        rel = Path(step_dir).relative_to(base_root).as_posix()
                    except ValueError:
                        rel = ""
                    step_dirs.add("" if rel in ("", ".") else rel)
                if len(step_dirs) > 1:
                    import shlex

                    scoped: list[str] = []
                    for cmd, step_dir in plan.steps:
                        try:
                            rel = Path(step_dir).relative_to(base_root).as_posix()
                        except ValueError:
                            rel = ""
                        if rel and rel != ".":
                            scoped.append(f"cd {shlex.quote(rel)} && {cmd}")
                        else:
                            scoped.append(cmd)
                    return scoped
            return list(plan.commands)

        if _gate_plan0.source != "task":
            verify_commands = (
                _microvm_verify_commands(_gate_plan0, Path(root))
                if use_microvm else list(_gate_plan0.commands)
            )
            test_cmd = ((verification_target.manifest_display(root, _pinned_manifest)
                         if _gate_plan0.from_manifest else _gate_plan0.description
                         if _gate_plan0.runs_steps else " && ".join(verify_commands))
                        or test_cmd)
        if _stack_layout is not None and _gate_plan0.source in ("stack", "stack_missing"):
            # What the prompts say BOSS runs: each service's own steps, then the e2e against the
            # started backend — not the "missing services" sentence a still-empty tree gets.
            test_cmd = (_gate_plan0.description if _gate_plan0.source == "stack" else
                        f"each service's install, build and unit tests in its own directory, "
                        f"then the backend started from {_stack_layout.backend_dir}/"
                        f"boss.preview.command and `npm run test:e2e` in "
                        f"{_stack_layout.frontend_dir}/ against it")
        # THE REPO'S boss.verify.yaml IS THE AUTHORITY when it declares one: never the greenfield
        # web contract nor the default npm command at the root (crun_de5f077a, a BOSS change,
        # was gated on a root package.json "missing vite").
        _manifest_governs = verification_target.manifest_governs(spec, _pinned_manifest, _app_id)
        if _manifest_governs and not _gate_plan0.from_manifest:
            test_cmd = verification_target.manifest_display(root, _pinned_manifest) or test_cmd
        _web_verify = (
            verification_target.detect_kind(spec, title) == "web"
            or str(test_cmd or "").startswith("npm ")
            or bool(_app_id)
        ) and not _gate_plan0.runs_steps and _stack_layout is None and not _manifest_governs
        last_verify_cwd = None
        last_verify_output = ""
        # The command(s) the LAST verify really ran (the plan resolved on the tree as it then
        # stood), recorded instead of the plan made on the still-empty tree (AR-54).
        last_verify_command = ""

        def _changed_paths() -> list[str]:
            """Every path this run has changed: what is checkpointed plus the live tree."""
            paths = set(accumulated).union(submitted_paths)
            # A REPAIR SEEDED FROM A SAVED WORKSPACE: the seeded files are this lineage's work
            # against the base branch, even when the live diff reports nothing (crun_cc365333
            # planned its tests at the repository root: changed was empty, so the app folder
            # was never found and npm ran on another app's package.json).
            paths.update(_seeded_paths)
            if not use_microvm:
                try:
                    paths.update(sandbox.diff_summary().paths)
                except Exception:  # noqa: BLE001 — scope falls back to the whole suite
                    _log_caught(logger)
                    pass
            return sorted(paths)

        def _gate_app_dir(changed=None) -> Path:
            """THE APP'S DIRECTORY for a gate that runs before (or without) a recorded verify
            directory — the template gates, the web package check. The same identity every
            plan uses (app_root.app_dir): the stored App Map, the named app, this run's paths,
            the lineage's files. Never the shared repository root for an app in a subfolder."""
            from . import app_root

            # None = BOSS cannot place the app in a shared repository: the gate plan already
            # carries that refusal (source "app_unknown") and blocks the build with it, so a
            # template gate here only needs a directory to report against, never to test.
            return app_root.gate_dir(root, app_id=_app_id or _app_scope,
                                     changed=sorted(set(list(changed or []) + _changed_paths())),
                                     lineage=_lineage_paths, recorded=_recorded_app,
                                     app_map=_app_map_entry[0]) or Path(root)

        def _review_change_now() -> review_input.ChangeUnderReview:
            """THE change every reviewer seat judges (review_input.build): the live diff, plus
            every path this lineage changed that the live diff does not carry (a seeded file
            nobody touched again), read from the tree. Never the working tree against HEAD."""
            live = (dict(accumulated) if use_microvm
                    else {fc.path: fc.content for fc in sandbox.diff()})
            reader = None
            if not use_microvm:
                files_reader = getattr(sandbox, "_repo_files", None)

                def reader(p: str):
                    if files_reader is not None:
                        return files_reader.read_text(p, errors="strict")
                    target = root / p
                    return target.read_text(errors="strict") if target.is_file() else None
            return review_input.build(live, _changed_paths(), read=reader,
                                      keep=workspace_keepable)

        def _change_block_with_integrity(change: review_input.ChangeUnderReview) -> str:
            """L4: hand every reviewer seat the deterministic reachability/integrity evidence
            alongside the diff (pr_integrity_review) — never a verdict on its own, the seat
            judges each item. Evidence computation never blocks a review: a repo-walk failure
            just means the seat sees the diff without it."""
            block = change.block()
            try:
                existing = pr_integrity_review.gather_existing_files(root, change.paths)
                evidence = pr_integrity_review.compute_integrity_evidence(change.files, existing)
                block += pr_integrity_review.render_evidence_clause(evidence)
            except Exception:  # noqa: BLE001 — evidence is an addition, never a blocker itself
                _log_caught(logger)
            return block

        _suspect_seats: dict[str, str] = {}

        def _note_suspect(stage: str, rr: dict) -> None:
            """The live tree changed while a seat sat (readonly_guard): reported, never acted
            on; a change no concurrent verify explains marks the verdict suspect."""
            changed = rr.get("live_tree_changed")
            if not changed:
                return
            if rr.get("verdict_suspect"):
                _suspect_seats[stage] = str(rr["verdict_suspect"])
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.review_live_tree_changed", "boss",
                           "code_task_run", run_id,
                           {"stage": stage, "paths": changed.get("paths"),
                            "unexplained": changed.get("unexplained"),
                            "head_moved": changed.get("head_moved"),
                            "overflow": changed.get("overflow"),
                            "suspect": bool(rr.get("verdict_suspect"))})

        def _judge_seat(stage: str, ask) -> tuple[dict, Optional[str]]:
            """Run one reviewer seat, and ask it again once if its review did not see the change.

            `ask(preface)` runs the seat with `preface` in front of its prompt. A second hollow
            answer is returned with its reason: the caller records the seat as not having
            reviewed (never a pass), and the gate fails as review_input.HOLLOW_GATE_REASON."""
            rr = ask("") or {}
            reason = review_tools.unseen_reason(rr, review_input.hollow_reason(
                rr.get("summary", ""), _review_change.paths))
            _note_suspect(stage, rr)
            if not reason:
                return rr, None
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.review_hollow", "boss", "code_task_run",
                           run_id, {"stage": stage, "reason": reason, "retrying": True,
                                    "changed_files": len(_review_change.paths)})
            again = ask(review_input.retry_preface(reason, _review_change)) or {}
            again = {**again, "cost_usd_micros": int(again.get("cost_usd_micros") or 0)
                     + int(rr.get("cost_usd_micros") or 0)}
            reason = review_tools.unseen_reason(again, review_input.hollow_reason(
                again.get("summary", ""), _review_change.paths))
            _note_suspect(stage, again)
            if reason:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.review_hollow", "boss",
                               "code_task_run", run_id,
                               {"stage": stage, "reason": reason, "retrying": False,
                                "changed_files": len(_review_change.paths)})
            return again, reason

        _review_change = review_input.ChangeUnderReview()
        _hollow_seats: dict[str, str] = {}
        # BOSSAPP-1000: filled by the merged panel session when one sat (for the evidence).
        _merged_record: dict = {}
        _stack_declarations: list = []

        def _run_manifest_verify(plan, *, record: bool):
            """boss.verify.yaml: the affected suites, from the repo root, no scaffold repair."""
            nonlocal last_verify_output
            from .sandbox import CommandResult

            if plan.source == "stack" and not plan.error:
                from .stack_verify import run_stack_plan

                # The backend starts with what the app DECLARES — the serve proof's own
                # declarations (templates.run_env), read once per build.
                if not _stack_declarations:
                    _stack_declarations.append(_app_run_declarations(engine, run))
                _sneeds, _sbound = _stack_declarations[0]
                results, record_ = run_stack_plan(sandbox, plan.stack,
                                                  timeout=plan.timeout_seconds,
                                                  needs=_sneeds, bound=_sbound)
                _stack_record.clear()
                _stack_record.update({**plan.stack.as_dict(root), **record_})
                result = results[-1] if results else CommandResult(
                    command="", argv=[], exit_code=0, duration_ms=0, timed_out=False,
                    stdout=plan.description + "\n", stderr="")
                output = verification_target.verify_log(plan.description, results,
                                                         error=plan.error)
                if record:
                    last_verify_output = output
                return result
            if plan.error or not plan.commands:
                # A manifest that does not validate fails closed with its own message. A plan
                # that runs nothing passes only when nothing it leaves out is code (a docs-only
                # change); changed code no test covers fails below.
                failed = bool(plan.error)
                result = CommandResult(
                    command="", argv=[], exit_code=1 if failed else 0, duration_ms=0,
                    timed_out=False, stdout="" if failed else plan.description + "\n",
                    # The ERROR, not the description: a refused stack plan has no description.
                    stderr=(plan.error or plan.description) if failed else "")
                results = [result]
            else:
                results = verification_target.run_steps_until_failure(
                    sandbox, plan.steps, timeout=plan.timeout_seconds)
                result = results[-1]
            if result.ok and plan.uncovered:
                # Zero tests ran for these files: that is no evidence, not a pass.
                from .verify_manifest import uncovered_message

                message = uncovered_message(plan.uncovered)
                result = CommandResult(
                    command="", argv=[], exit_code=1, duration_ms=0, timed_out=False,
                    stdout="", stderr=message)
                results.append(result)
            output = verification_target.verify_log(plan.description, results, error=plan.error)
            if record:
                last_verify_output = output
            return result

        def _prepare_app(plan, cwd):
            """BOSS's preparation of the app before its install: the verify script and the
            package.json hardening (prepare_web_verify_env). (app_cwd, prep, prep_note)."""
            # The command runs where it was written for (the root, for `npm --prefix app test`);
            # BOSS's own preparation — install, browsers, the verify script — happens in the app
            # directory that command names.
            _named = next((d for d in (verification_target.named_directory(c)
                                       for c in plan.commands) if d), None)
            app_cwd = (Path(root) / _named) if _named and (Path(root) / _named).is_dir() else cwd
            try:
                verification_target.ensure_verify_script(app_cwd)
            except Exception:  # noqa: BLE001 — never fail a run on script bookkeeping
                _log_caught(logger)
                pass
            prep_note = ""
            try:
                prep = verification_target.prepare_web_verify_env(
                    app_cwd,
                    scenarios=(fctx.get("qa_benchmark") or {}).get("acceptance_scenarios"),
                    app_id=_app_id,
                )
            except Exception as exc:  # noqa: BLE001
                _log_caught(logger)
                prep = {
                    "install_command": verification_target.NPM_INSTALL_CMD,
                    "browser_install_command": "",
                    "changed": [],
                    "error": f"{type(exc).__name__}: {exc}",
                }
                prep_note = f"[boss] prepare_web_verify_env failed: {prep['error']}\n"
            else:
                restored = prep.get("restored") if isinstance(prep.get("restored"), dict) else {}
                prep_note = (
                    f"[boss] restore restored={bool(restored.get('restored'))} "
                    f"changed={(prep.get('changed') or [])[:16]}\n"
                )
            return app_cwd, prep, prep_note

        def _install_timeout() -> int:
            return max(300, int(getattr(settings, "sandbox_validation_timeout_seconds", 120) or 120))

        _install_circuit = verification_target.InstallCircuitBreaker()

        def _boss_install(app_cwd, prep):
            """BOSS's one install (NPM_INSTALL_CMD), the command every gate runs."""
            command = str(prep.get("install_command") or verification_target.NPM_INSTALL_CMD)
            # BOUNDED RETRIES, KEYED ON THE MANIFEST AND LOCKFILES (InstallCircuitBreaker): a
            # timeout gets one retry with double the time, a transient network failure one
            # backoff retry; an environment failure is not re-run on the same files this build.
            retried_before = len(_install_circuit.retries)
            install, reused = _install_circuit.run(
                command, app_cwd,
                lambda limit=None: sandbox.run(command, cwd=str(app_cwd),
                                               timeout=limit or _install_timeout()),
                timeout=_install_timeout(),
            )
            if reused:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.install_retry_suppressed", "boss",
                               "code_task_run", run_id, {"command": command,
                               "reason": "prior installation timeout or infrastructure failure "
                                         "on the same manifest and lockfiles"})
            else:
                for retry in _install_circuit.retries[retried_before:]:
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.install_retried", "boss",
                                   "code_task_run", run_id, {"command": command, **retry})
                _emit_cmd("install dependencies", install)
            return install

        def _qa_static_check(files) -> list[str]:
            """The plan's typecheck and lint, run on the tree right after QA wrote its tests, and
            the error lines about QA's own files (verification_target.qa_static_findings). []
            when clean, or when the plan has neither check, or BOSS cannot install the app yet.

            Pre-mortem finding 7: the implementer may not edit tests, tsc and eslint cover tests/,
            and the arbiter only ran inside warm rounds: a frozen test that failed typecheck or
            lint could never be fixed by anyone."""
            if use_microvm or not files or not str(test_cmd or "").startswith("npm "):
                return []
            try:
                plan = verification_target.resolve_gate_plan(
                    spec, title, root, app_id=_app_id, changed=_changed_paths(),
                    pinned=_pinned_manifest, layout=_stack_layout, lineage=_lineage_paths, recorded=_recorded_app,
                    finalize_ctx=fctx)
                if plan.runs_steps or plan.source != "default" or plan.error:
                    return []
                wanted = [c for c in plan.commands
                          if c in {f"npm run {n}" for n in verification_target.QA_STATIC_SCRIPTS}]
                if not wanted:
                    return []
                app_cwd, prep, _note = _prepare_app(plan, plan.cwd)
                if not (Path(app_cwd) / "node_modules").is_dir():
                    if _boss_install(app_cwd, prep).exit_code != 0:
                        return []  # the install is the implementer's to fix, later
                out = []
                for command in wanted:
                    res = sandbox.run(command, cwd=str(app_cwd), timeout=_install_timeout())
                    _emit_cmd(f"check QA's tests: {command}", res)
                    if not res.ok:
                        out.append((res.stdout or "") + "\n" + (res.stderr or ""))
                try:
                    app_rel = str(Path(app_cwd).relative_to(root))
                except ValueError:
                    app_rel = ""
                return verification_target.qa_static_findings(
                    "\n".join(out), files, app_rel=app_rel)
            except Exception:  # noqa: BLE001 — a check BOSS could not run never fails the build
                _log_caught(logger)
                return []

        def _install_check():
            """BOSS's install exactly as its gate runs it — the same preparation, the same
            command, the same directory — on the tree as it now stands. (failure, output) when
            it fails, else None. Only for the npm gate (a manifest or stack plan installs in its
            own steps, and _run_verify names a failure there)."""
            if use_microvm or not str(test_cmd or "").startswith("npm "):
                return None
            if verification_target.verify_manifest_tampered(_pinned_manifest, root):
                return None
            plan = verification_target.resolve_gate_plan(
                spec, title, root, app_id=_app_id, changed=_changed_paths(),
                pinned=_pinned_manifest, layout=_stack_layout, lineage=_lineage_paths, recorded=_recorded_app,
                finalize_ctx=fctx)
            if plan.runs_steps:
                return None
            app_cwd, prep, _note = _prepare_app(plan, plan.cwd)
            install = _boss_install(app_cwd, prep)
            failure = verification_target.install_failure(install)
            if failure is None:
                return None
            failure["boss_added"] = [str(c).split(":", 1)[1] for c in (prep.get("changed") or [])
                                     if str(c).startswith("add:")]
            try:
                failure["cwd"] = str(Path(app_cwd).relative_to(root)) or "."
            except ValueError:
                failure["cwd"] = str(app_cwd)
            return failure, (install.stdout or "") + "\n" + (install.stderr or "")

        # The last recorded verify's failed dependency install (verification_target.install_failure),
        # or None: a fix round is told it was the install, and a run that ends on it says so.
        _install_fail: list = [None]
        # The last recorded verify's failing check (verification_target.failed_check): what ran
        # and its first error line, so a blocked build names it (checks_headline).
        _failed_check: list = [None]
        #: THE GATE ONLY A PERSON CAN UNBLOCK, once any verify met it (GatePlan.needs_human).
        #: Sticky: every later verify, the review panel and the PR step re-raise it, so no
        #: broad handler that swallows one verify's exception lets the build carry on to a
        #: repair round or a PR with code no gate could run.
        _needs_person: list = [None]

        def _halt_if_needs_person(plan=None) -> None:
            if plan is not None and getattr(plan, "needs_human", False) \
                    and _needs_person[0] is None:
                _needs_person[0] = StackUnsupportedError(plan.error or plan.description)
            if _needs_person[0] is not None:
                raise _needs_person[0]

        def _replan_microvm():
            """Host-side gate re-plan for microVM stages: overlay accumulated guest writes onto the
            base tree, resolve GatePlan against the pinned base manifest, update verify_commands
            and _last_gate_plan[0], and halt before guest verification or PR opening if a person
            is needed."""
            nonlocal verify_commands, last_verify_command, last_verify_cwd
            if not use_microvm:
                return None
            import shutil
            import tempfile

            base_root = Path(root)
            with tempfile.TemporaryDirectory(prefix="boss-vm-plan-") as td:
                overlay = Path(td)
                if base_root.exists():
                    shutil.copytree(
                        base_root, overlay, dirs_exist_ok=True, symlinks=True,
                        ignore=shutil.ignore_patterns(
                            ".git", "node_modules", ".venv", "__pycache__"),
                    )
                for rel in deleted_acc:
                    target = overlay / rel
                    if target.is_file() or target.is_symlink():
                        target.unlink(missing_ok=True)
                for rel, content in accumulated.items():
                    dest = overlay / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(
                        content if isinstance(content, str) else "", encoding="utf-8")
                plan = verification_target.resolve_gate_plan(
                    spec, title, overlay, app_id=_app_id, changed=_changed_paths(),
                    pinned=_pinned_manifest, layout=_stack_layout,
                    lineage=_lineage_paths, recorded=_recorded_app, finalize_ctx=fctx)

            def _rebase(p: Path) -> Path:
                try:
                    return base_root / p.relative_to(overlay)
                except ValueError:
                    return p

            plan.cwd = _rebase(plan.cwd)
            if plan.steps:
                plan.steps = [(c, _rebase(d)) for c, d in plan.steps]
            if plan.stack is not None:
                plan.stack.app_dir = _rebase(plan.stack.app_dir)
                if plan.stack.steps:
                    plan.stack.steps = [(c, _rebase(d)) for c, d in plan.stack.steps]
                if plan.stack.e2e_steps:
                    plan.stack.e2e_steps = [(c, _rebase(d)) for c, d in plan.stack.e2e_steps]
            _last_gate_plan[0] = plan
            _last_stack_plan[0] = plan.stack if plan.source == "stack" else None
            if plan.source != "task" and plan.commands:
                verify_commands = _microvm_verify_commands(plan, base_root)
            last_verify_command = (
                plan.description if plan.runs_steps else " && ".join(plan.commands)
            ) or last_verify_command
            try:
                last_verify_cwd = (
                    str(plan.cwd.relative_to(base_root)) if plan.cwd != base_root else "."
                )
            except ValueError:
                last_verify_cwd = str(plan.cwd)
            _halt_if_needs_person(plan)
            return plan

        # FLAKY TESTS NEVER BLOCK (quality_bar.py): a suite that fails, then passes on TWO
        # immediate re-runs (the test failed 1 of 3), is reported — the failing tests named — as
        # a follow-up, never a failure. One re-run that fails again is a real failure. The
        # retries are per verify call: a repair round's failure is judged the same way.
        _flaky_tests: list[str] = []
        _flaky_budget = {"checks": 0, "rerun_ms": 0}
        _manifest_tampered: list[Optional[str]] = [None]
        from . import gate_integrity as _gate_integrity

        _gate_tracker = _gate_integrity.GateVerificationTracker()

        def _snapshot_changes_for_gate() -> list[tuple[str, Optional[str]]]:
            if use_microvm:
                pairs: list[tuple[str, Optional[str]]] = [
                    (p, content) for p, content in accumulated.items()
                ]
                written = {p for p, _ in pairs}
                for dp in deleted_acc:
                    if str(dp) not in written:
                        pairs.append((str(dp), None))
                return pairs
            try:
                cur_files = sandbox.diff()
                cur_deleted = _deleted_now()
                return with_deletions(cur_files, cur_deleted)
            except Exception:  # noqa: BLE001
                return []

        def _run_verify(*, record: bool = True):
            """Authoritative test command, scoped to the official app directory. BOSS's own
            install (NPM_INSTALL_CMD, the one every gate runs) is its first step."""
            nonlocal last_verify_output, last_verify_command, last_verify_cwd
            _halt_if_needs_person()
            if record:
                _manifest_tampered[0] = None
            # ONE HEAVY STEP, not one per command: the build keeps its slot for the whole
            # verify (install, suite, flaky reruns) instead of handing it to another build
            # between commands while the review seats think beside it (heavy_slot).
            from . import heavy_slot as _heavy_slot

            with _heavy_slot.heavy(run_id):
                return _run_verify_held(record=record)

        def _run_verify_held(*, record: bool = True):
            nonlocal last_verify_output, last_verify_command, last_verify_cwd
            result = _run_verify_once(record=record)
            if (record and not result.ok and not verification_target.install_failure(result)
                    and not getattr(result, "timed_out", False)):
                _first_names = [n for n in failing_tests(last_verify_output or "", limit=20)
                                if not str(n).rstrip().endswith(":")]
                _allow_flaky, _flaky_skip = _quality_bar.should_rerun_flaky(
                    tampered=bool(getattr(result, "tampered", False)),
                    timed_out=bool(getattr(result, "timed_out", False)),
                    install_failed=bool(verification_target.install_failure(result)),
                    has_command=bool(str(getattr(result, "command", "") or "").strip()),
                    missing_packages=bool(verification_target.missing_packages(last_verify_output or "")),
                    failing_count=len(_first_names),
                    duration_ms=int(getattr(result, "duration_ms", 0) or 0),
                    checks_used=_flaky_budget["checks"],
                    rerun_ms_used=_flaky_budget["rerun_ms"],
                )
                if _allow_flaky:
                    if not _first_names:
                        _fc = verification_target.failed_check(result) or {}
                        _first_names = [f"{_fc.get('command') or 'the test suite'}: "
                                        f"{_fc.get('line') or 'failed'}"]
                    result, last_verify_output, last_verify_command, last_verify_cwd = (
                        _run_flaky_reruns(
                            result,
                            last_verify_output,
                            last_verify_command,
                            last_verify_cwd,
                            _first_names,
                            run_once=lambda: (
                                _run_verify_once(record=record),
                                last_verify_output,
                                last_verify_command,
                                last_verify_cwd,
                            ),
                            flaky_budget=_flaky_budget,
                            flaky_tests=_flaky_tests,
                            max_total_rerun_ms=_quality_bar.FLAKY_MAX_TOTAL_RERUN_MS,
                        )
                    )
            env = None
            if record and not result.ok and not getattr(result, "tampered", False):
                # COULD THE SUITE RUN AT ALL? (suite_environment) When its failures share one
                # environmental cause — the run's test database refused the login because the
                # build-services server restarted empty (crun_de96bf12) — they are not the app's:
                # BOSS makes the database usable again and runs the suite once more; if it still
                # cannot, the build says "BOSS couldn't run the full suite", never "N failing".
                from . import suite_environment

                env = suite_environment.after_verify(
                    engine, settings, project_id=project_id, run_id=run_id,
                    output=last_verify_output, lease=_services_lease)
                if env and env.get("restored") == "restored":
                    result = _run_verify_once(record=record)
                    env = (suite_environment.classify(last_verify_output,
                                                      boss_service=_services_lease is not None)
                           if not result.ok else None)
            if record:
                _install_fail[0] = verification_target.install_failure(result)
                _failed_check[0] = verification_target.failed_check(result)
                if env:
                    from .suite_environment import failed_check as _env_check

                    _failed_check[0] = _env_check(env, str(getattr(result, "command", "") or ""))
                # BOSSAPP-1029: bind this authoritative verify run to the exact tree & landing
                # file set that was executed so any later edit invalidates the prior pass.
                _gate_tracker.record_verification(
                    root=None if use_microvm else root,
                    changes=_snapshot_changes_for_gate(),
                    passed=bool(result.ok),
                    command=str(last_verify_command or getattr(result, "command", "") or ""),
                    exit_code=getattr(result, "exit_code", None),
                )
            return result

        def _run_verify_once(*, record: bool = True):
            nonlocal last_verify_cwd, last_verify_output, last_verify_command
            # Re-proven at every use (pushed_review.DocumentRoute): a checkout that moved before
            # the check answered falls through to the full suite below.
            document_check = document_route.current() if document_route is not None else None
            if document_check is not None:
                if record:
                    last_verify_command = document_check.command
                    last_verify_output = document_check.stdout or document_check.stderr
                    last_verify_cwd = "."
                return document_check
            tampered_manifest = verification_target.verify_manifest_tampered(
                _pinned_manifest, root)
            if tampered_manifest:
                # Fail this attempt like a frozen-test edit, then put the base version back so
                # neither the next attempt nor the pull request carries the agent's copy.
                from .sandbox import CommandResult
                from .verify_manifest import MANIFEST_NAME

                _manifest_path = Path(root) / MANIFEST_NAME
                if _pinned_manifest.text is None:
                    _manifest_path.unlink(missing_ok=True)
                else:
                    _ws_write(_manifest_path, _pinned_manifest.text)
                if record:
                    _manifest_tampered[0] = tampered_manifest
                    last_verify_output = f"[boss] {tampered_manifest}\n"
                return CommandResult(command="", argv=[], exit_code=1, duration_ms=0,
                                     timed_out=False, stdout="", stderr=tampered_manifest,
                                     tampered=True)
            plan = verification_target.resolve_gate_plan(
                spec, title, root, app_id=_app_id, changed=_changed_paths(),
                pinned=_pinned_manifest, layout=_stack_layout, lineage=_lineage_paths, recorded=_recorded_app,
                finalize_ctx=fctx)
            # The tree turned into a stack this install cannot gate (an agent wrote a go.mod
            # while Go is off): a person's to fix, so no further repair round runs on it.
            _halt_if_needs_person(plan)
            _last_gate_plan[0] = plan
            _last_stack_plan[0] = plan.stack if plan.source == "stack" else None
            if record:
                last_verify_command = (plan.description if plan.runs_steps
                                       else " && ".join(plan.commands)) or last_verify_command
            cwd = plan.cwd
            try:
                last_verify_cwd = str(cwd.relative_to(root)) if cwd != root else "."
            except ValueError:
                last_verify_cwd = str(cwd)
            if plan.runs_steps:
                return _run_manifest_verify(plan, record=record)
            app_cwd, prep, prep_note = _prepare_app(plan, cwd)
            if str(test_cmd or "").startswith("npm "):
                install_timeout = _install_timeout()
                install = _boss_install(app_cwd, prep)
                if install.exit_code != 0:
                    last_verify_output = verification_target.verify_log(
                        prep_note.removeprefix("[boss] ").rstrip("\n"), [install])
                    return install
                # BROWSERS ARE BOSS'S, ONCE PER INSTALL (playwright_cache): the first build that
                # needs a Playwright version downloads its Chromium into the shared cache, every
                # later build finds it there and skips the install. Only an app whose version
                # cannot be read falls back to installing inside its own sandbox.
                from . import playwright_cache
                from .sandbox import CommandResult as _PwResult

                if playwright_cache.uses_playwright(app_cwd):
                    _pw = playwright_cache.ensure(playwright_cache.project_version(app_cwd))
                    if _pw.get("ok"):
                        _emit_cmd("install browsers", _PwResult(
                            command=f"boss: {_pw.get('detail')}", argv=[], exit_code=0,
                            duration_ms=int(float(_pw.get("seconds") or 0) * 1000),
                            timed_out=False, stdout="", stderr=""))
                    else:
                        prep_note += f"[boss] shared browser cache: {_pw.get('detail')}\n"
                        _emit_cmd("install browsers", sandbox.run(
                            str(
                                prep.get("browser_install_command")
                                or verification_target.PLAYWRIGHT_INSTALL_CMD
                            ),
                            cwd=str(app_cwd),
                            timeout=max(install_timeout, playwright_cache.install_timeout()),
                        ))
            # npm install / the implementer can recreate leftover Playwright
            # configs. Force the official HookWatch tree again immediately
            # before the authoritative command so e2e cannot start itty-router
            # or a metrics stub.
            try:
                forced = verification_target.prepare_web_verify_env(
                    app_cwd,
                    scenarios=(fctx.get("qa_benchmark") or {}).get("acceptance_scenarios"),
                    app_id=_app_id,
                )
                prep_note += (
                    f"[boss] pre-verify restore restored="
                    f"{bool((forced.get('restored') or {}).get('restored'))} "
                    f"changed={(forced.get('changed') or [])[:16]}\n"
                )
            except Exception as exc:  # noqa: BLE001
                _log_caught(logger)
                prep_note += f"[boss] pre-verify restore failed: {type(exc).__name__}: {exc}\n"
            # What the app's package.json defines (verification_target.web_gate_for), and its
            # finding when it defines no test script.
            results = verification_target.run_web_gate(
                lambda command: sandbox.run(command, cwd=str(cwd)), plan)
            if not results:
                from .sandbox import CommandResult

                result = CommandResult(
                    command="",
                    argv=[],
                    exit_code=1,
                    duration_ms=0,
                    timed_out=False,
                    stdout="",
                    stderr="no verification commands",
                )
            else:
                result = results[-1]
            output = verification_target.verify_log(
                prep_note.removeprefix("[boss] ").rstrip("\n"), results or [result])
            if record:
                last_verify_output = output
            if result.ok and verification_target.verify_output_disproves_pass(output):
                from dataclasses import replace as _dc_replace

                result = _dc_replace(
                    result,
                    exit_code=1,
                    stderr=(result.stderr or "")
                    + "\n[boss] verify output disproves pass (swallowed failure)\n",
                )
            return result

        if _app_id and not (root / _app_id / "package.json").is_file():
            try:
                from .scaffold_service import scaffold_project

                seeded = scaffold_project(name=_app_id, kind="fullstack")
                app_dir = root / _app_id
                for rel, content in (seeded.get("files") or {}).items():
                    dest = app_dir / Path(rel)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if not dest.exists():
                        dest.write_text(content, encoding="utf-8")
                with _transaction(engine) as c:
                    emit_event(
                        c, project_id, "code_task.app_scaffold_seeded", "boss",
                        "code_task_run", run_id,
                        {"app_root": _app_id, "kind": "fullstack"},
                    )
            except Exception:  # noqa: BLE001 — missing seed must not sink the run
                _log_caught(logger)
                pass
        elif _app_id:
            try:
                verification_target.ensure_verify_script(root / _app_id)
            except Exception:  # noqa: BLE001
                _log_caught(logger)
                pass

        # REGRESSION FLOOR — applies at EVERY tier, costs no agent time.
        # The gate set below tier 2 was only {code_written, written_tests_pass}: `nothing_broke`
        # is computed inside the tier-2 review panel, so a cheaper tier silently shipped with no
        # regression gate at all. Worse, at tier 0 the implementer authors the tests, so nothing
        # stopped it from weakening or deleting the repo's EXISTING tests to turn the suite
        # green. Rigor is a dial; not regressing what already works is not — it is a floor.
        # Snapshot every pre-existing test file now and assert afterwards that none were
        # modified or removed. Pure hashing: no model, no measurable time.
        preexisting_tests = sorted(
            str(p.relative_to(root)) for p in root.rglob("*")
            if p.is_file() and _is_test_path(str(p.relative_to(root)))
            and ".git/" not in str(p.relative_to(root))
        )
        # The pre-existing tests OF THIS APP (its directory): the only suite a repair may treat
        # as its oracle. crun_37f4ccef took a repo's 37 test files of OTHER apps (735 cases)
        # as "the existing suite" of a new app. `preexisting_tests` stays repo-wide for the
        # regression floor: no pre-existing test anywhere may be removed or weakened.
        _app_tests = [p for p in preexisting_tests
                      if verification_target.in_app_scope(p, _app_scope)]
        # Count the TESTS in each pre-existing file, not its bytes — see the floor below.
        preexisting_test_counts: dict[str, int] = {}
        for _p in preexisting_tests:
            try:
                preexisting_test_counts[_p] = len(
                    _TEST_DEF_RE.findall((root / _p).read_text(errors="ignore")))
            except OSError:
                preexisting_test_counts[_p] = 0

        # Which steps run is set by the risk tier (the cost dial): tier 0 = one agent writes
        # code + tests; tier >=1 = a separate tester; tier >=2 = add a fresh-context code review.
        do_separate_tests = risk_tier >= 1
        # The adversarial panel (code review + security + consistency + full-suite regression)
        # runs its checks CONCURRENTLY — measured wall time 3.3 min for all four, against 12.8
        # min for the sequential design chain. It was gated at tier 2, so every cheaper run
        # shipped with "not run at this rigor" on all four gates. That is not a faster pipeline,
        # it is a pipeline doing less work — and it is not a result anyone can trust.
        # Verification is cheap because it is parallel; PLANNING is what is expensive. So the
        # panel now runs from tier 1, and only the design chain stays tier-2+.
        # PR REVIEW IS MANDATORY, INCLUDING FOR SMALL CHANGES (operator decision).
        # A small diff is exactly where a cheap reviewer catches a real mistake, so the panel
        # runs from tier 1. This was briefly reverted to tier 2 after it caused a 191-minute
        # run — but that was NOT the panel's cost: BOSS_CODE_AGENT_MAX_CONCURRENCY was pinned
        # to 1 so the "parallel" checks serialized, and a hung seat could not be killed because
        # Future.cancel() is a no-op on a running future. Both are fixed (concurrency 4;
        # _kill_stray_review_processes), so the panel costs ~3 min of WALL time, not 25.
        do_review = risk_tier >= 1
        # THE PRODUCTION BAR CONVENES EVERY SEAT, whatever the build's profile or tier: a tier-0
        # build is re-checked at the production bar (change_recheck) to reach it.
        _full_panel = (_qbar == _quality_bar.PRODUCTION)
        if _full_panel:
            do_review = True
        # ADVISORY GATE: when True, failing quality checks are SURFACED but do NOT block the PR —
        # the build still ships a PR + preview and the user retries-to-improve. Quality feedback
        # without a dead-end (product decision: always produce a result on the first pass).
        #
        # This was hardcoded False and only ever turned on for web-app builds, so for every
        # normal task an unhappy reviewer could withhold the deliverable outright. Measured
        # over three days: 22 runs, 2 PRs, with runs recording "PR not created: blocked".
        # A reviewer's opinion is INPUT to the operator, not a veto over shipping — so the
        # profile now owns this choice, and `lean` sets it True. The panel still runs and
        # every verdict is still recorded; it just cannot swallow the PR.
        # NOT clamped by tier. Sensitive work gets MORE review (the seat list below is
        # restored to the full panel), never a withheld PR — the two are independent. What
        # protects main on a sensitive change is the merge gate, not refusing to show the
        # operator the diff.
        advisory_gate = bool(profile.get("advisory_gate", False))

        # WEB-APP BUILDS: a deterministic Vite/React/TS scaffold where `npm run build` (tsc + vite)
        # IS the test. The separate write_tests stage mis-generated Python unittest files for this
        # JS project (polluting the branch), and design adds cost without value here — so those stay
        # off. But we DO run the adversarial/security/consistency review for a quality SIGNAL, made
        # ADVISORY on a first pass (review=False -> tier < 2) so it never blocks the PR; review=True
        # (tier 2) keeps the checks BLOCKING for a hardened pass.
        is_web_app = bool(fctx.get("web_app_build"))
        if is_web_app:
            do_separate_tests = False
            do_review = True
            advisory_gate = advisory_gate or risk_tier < 2
        if _config_only:
            # No test authoring for a change that is only data: its validator is its test.
            do_separate_tests = False

        # WHO OWNS THE TESTS. With a separate test author the implementer may not edit the
        # suite, so a secret-gate finding in a test file is QA's to repair (fixture_secret_repair),
        # including on a repair/retry that skips write_tests and reuses the lineage's suite.
        _qa_authors_tests = do_separate_tests
        # FIX LANE (triage, acceptance criterion #1): a small, evidenced bug fix — or an
        # operator/Shepherd `forced_lane` — never runs the design chain or the full review
        # panel below. Decided once, here, from the caller's size estimate; re-checked
        # against the REAL diff once the fix lane has written one (see the escalation check
        # near the review panel).
        from . import fix_lane_runner, fix_lane_triage
        lane = fix_lane_triage.classify(
            spec, diff_estimate=spec.get("diff_estimate"),
            forced_lane=spec.get("forced_lane") or fctx.get("forced_lane"),
        ).lane
        fctx["lane"] = lane
        # DESIGN PHASE (tier >= 2): standards -> spec -> plan -> review plan, BEFORE any code.
        # Spec-driven: the refined spec + plan are fed into the downstream coding steps. (The human
        # approve-plan gate is Wire-Phase 2b; for now review plan records a PLAN: OK/REVISE note.)
        design: dict = {}
        do_design = risk_tier >= 2 and not is_web_app and not _seeded and not _recheck
        # A CONTINUATION PLANS ONLY ON ITS LINEAGE'S CHECKOUT (BOSSAPP-1324): the workspace
        # must be this lineage's repository on its branch's head, or BOSS stops here, in words,
        # before any model call. Never for the stack or an empty tree (PR #164 E2): a rewrite,
        # a retry of an empty build and a polyglot repo build on what the branch holds.
        if _is_repair and not use_microvm and _release_target is None:
            try:
                _wrong_tree = verification_target.checkout_problem(
                    root, branch=str(base_branch or ""), owner=str(spec.get("owner") or ""),
                    repo=str(spec.get("repo") or ""))
            except Exception:  # noqa: BLE001 — a check that cannot run never blocks the build
                _log_caught(logger)
                _wrong_tree = None
            if _wrong_tree:
                with _transaction(engine) as c:
                    _release(budget, c, project_id, reservation_id, "wrong tree",
                             run_id=run_id)
                    emit_event(c, project_id, "code_task.wrong_tree", "boss",
                               "code_task_run", run_id,
                               {"branch": base_branch, "why": _wrong_tree})
                    return _fail(c, run_id, project_id, _wrong_tree, failure_class="infra",
                                 reason_code="wrong_tree")
        if do_design and fix_lane_runner.skips_design(lane):
            do_design = False
        if not do_design:
            # Official follow-ups are risk-tier 1 and skip the design chain.
            # The frozen benchmark PRD / inherited parent plan is still the plan.
            if isinstance(resume_design, dict) and str(resume_design.get("plan") or "").strip():
                design = resume_design
            else:
                from .build_files import files_of as _build_files_of

                inherited = _build_files_of(run).get("inherited_design")   # unavailable: no plan, planned below
                if isinstance(inherited, dict) and str(inherited.get("plan") or "").strip():
                    design = inherited
                else:
                    bench = fctx.get("qa_benchmark") if isinstance(fctx.get("qa_benchmark"), dict) else {}
                    scenarios = bench.get("acceptance_scenarios") or []
                    prompt = str(bench.get("prompt") or "").strip()
                    if prompt or scenarios:
                        design = {
                            "plan": prompt or "\n".join(str(item) for item in scenarios),
                            "plan_ok": True,
                            "source": "qa_benchmark",
                        }
        if do_design and resume_design:
            # Resuming after human plan approval — reuse the approved design, skip re-running it.
            design = resume_design
            instructions = (f"{instructions}\n\nREFINED SPEC:\n{design.get('spec', '')}"
                            f"\n\nTECHNICAL PLAN:\n{design.get('plan', '')}")
            if not _plan_released:
                _gate = _plan_gate_tier(engine, project_id=project_id, run_id=run_id,
                                        spec={**spec, "title": title}, design=design,
                                        rigor_tier=risk_tier, root=root)
                if (_requires_plan_approval(_gate)
                        and _quality_bar.plan_signoff_required(_qbar, _gate.tier, _gate.needs_person)
                        and not _lineage_plan_approved(engine, project_id, [
                            run_id, fctx.get("parent_run_id"), fctx.get("root_run_id")])):
                    return _block_for_plan_approval(
                        engine, budget, run_id=run_id, project_id=project_id, task_id=task_id,
                        reservation_id=reservation_id, design=design,
                        risk_tier=max(_gate.tier, 2), title=title, tier_gate=_gate,
                        fence_token=_fence)
        elif do_design:
            with _transaction(engine) as c:
                _phase(c, "design")
            # THE PERSON'S NOTE AND THE PLAN THEY SENT BACK GO TO THE PLANNER ONLY (AR-24
            # review): joined to `instructions` they became the brief every later stage reads —
            # the old plan's `[HIGH]` bullets turned into required items, and the writer and
            # reviewer saw the rejected plan as if it were the task.
            _design_brief = f"{instructions}{_plan_sent_back}"
            # AN APPROVED PRD IS THE DESIGN (approved_prd_design). HelpDesk AI's SLA-timers build
            # (crun_c8e2a5f8) spent 572 s here re-planning a PRD whose "Proposed Solution" the
            # owner had just approved (dec_13a8cd75). When the origin carries one, a short,
            # turn-bounded read maps that solution onto the repo and yields every field below
            # (standards/spec/plan/plan_review/plan_ok/packages). Any doubt — no solution
            # section, an incomplete answer, the repo contradicting the PRD — runs the full
            # design exactly as before, and the event says which path ran and why.
            design = None if _plan_sent_back else _design_from_approved_prd(
                engine, project_id, run_id, fctx, title=title, instructions=instructions,
                criteria=criteria, root=root, route=_route)
            if design is not None:
                cost += int(design.pop("cost_usd_micros", 0) or 0)
                fctx["design_path"] = "approved_prd"
            else:
                fctx["design_path"] = "full"
            if design is None:
                # ONE SESSION FOR STANDARDS, SPEC AND PLAN. They were three cold sessions, each
                # re-reading the same repository (a HelpDesk AI build: 0.6 + 2.2 + 5.3 minutes).
                # One read produces all three, under the plan's route (the strongest of the
                # three). A part the session did not deliver is written by its own session as
                # before, so a short answer never becomes a thin design.
                # THE PLAN CHECKS ITSELF IN THE SAME SESSION (BOSSAPP-1003, audit 997 §7.6):
                # review_plan was its own fresh CLI session re-reading the repository to judge
                # a plan it was handed inline — $42.80/month, 9x the plan stage itself. The
                # session that wrote the plan now closes with the PLAN REVIEW section under the
                # same contract (NOT_A_CODE_TASK routing + a final PLAN: OK/REVISE marker,
                # review_verdict.plan_verdict). A session that skips the section still gets the
                # separate review session below, so the check never silently disappears.
                set_llm_context(stage="design")
                a, m = _route("plan")
                joint = a.run_role(_design_prompt(title, _design_brief, criteria), root,
                                   read_only=True, model=m)
                parts = _split_design(joint.get("summary", ""))
                d1 = {"summary": parts["standards"], "cost_usd_micros": joint.get("cost_usd_micros")}
                d2 = {"summary": parts["spec"], "cost_usd_micros": 0}
                d3 = {"summary": parts["plan"], "cost_usd_micros": 0}
                d4 = {"summary": parts["plan_review"], "cost_usd_micros": 0}
                # A PART THE JOINT SESSION LEFT OUT is asked of that same session where the engine
                # can continue it (it has read the repository already; BOSSAPP-1513), else of a
                # fresh session, as before.
                _joint_sid = joint.get("session_id")
                if not parts["standards"]:
                    set_llm_context(stage="standards")
                    a, m = _route("standards")
                    d1 = a.run_role(_standards_prompt(), root, read_only=True, model=m,
                                    resume_session_id=_joint_sid, resume_fallback="fresh")
                    d1["cost_usd_micros"] = int(d1.get("cost_usd_micros") or 0) + int(
                        joint.get("cost_usd_micros") or 0)
                if not parts["spec"]:
                    set_llm_context(stage="spec")
                    a, m = _route("spec")
                    d2 = a.run_role(_spec_prompt(title, _design_brief, criteria), root,
                                    read_only=True, model=m, resume_session_id=_joint_sid,
                                    resume_fallback="fresh")
                if not parts["plan"]:
                    # The plan's own session self-checks too; its sections replace the joint
                    # answer's (which had no plan to review).
                    set_llm_context(stage="plan")
                    a, m = _route("plan")
                    d3 = a.run_role(_plan_prompt(title, d2.get("summary", ""),
                                                instructions=instructions, criteria=criteria), root,
                                    read_only=True, model=m, resume_session_id=_joint_sid,
                                    resume_fallback="fresh")
                    plan_parts = _split_design(d3.get("summary", ""))
                    if plan_parts["plan"]:
                        d3 = {**d3, "summary": plan_parts["plan"]}
                    d4 = {"summary": plan_parts["plan_review"], "cost_usd_micros": 0}
                if not str(d4.get("summary") or "").strip():
                    # No self-check came back: the separate review session, exactly as before.
                    set_llm_context(stage="review_plan")
                    a, m = _route("review_plan")
                    d4 = a.run_role(_review_plan_prompt(title, d3.get("summary", ""),
                                                       instructions=instructions, criteria=criteria), root,
                                    read_only=True, model=m)
                for d in (d1, d2, d3, d4):
                    cost += int(d.get("cost_usd_micros") or 0)
                # THE MARKER, NOT THE WORD (BOSSAPP-960). This was `"REVISE" not in summary`,
                # so "no need to revise anything" — or a hedge quoting the marker mid-prose —
                # read as a failed plan; measured false on EVERY run, including crun_12ae7cbf
                # which shipped PR #60 clean. The reviewer is ordered to end with `PLAN: OK` or
                # `PLAN: REVISE`; read that (last marker wins), and a review with no marker at
                # all counts as ok, which is what the old parse did for marker-free text.
                plan_ok = _plan_verdict(d4.get("summary", "")) != "revise"
                assumptions = _extract_assumptions(joint.get("summary", ""))
                if not assumptions and d2.get("summary"):
                    assumptions = _extract_assumptions(d2.get("summary", ""))
                design = {"standards": d1.get("summary", ""), "spec": d2.get("summary", ""),
                          "plan": d3.get("summary", ""), "plan_review": d4.get("summary", ""),
                          "plan_ok": plan_ok,
                          "assumptions": assumptions,
                          # The partition BOSS runs the writing stages in parallel from
                          # (parallel_build); empty when the change is too small to split.
                          "packages": parts.get("packages", "")}
            # THE PLAN COVERS ITS BRIEF (AR-24, plan_coverage): every security / blocker /
            # HIGH finding and every must-have the brief names is in the plan or explicitly
            # skipped with a reason. Uncovered: back to the planner with the missing items
            # named (bounded), and only then to a person with the gap on the plan card. The
            # northgate follow-up crun_b14450fc's plan fixed a request id and dropped the HIGH
            # path traversal its brief listed first — and asked a person to approve that.
            design, routing_cost = _recheck_task_routing(
                design, title=title, instructions=instructions, criteria=criteria,
                root=root, route=_route)
            cost += routing_cost
            if not _is_not_a_code_task(design.get("plan_review") or ""):
                design, _cov_cost = _plan_covers_brief(
                    engine, settings, project_id, run_id, design, title=title,
                    instructions=instructions, criteria=criteria, root=root, route=_route,
                    planner_note=_plan_sent_back)
                cost += _cov_cost
            # PERSIST THE PLAN THE MOMENT IT EXISTS.
            # `state` was only written when a run FINISHED, so a mid-run death lost the design
            # along with everything else — both spend-limit failures recorded an EMPTY state, and
            # their retries re-ran standards+spec+plan+review_plan to re-derive a plan for a task
            # that had not changed (~3.5 min and ~$0.90 each, every time). The resume path reads
            # state.design, so it has to be there before the thing that might kill us.
            with _transaction(engine) as c:
                c.execute(sql(
                    "UPDATE code_task_runs SET state=COALESCE(state,'{}'::jsonb) "
                    "|| jsonb_build_object('design', CAST(:d AS JSONB)), updated_at=now() "
                    "WHERE id=:id"), {"d": json.dumps(design), "id": run_id})
                emit_event(c, project_id, "code_task.design_persisted", "boss",
                           "code_task_run", run_id, {"plan_chars": len(design.get("plan") or "")})
                assumptions = [
                    str(a).strip() for a in (design.get("assumptions") or []) if str(a).strip()
                ]
                if assumptions:
                    emit_event(c, project_id, "code_task.assumptions_recorded",
                               "autonomy:dev:architect", "code_task_run", run_id,
                               {"assumptions": assumptions})
                    from . import autonomy_gate as _autonomy_gate

                    _autonomy_gate.record_decided(
                        c, project_id, task_id=task_id,
                        question=f"Design assumptions for {title[:120]} ({len(assumptions)})",
                        recommendation={"action": "design_assumptions", "run_id": run_id,
                                        "assumptions": assumptions},
                        found=_autonomy_gate.Route(
                            "act", _autonomy_gate.ACT,
                            "ambiguous brief resolved by choosing the most reasonable reading",
                            "architect", _autonomy_gate.NONE_RECORD,
                        ),
                    )
            _mark_stage_done("design")
            # FAIL FAST: if the design reviewer says this isn't a coding task for this repo (a
            # research/PRD/spec deliverable, or an unrelated repo) it was mis-routed into codegen.
            # Stop NOW — in one design pass — instead of authoring tests + a whole codebase and only
            # catching the mismatch at the quality gate ~an hour later.
            if _is_not_a_code_task(design["plan_review"]):
                _finish_vms(success=False)
                unresolved_routing = (design.get("routing_recheck") or {}).get("outcome") == "unresolved"
                routing_code = "routing_unresolved" if unresolved_routing else "not_a_code_task"
                reason_line = next((ln.strip() for ln in design["plan_review"].splitlines()
                                    if "NOT_A_CODE_TASK" in ln.upper()), "")
                routing_reason = ("the routing recheck could not establish the requested deliverable"
                                  if unresolved_routing else
                                  "the design review judged this not a coding task for this repo")
                _rescue_pr(routing_reason)
                with _transaction(engine) as c:
                    _release(budget, c, project_id, reservation_id,
                             routing_reason, run_id=run_id)
                    emit_event(c, project_id, f"code_task.{routing_code}", "boss",
                               "code_task_run", run_id, {"reason": reason_line[:300]})
                    return _fail(
                        c, run_id, project_id,
                        ("BOSS could not confirm whether the original request calls for code. "
                         "The independent routing recheck was inconclusive; no implementation "
                         "was started. Review the original request and the recorded routing "
                         "verdicts before retrying."
                         if unresolved_routing else
                        "This task's deliverable is a document / research / specification (e.g. a "
                        "PRD or discovery write-up), not a code change in this repository — it was "
                        "routed to the coding pipeline by mistake, so no code was written. "
                        f"Reviewer: {reason_line[:200]}. Produce it as a discovery/PRD document, or "
                        "re-target a repository the change actually applies to."),
                        status="blocked", failure_class="needs_human",
                        reason_code=routing_code)
            # feed the refined spec + plan forward so write-tests/implement are spec-driven
            if design.get("source") == "approved_prd":
                instructions = (f"{instructions}{approved_prd_design.brief_addendum(instructions, design)}"
                                + _plan_coverage.verify_block(design.get("coverage")))
            else:
                instructions = (f"{instructions}\n\nREFINED SPEC:\n{design.get('spec', '')}"
                                f"\n\nTECHNICAL PLAN:\n{design.get('plan', '')}"
                                + _plan_coverage.verify_block(design.get("coverage")))
            # HUMAN APPROVE-PLAN GATE (Wire-Phase 2b): top risk pauses for sign-off before code.
            # So does a plan that still leaves brief items out after its re-plans (AR-24): a
            # person sees the gap and approves, requests changes or rejects — never code first.
            _gaps = not ((design.get("coverage") or {}).get("ok", True))
            # A PLAN A PERSON SENT BACK GOES BACK TO THAT PERSON (AR-24 review): the re-plan is
            # never approved by the run itself, whatever the tier or the coverage says.
            _asked_again = bool(prior_state.get("plan_change_request"))
            # THE QUALITY BAR: a prototype needs no plan sign-off (a plan a person sent back
            # still goes back to them). Standard and production keep it.
            # THE GATE TIER COMES FROM THE PLAN (G19): the paths it names, the declared sensitive
            # areas they fall in, the grants and egress it asks for. The brief's words chose the
            # rigor above; here they are only a "review this" hint, never a person gate.
            _gate = _plan_gate_tier(engine, project_id=project_id, run_id=run_id,
                                    spec={**spec, "title": title}, design=design,
                                    rigor_tier=risk_tier, root=root)
            _plan_signoff = _quality_bar.plan_signoff_required(
                _qbar, _gate.tier, _gate.needs_person)
            if _requires_plan_approval(_gate) or _gaps or _asked_again:
              if _plan_signoff or _asked_again:
                return _block_for_plan_approval(
                    engine, budget, run_id=run_id, project_id=project_id, task_id=task_id,
                    reservation_id=reservation_id, design=design, risk_tier=max(_gate.tier, 2),
                    title=title, tier_gate=_gate, fence_token=_fence)

        r1 = {"cost_usd_micros": 0, "summary": "", "usage": {}, "model": None}
        test_files: list[str] = []
        tests_untouched = True

        # RESUME FROM WHERE IT FAILED. A repair re-ran write_tests unconditionally, even when the
        # parent failed purely on review opinion — 24 turns / 8.6 min / a full agent session to
        # re-derive a suite already sitting on the branch. Which gates failed tells us whether
        # the tests are actually stale: if none of the test-related gates failed, the suite stood
        # up to the run and the repair's job is the CODE. Skipping is only safe when tests are
        # genuinely present on the branch — otherwise there is nothing to reuse.
        # A run re-entered by lease reclaim must honour ITS OWN completed_stages, not only a
        # parent's. Reusing the design on re-entry (design_reused_own) was half the fix:
        # crun_c867b12a was re-entered twice, correctly skipped the design chain both times,
        # and then re-ran write_tests both times because completed_stages was consulted only
        # for retries. A stage this run already finished is finished.
        _recorded_done = recorded_completed_stages(engine, run_id)
        _resume_done = set(fctx.get("resume_completed_stages") or [])
        _resume_done |= {str(s) for s in (fctx.get("completed_stages") or [])}
        _resume_done |= _recorded_done
        # `preexisting_tests` means THE REPO HAS TESTS — not that THIS LINEAGE wrote any.
        # Skipping on it alone shipped a calculator and a stock tracker straight to implement
        # with no tests of their own, because boss-sandbox's main branch happens to contain 18
        # test files from unrelated apps. The lineage branch did not even exist, so the clone
        # fell back to main and those files looked like "the suite for this task".
        # Only the LINEAGE'S OWN record proves tests were authored for this work: it completed
        # write_tests, or a real gate verdict was reached (which requires a suite to judge).
        _lineage_wrote_tests = bool(
            "write_tests" in _resume_done or fctx.get("prior_failing_gates"))
        # This run finishing write_tests is direct evidence — it does not need a lineage.
        _own_tests_done = (
            "write_tests" in {str(s) for s in (fctx.get("completed_stages") or [])}
            or "write_tests" in _recorded_done
            or "test" in _recorded_done
        )
        if _recheck:
            # A re-check writes no tests: the branch's own suite is the oracle.
            do_separate_tests = False
        if do_separate_tests and _seeded:
            # The seeded tree carries the QA-authored suite; it is the frozen oracle (and, being
            # pre-existing now, the existing-tests floor keeps the implementer off it).
            do_separate_tests = False
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.tests_resumed", "boss",
                           "code_task_run", run_id,
                           {"skipped_stage": "write_tests", "seeded_from": _seed_from,
                            "existing_tests": len(preexisting_tests),
                            "why": "continuing from the previous attempt's saved workspace"})
        if (do_separate_tests and (_own_tests_done or (_is_repair and _app_tests))
                and (_own_tests_done or _lineage_wrote_tests)
                and ("write_tests" in _resume_done
                     or not _repair_needs_write_tests(
                         fctx.get("prior_failing_gates"),
                         prior_error=fctx.get("prior_error"),
                         tests_on_branch=bool(_app_tests)))):
            do_separate_tests = False
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.tests_resumed", "boss",
                           "code_task_run", run_id,
                           {"skipped_stage": "write_tests",
                            "prior_failing_gates": list(fctx.get("prior_failing_gates") or []),
                            "existing_tests": len(preexisting_tests),
                            "why": ("no test-related gate failed, so the existing suite is the "
                                    "oracle for this repair")})

        # A LIGHT PLAN FOR A BUILD WITH NO DESIGN STAGE. The parallel split runs from the
        # design's WORK PACKAGES, and a direct build (tier < 2, no design chain) had none, so the
        # Notes Lite check ran as one session whatever the host could carry. One short read-only
        # call now produces just the partition, and only when the host allows 2+ streams.
        if (do_separate_tests and not use_microvm and not _seeded
                and not str((design or {}).get("packages") or "").strip()
                and _build_fan_out(engine, project_id, settings) >= 2):
            try:
                with _transaction(engine) as c:
                    _phase(c, "design")
                set_llm_context(stage="design")
                a_lp, m_lp = _route("plan")
                lp = a_lp.run_role(
                    _ctx_block(title, instructions, criteria)
                    + "You are planning how separate agents will write this change IN PARALLEL. "
                    "Read only what you need of the repository (a few files at most); do NOT "
                    "edit anything. Answer with the section below and nothing else."
                    + _parallel_build.design_prompt_section(),
                    root, read_only=True, model=m_lp, max_turns=8)
                cost += int(lp.get("cost_usd_micros") or 0)
                _lp_parts = _split_design(lp.get("summary", ""))
                _pk = _lp_parts.get("packages") or lp.get("summary", "")
                # A LIST-FORM PARTITION ("- apps/web: the storefront") splits nothing, but it is
                # still the plan's scope: kept, so plan_complete judges it (build_coverage, G20).
                if _parallel_build.parse_packages(_pk) or _build_coverage.components_in_packages(
                        _lp_parts.get("packages") or ""):
                    design = {**(design or {}), "packages": _pk, "packages_source": "light_plan"}
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.light_plan", "boss", "code_task_run",
                               run_id, {"packages": len(_parallel_build.parse_packages(_pk))})
            except Exception:  # noqa: BLE001 — no partition means one session, never a failure
                _log_caught(logger)

        # THE TEMPLATE'S TESTS, PLACED BY BOSS (not typed by a model): before any agent runs.
        _placed_tpl_tests: list[str] = []
        if not use_microvm:
            _placed_tpl_tests = place_template_tests(
                Path(root), _template_tests_home(spec, fctx, instructions))
            if _placed_tpl_tests:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.template_tests_placed", "boss",
                               "code_task_run", run_id,
                               {"count": len(_placed_tpl_tests), "paths": _placed_tpl_tests[:40]})

        def _run_split(agent, model, stage_prompt: str, fan: int, *, tests: bool, protect=None):
            """The writing stage split across the design's WORK PACKAGES, run in parallel CLI
            sessions (parallel_build), or None to run today's single session. Never raises:
            a split that cannot run falls back, it never fails the build."""
            packages = _parallel_build.parse_packages((design or {}).get("packages"))
            if not packages:
                return None

            def _event(kind: str, data: dict) -> None:
                try:
                    with _transaction(engine) as c:
                        emit_event(c, project_id, kind, "boss", "code_task_run", run_id, data)
                except Exception:  # noqa: BLE001 — the record never fails the build
                    _log_caught(logger)

            # SIZED AT THE STAGE'S START, FROM THE HOST AS IT IS NOW (build_streams): free
            # cores after load and other builds, free memory (cgroup, else /proc), the
            # project's min/max and the plan's part count. The choice and why are recorded on
            # the stage, so the console shows it and anyone can check it.
            stage_name = "write_tests" if tests else "implement"
            n_parts = len([p for p in packages if p.name != _parallel_build.SCAFFOLD
                           and (p.tests if tests else p.owns)])
            try:
                from . import build_streams as _streams

                with _transaction(engine) as c:
                    plan = _streams.for_stage(c, project_id, settings, packages=n_parts,
                                              exclude_run=run_id)
                    c.execute(sql(
                        "UPDATE code_task_runs SET state=jsonb_set(COALESCE(state,'{}'::jsonb), "
                        "'{streams}', COALESCE(state->'streams','{}'::jsonb) "
                        "|| jsonb_build_object(CAST(:st AS text), CAST(:p AS JSONB))), "
                        "updated_at=now() WHERE id=:id"),
                        {"st": stage_name, "p": json.dumps(plan.as_dict()), "id": run_id})
                    emit_event(c, project_id, "code_task.streams_chosen", "boss",
                               "code_task_run", run_id, {"stage": stage_name, **plan.as_dict()})
                fan = int(plan.n)
            except Exception:  # noqa: BLE001 — a sizing that fails keeps the caller's number
                _log_caught(logger)

            def _one(part_prompt: str) -> dict:
                # Each part is ONE agent: the parallelism is BOSS's, not a sub-agent's.
                return agent.run_role(part_prompt, root, model=model, parallel_agents=0)

            try:
                return _parallel_build.run_split(
                    run_role=_one, root=Path(root), base_prompt=stage_prompt, packages=packages,
                    parallel=fan, test_cmd=test_cmd, tests=tests, on_event=_event,
                    protect=protect)
            except Exception:  # noqa: BLE001 — fall back to the single session
                _log_caught(logger)
                _event("code_task.split_fell_back", {"why": "the split raised", "tests": tests})
                return None

        # THE TESTS THE BRIEF NAMES (BOSSAPP-1330): its instructions and its own plan. The test
        # author is told them, and the gate `brief_tests_written` holds the build to them.
        _named_tests = grounded_named_tests(
            _person_brief, instructions, (design or {}).get("spec"), (design or {}).get("plan"))
        # THE ITEMS A FOLLOW-UP BRIEF LISTS (BOSSAPP-1355): every one is addressed, the frozen
        # tests are only a floor. The test writer covers or excuses each; the implementer reports
        # each; a skipped one sends it back once.
        # The items of the PERSON'S brief — never an "ITEM F-…" a quoted lesson carried.
        _items = [] if _recheck else _brief_items.parse(_person_brief)
        _items_note = _brief_items.coverage_note(_items)
        if do_separate_tests:
            # STEP write tests (qa), tests only.
            _abort_if_cancelled("write_tests")
            with _transaction(engine) as c:
                _phase(c, "write_tests")

            # Whether the write_tests retry actually moved to another engine or model.
            # The operator-facing failure reads this (BOSSAPP-1032).
            _tests_escalation = {"stronger": False, "skipped": False}

            def _attempt_write_tests(escalate: bool, prior_summary: str = ""):
                """One QA/write-tests pass → (r1, test_files, test_changes|None). escalate
                requests a stronger route, or one correction on the available route
                when there is no existing suite."""
                nonlocal cost
                prompt = _qa_prompt(
                    title, instructions, criteria, test_cmd,
                    iac=iac_task, web=_web_verify, app_root=_app_id, stack_note=_stack_note,
                ) + _placed_tests_note(_placed_tpl_tests) + _brief_tests.brief_note(_named_tests) \
                    + _items_note
                prompt += ("\nFor a new app, inspect the brief for independently testable behavior. "
                           "Write tests for agreed cases even if another case needs clarification. "
                           "Do not invent an authorization policy, route, or success criterion. "
                           "Identify remaining decisions in the summary.")
                # AUGMENT, DON'T RE-AUTHOR. On a repair the prior attempt's tests are ALREADY in
                # the working tree (the retry clones the lineage branch), and the review names the
                # exact gap — e.g. "the defects are all in app.js, which no test covers". Sending
                # the from-scratch prompt made the retry re-derive a whole suite it already had:
                # ~4.6 min and ~$1 to rewrite 240 passing tests instead of covering the one hole.
                # ...or when THIS run was interrupted and resumed its own work branch. The
                # condition used to be the repair lineage alone, which was right while a
                # re-delivered run always started from an empty tree. Now that provisioning
                # restores the checkpointed branch, a same-run resume ALSO arrives with a
                # working suite already present — and sending the from-scratch prompt into that
                # tree is the exact failure this block was written to stop.
                _resumed = bool(getattr(sandbox, "resumed_from_checkpoint", False))
                if _is_repair or _resumed:
                    existing = sorted(
                        str(p.relative_to(root)) for p in root.rglob("*")
                        if p.is_file() and _is_test_path(str(p.relative_to(root)))
                        and ".git/" not in str(p.relative_to(root))
                        and verification_target.in_app_scope(str(p.relative_to(root)), _app_scope))
                    if existing:
                        # NOTE: `evidence` is not bound this early in the pipeline — the
                        # findings live in the iteration feedback carried on fctx/instructions.
                        gap = repair_tests_gap(fctx.get("feedback_history"), instructions,
                                               resumed=_resumed, named_tests=_named_tests)
                        # TWO DIFFERENT SITUATIONS, TWO DIFFERENT INSTRUCTIONS. A repair has
                        # reviewers' findings to act on. A RESUME has none: the previous
                        # attempt was killed mid-run, not judged, so there is no gap to close
                        # and telling the agent to close one would send it looking for a
                        # finding that does not exist.
                        _resume_only = _resumed and not gap.strip()
                        _listing = "\n".join(f"  - {p}" for p in existing[:40])
                        if _resume_only:
                            prompt = (
                                "This run was INTERRUPTED and has resumed. A working test "
                                "suite it already authored is present in this tree and "
                                "passes:\n" + _listing
                                + "\n\nDO NOT rewrite, re-author or delete any of them — that "
                                "work is done. Verify they still cover the task below, ADD "
                                "only what is genuinely missing, and otherwise change "
                                "nothing.\n\n"
                                f"TASK CONTEXT: {title}\n\nRun `{test_cmd}` and leave the "
                                "whole suite green. Touch as few files as possible."
                                + _brief_tests.brief_note(_named_tests) + _items_note)
                        else:
                            prompt = (
                                "This is a REPAIR iteration. A working test suite ALREADY "
                                "EXISTS in this tree and currently passes:\n" + _listing
                                + "\n\nDO NOT rewrite or re-author these tests, and do not "
                                "delete any of them. Your ONLY job is to CLOSE THE SPECIFIC "
                                "COVERAGE GAP the reviewers identified, by ADDING focused "
                                "tests (or extending an existing file where that is the "
                                "natural home).\n\n"
                                f"GAP TO CLOSE:\n{gap[:6000]}\n\n"
                                f"TASK CONTEXT: {title}\n\nRun `{test_cmd}` and leave the "
                                "whole suite green. Touch as few files as possible."
                                + _items_note)
                if escalate:
                    from .failure_words import short

                    prompt = (
                        "Your previous attempt produced no recognizable test files. Inspect the "
                        "checkout and the accepted criteria. Choose the smallest specified "
                        "observable behavior and write one executable test for it in the "
                        "project's test directory. It may fail until implementation. If the only "
                        "remaining case needs an undefined identity or authorization contract, "
                        "identify that missing decision. Never invent permissions or add a "
                        "placeholder test.\n"
                        f"Prior test-author observation: {short(prior_summary, 600) or 'none recorded'}"
                        "\n\n" + prompt
                    )
                if use_microvm:
                    before = dict(stage_routes.get("write_tests") or {})
                    override = ""
                    if escalate and not stage_router.is_smart():
                        # Fixed mode names the hard-problems engine here. The same
                        # engine and model can still make one focused correction.
                        override = str(settings.code_agent_strong_engine or "").strip()
                        strong_model = str(settings.code_agent_strong_model or "").strip() or None
                        if (override and override.lower()
                                != str(before.get("engine") or "").strip().lower()):
                            after = {"engine": override, "model": strong_model}
                        elif override:
                            after = {"engine": before.get("engine"),
                                     "model": strong_model or before.get("model")}
                        else:
                            after = before
                        moved = escalation_reached_a_stronger_lane(before, after)
                        if not moved and _app_tests:
                            _tests_escalation["skipped"] = True
                            return {"escalation": "skipped", "route": after}, [], None
                        _tests_escalation["stronger"] = moved
                    elif escalate:
                        override = _vm_escalation("write_tests", True, "no_output")
                    res = _guest_stage(
                        "write_tests", "write_tests", prompt, test_cmds=[],
                        stage_title=f"QA: author tests — {title}",
                        engine_override=override,
                    )
                    if escalate and stage_router.is_smart():
                        after = dict(stage_routes.get("write_tests") or {})
                        moved = escalation_reached_a_stronger_lane(before, after)
                        _tests_escalation["stronger"] = moved
                        _tests_escalation["skipped"] = False
                    r = {"cost_usd_micros": res.cost_usd_micros, "summary": res.summary,
                         "usage": res.usage, "model": stage_routes["write_tests"]["model"]}
                    changes = [fc for fc in res.diff if _is_test_path(fc.path)]
                    return r, [fc.path for fc in changes], changes
                set_llm_context(stage="write_tests")
                if escalate:
                    before = dict(stage_routes.get("write_tests") or {})
                    decision = _await_route(
                        "write_tests", signal="no_output", previous=before)
                    after = {"engine": decision.engine, "model": decision.model}
                    moved = escalation_reached_a_stronger_lane(before, after)
                    if not moved and _app_tests:
                        _tests_escalation["skipped"] = True
                        return {"escalation": "skipped", "route": after}, [], None
                    _tests_escalation["stronger"] = moved
                    a, m = _routed_agent("write_tests", decision)
                else:
                    a, m = _route("write_tests")
                fan = _build_fan_out(engine, project_id, settings)
                # SPLIT BY BOSS, NOT LEFT TO THE MODEL (parallel_build): a first, from-scratch
                # pass with a design partition writes each part's suite in its own session, at
                # the same time. A repair or a resume augments an existing suite: one session.
                if (fan and not escalate and not _is_repair
                        and not getattr(sandbox, "resumed_from_checkpoint", False)):
                    split = _run_split(a, m, prompt, fan, tests=True)
                    if split is not None:
                        r = split.as_role_result()
                        cost += int(r.get("cost_usd_micros") or 0)
                        return r, [fc.path for fc in sandbox.diff() if _is_test_path(fc.path)
                                   and fc.path not in _placed_tpl_tests], None
                if not fan:
                    _record_split_off(engine, project_id, run_id, settings, "write_tests")
                r = a.run_role(prompt, root, model=m, parallel_agents=fan)
                cost += int(r.get("cost_usd_micros") or 0)
                return r, [fc.path for fc in sandbox.diff() if _is_test_path(fc.path)
                           and fc.path not in _placed_tpl_tests], None

            r1, test_files, test_changes = _attempt_write_tests(escalate=False)
            # On a REPAIR the tree ALREADY holds a passing suite, so "wrote no new test files"
            # is a legitimate outcome — the augment pass may judge coverage sufficient. Escalating
            # there is actively harmful: it re-issues the FROM-SCRATCH prompt on the frontier
            # model and re-authors a suite that already exists. Measured: augment pass 7 turns /
            # 23s / $0.16, then the escalation spent 31 turns / 356s / $1.84 on opus — worse than
            # the original from-scratch run it was meant to avoid. Only escalate when the tree has
            # NO tests at all.
            _repair_with_tests = _is_repair and bool(_app_tests)
            if not test_files and _repair_with_tests:
                test_files = list(_app_tests)
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.tests_reused", "boss",
                               "code_task_run", run_id,
                               {"step": "write_tests", "reason": "repair_augment_added_no_files",
                                "existing_tests": len(_app_tests),
                                "note": "the existing suite stands as the oracle; not re-authoring"})
            if test_files and _remediation:
                # A CONFIG-ONLY CHANGE ADDS NO CONTENT-PINNING TEST (remediation_guards): a new
                # test that reads the file being fixed freezes one answer into the suite (dry
                # run 3: lumenpay_remediated_test.go). It is removed; the validator and the
                # contract tests are this change's checks.
                from . import remediation_guards as _rguards

                _pinning = _rguards.pinning_tests(root, test_files, _remediation,
                                                  preexisting=preexisting_tests)
                for _pt in _pinning:
                    try:
                        (root / _pt).unlink()
                    except OSError:
                        _log_caught(logger)
                if _pinning:
                    test_files = [p for p in test_files if p not in _pinning]
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.pinning_tests_removed", "boss",
                                   "code_task_run", run_id,
                                   {"step": "write_tests", "removed": _pinning[:20],
                                    "why": "a config-only change needs no test that pins the "
                                           "file's contents"})
            if not test_files and not _remediation:
                # Retry once with feedback while the budget and harness still permit it.
                # (A config-only change: writing no new test file is the expected outcome.)
                _stop_on_harness_failure("write_tests")
                _abort_if_cancelled("write_tests correction")
                retry_result, test_files, test_changes = _attempt_write_tests(
                    escalate=True, prior_summary=str(r1.get("summary") or ""))
                if retry_result.get("escalation") != "skipped":
                    r1 = retry_result
                with _transaction(engine) as c:
                    route = escalation_route_record(stage_routes.get("write_tests"), r1)
                    if _tests_escalation["skipped"]:
                        emit_event(c, project_id, "code_task.escalation_skipped", "boss",
                                   "code_task_run", run_id, {"step": "write_tests",
                                   "reason": "no_stronger_lane", **route})
                    else:
                        method = ("frontier_retry" if _tests_escalation["stronger"]
                                  else "same_model_correction")
                        event = ("code_task.step_escalating" if _tests_escalation["stronger"]
                                 else "code_task.step_retry")
                        action = "retry_on_frontier" if _tests_escalation["stronger"] else method
                        emit_event(c, project_id, event, "boss", "code_task_run", run_id,
                                   {"step": "write_tests", "reason": "no_test_files",
                                    "action": action, **route})
                        if test_files:
                            emit_event(c, project_id, "code_task.step_recovered", "boss",
                                       "code_task_run", run_id, {"step": "write_tests",
                                       "recovered_by": method})
            # THE ENGINE COULD NOT RUN (harness_failures): a test author whose sandbox did not
            # start, or whose organisation's policy held it to read-only, wrote nothing because
            # it COULD not. That ends the build with the harness verdict and its evidence — never
            # "no test files", and never the existing suite standing in for tests nobody could
            # write (an enterprise install, 2026-11: every command died in bubblewrap).
            _stop_on_harness_failure("write_tests")
            if not test_files and _app_tests:
                # THE APP'S OWN SUITE STANDS when the test author, given its stronger retry,
                # still judged no new test file was needed — the repair rule above, for every
                # build. Laptop 2026-11-21: "Validate tenant config with gwlint" on a Go repo
                # whose gwlint tests already cover validate/--fix wrote no file twice, and the
                # build FAILED as needs_human ("is this repo set up with a test framework?") — a
                # question about a repo that has one. The suite must still pass and every review
                # still runs; only an app with NO tests at all fails here.
                test_files = existing_suite_stands(_app_tests)
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.tests_reused", "boss",
                               "code_task_run", run_id,
                               {"step": "write_tests",
                                "reason": "author_wrote_none_existing_suite_stands",
                                "existing_tests": len(_app_tests),
                                "note": "the app's existing suite is the oracle for this build"})
            # THE TEST BUDGET, COUNTED BY BOSS (test_budget). The prompt states the cap; a suite
            # that is still over gets ONE trim turn on the test author's own warm session, and
            # what remains over is recorded on the build, never passed silently.
            if test_files and not use_microvm:
                _cap = test_budget(criteria, get_llm_context().get("test_budget"))
                # ONLY WHAT THIS BUILD WROTE, IN ITS APP (budget_files): crun_37f4ccef counted the
                # repo's 735 pre-existing cases of other apps against a budget of 20, and the
                # trim turn was told to delete them.
                _own_tests = budget_files(test_files, preexisting_tests,
                                          placed=_placed_tpl_tests, scope=_app_scope)
                _written = count_test_cases(root, _own_tests)
                _tb: dict = {"budget": _cap, "written": _written}
                if _written > _cap and (r1 or {}).get("session_id"):
                    try:
                        set_llm_context(stage="write_tests")
                        _a_tb, _m_tb = _route("write_tests")
                        _rt = _a_tb.run_role(_test_budget_trim_prompt(_written, _cap, _own_tests),
                                             root, model=(r1 or {}).get("model") or _m_tb,
                                             resume_session_id=r1["session_id"])
                        cost += int(_rt.get("cost_usd_micros") or 0)
                        if "TEST PLAN:" in str(_rt.get("summary") or ""):
                            r1 = {**r1, "summary": _rt["summary"]}
                        _kept = [p for p in test_files if p not in _own_tests]
                        _own_tests = budget_files(
                            [fc.path for fc in sandbox.diff() if _is_test_path(fc.path)],
                            preexisting_tests, placed=_placed_tpl_tests, scope=_app_scope)
                        test_files = _kept + [p for p in _own_tests if p not in _kept]
                        _tb["after_trim"] = count_test_cases(root, _own_tests)
                    except Exception:  # noqa: BLE001 — an untrimmed suite is recorded below
                        _log_caught(logger)
                _tb["over"] = int(_tb.get("after_trim", _written)) > _cap
                with _transaction(engine) as c:
                    c.execute(sql(
                        "UPDATE code_task_runs SET state=jsonb_set(COALESCE(state,'{}'::jsonb), "
                        "'{test_budget}', CAST(:t AS JSONB)), updated_at=now() WHERE id=:id"),
                        {"t": json.dumps(_tb), "id": run_id})
                    emit_event(c, project_id, "code_task.test_budget", "boss", "code_task_run",
                               run_id, _tb)
            # QA'S TESTS PASS THE APP'S OWN TYPECHECK AND LINT BEFORE THEY ARE FROZEN: one QA
            # turn on exactly the lines that fail, while QA may still edit them.
            _qa_static = _qa_static_check([p for p in test_files if p not in _placed_tpl_tests])
            if _qa_static:
                with _transaction(engine) as c:
                    _phase(c, "write_tests")
                    emit_event(c, project_id, "code_task.qa_static_fix", "boss", "code_task_run",
                               run_id, {"findings": _qa_static[:20], "count": len(_qa_static)})
                try:
                    set_llm_context(stage="write_tests")
                    _a_qs, _m_qs = _route("write_tests")
                    _rq = _a_qs.run_role(
                        _qa_static_fix_prompt(_qa_static), root,
                        model=(r1 or {}).get("model") or _m_qs,
                        resume_session_id=(r1 or {}).get("session_id"))
                    cost += int(_rq.get("cost_usd_micros") or 0)
                    test_files = list(dict.fromkeys(
                        list(test_files) + [fc.path for fc in sandbox.diff()
                                            if _is_test_path(fc.path)
                                            and fc.path not in _placed_tpl_tests]))
                    _left = _qa_static_check(
                        [p for p in test_files if p not in _placed_tpl_tests])
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.qa_static_fixed", "boss",
                                   "code_task_run", run_id,
                                   {"before": len(_qa_static), "after": len(_left),
                                    "left": _left[:10]})
                except Exception:  # noqa: BLE001 — the gate still judges what QA left
                    _log_caught(logger)
            if not test_files:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.step_exhausted", "boss",
                               "code_task_run", run_id,
                               {"step": "write_tests",
                                "reason": ("no_test_files_after_escalation"
                                           if _tests_escalation["stronger"]
                                           else "no_test_files_after_same_model_correction"
                                           if not _remediation else "no_test_files")})
                    _release(budget, c, project_id, reservation_id, "no independent tests authored", run_id=run_id)
                _rescue_pr("the test author produced no test files")
                # WHAT WAS OBSERVED, for the sentence: the author's last words and what it did
                # change (the harness verdict was checked first, _stop_on_harness_failure).
                try:
                    _author_changed = [fc.path for fc in sandbox.diff()]
                except Exception:  # noqa: BLE001 — the sentence says what it can
                    _log_caught(logger)
                    _author_changed = []
                with _transaction(engine) as c:
                    return _fail(
                        c, run_id, project_id,
                        write_tests_exhausted_message(
                            stronger_lane=_tests_escalation["stronger"],
                            same_lane_retry=not _tests_escalation["skipped"] and not _remediation,
                            last_words=str((r1 or {}).get("summary") or ""),
                            changed=_author_changed),
                        failure_class="needs_human", reason_code="no_test_files")
            if use_microvm:
                # Commit ONLY test files — anything else the QA role wrote is discarded.
                _commit_stage(test_changes or [], f"governed: tests-first (qa) — {title[:60]}")
                _replan_microvm()
            else:
                _checkpoint("write_tests")
            _mark_stage_done("write_tests")
            if not use_microvm:
                # The placed template tests are frozen with QA's own.
                test_files = list(test_files) + [p for p in _placed_tpl_tests
                                                 if p not in test_files]
                tests_before = _hash_files(root, test_files)
                # Snapshot the frozen tests so a tamper-then-retry starts from clean tests
                # (the repair loop restores them before re-invoking the implementer).
                tests_orig = _bytes_snapshot(root, test_files)   # byte-exact (binary fixtures)
                # RED FIRST (red_first): the tree is the faulty code plus QA's new tests, and
                # nothing of the fix exists yet. A brief that says the regression test FAILS
                # on the faulty release is proven here, never taken on trust.
                if (red_first.demanded(criteria) and not _is_repair
                        and not getattr(sandbox, "resumed_from_checkpoint", False)):
                    try:
                        _rf = red_first.record(_run_verify(record=False),
                                               [p for p in test_files
                                                if p not in _placed_tpl_tests])
                        with _transaction(engine) as c:
                            c.execute(sql(
                                "UPDATE code_task_runs SET state=jsonb_set(COALESCE(state,"
                                "'{}'::jsonb), '{red_first}', CAST(:t AS JSONB)), "
                                "updated_at=now() WHERE id=:id"),
                                {"t": json.dumps(_rf), "id": run_id})
                            emit_event(c, project_id, "code_task.red_first", "boss",
                                       "code_task_run", run_id,
                                       {k: _rf[k] for k in ("failed", "reproduces", "failing",
                                                            "word", "exit_code")})
                    except StackUnsupportedError:
                        raise
                    except Exception:  # noqa: BLE001 — unproven, never a failed build
                        _log_caught(logger)

        # STEP implement — with an optional evidence-fed REPAIR LOOP (VAG Phase 3).
        # The verification bar is FROZEN: QA's tests are never edited, and the frontier
        # review panel below still judges independently. Each retry re-runs only the cheap
        # executable check (the test command) and feeds the implementer the CONCRETE failure
        # (failing test output, a tamper notice, or "no implementation"). Retries can earn a
        # pass but never soften the gate. 0 retries == the pre-Phase-3 single pass.
        _abort_if_cancelled("implement")
        with _transaction(engine) as c:
            _phase(c, "implement")
        base_impl_prompt = (_impl_prompt(
                                title, instructions, test_files, test_cmd, criteria=criteria,
                                iac=iac_task, ui=ui_task, app_root=_app_id)
                            if do_separate_tests
                            else _solo_prompt(
                                title, instructions, criteria, test_cmd,
                                iac=iac_task, web=_web_verify, app_root=_app_id)) + _stack_note \
            + _placed_tests_note(_placed_tpl_tests) \
            + (_test_plan_note((locals().get("r1") or {}).get("summary", ""))
               if do_separate_tests else "") \
            + _brief_items.checklist_note(_items)
        max_repair = 0 if _recheck else max(0, min(5, int(
            spec.get("repair_retries", settings.code_repair_max_retries) or 0)))
        repair_attempts = 0
        repair_log: list[dict] = []
        evidence_text = ""
        impl_session_id = None  # resume-based repair (cache reuse)
        r2 = {"cost_usd_micros": 0, "summary": "", "usage": {}, "model": None}
        impl_files: list[str] = []
        tests_passed = False
        test_exit_code = None
        # Escalate-recover (E4): the OSS lane gets attempts 0..max_repair; if the frozen
        # tests still don't pass, take ONE final attempt on the FRONTIER engine before handing
        # a failing result to the gate. A cheap implementer shouldn't sink an otherwise-sound
        # task when a stronger model can pass the same frozen tests — reliability over cost.
        escalated_recovered = False
        # A "FRONTIER RETRY" ON THE SAME MODEL IS JUST ANOTHER COLD PASS. The Notes Lite check
        # (crun_3a39cd19) escalated implement from claude-sonnet-5 to claude-sonnet-5: six cold
        # minutes that changed nothing the warm fix round below could not. Escalate only when it
        # reaches a different engine or model.
        _esc_route: list = []   # the escalated route, resolved once when it is first needed
        _warm_fix = [False]     # the final attempt is a warm fix on the same model, not a "frontier" one
        # FAIL FAST: THE IMPLEMENT STAGE HAS A WALL-TIME BUDGET (build_implement_budget_minutes,
        # default 25), fix round and continuations included. Past it no new session starts, a
        # running one is ended (code_agent caps its timeout at the deadline), and the build fails
        # with its failing tests listed. The job's own timeout stays as the backstop.
        # THE BUDGET FITS THE CHANGE (stage_time_budget, G18): the configured minutes cover a
        # small change; a design naming more files or work packages gets more, bounded.
        from . import stage_time_budget as _stage_time

        _impl_budget_base_s = _implement_budget_seconds(engine, project_id, settings)
        _impl_change = _stage_time.planned_change(design)
        _impl_budget_s = _stage_time.scaled_budget_seconds(_impl_budget_base_s, **_impl_change)
        if _impl_budget_s != _impl_budget_base_s:
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.stage_budget_scaled", "boss",
                           "code_task_run", run_id,
                           {"stage": "implement", "base_minutes": _impl_budget_base_s // 60,
                            "budget_minutes": _impl_budget_s // 60, **_impl_change})
        # A STAGE THAT IS WORKING GETS MORE TIME (stage_time_budget.may_extend): an extension
        # moves the deadlines (and the budget, so the stage's start stays put); counted here.
        _impl_extensions = [0]
        _impl_deadline = (time.time() + _impl_budget_s) if _impl_budget_s else None
        # THE WARM FIX HAS ITS OWN SLICE (implement_work_deadline): the attempts before it stop
        # WARM_FIX_RESERVE_SECONDS early, so the budget can no longer cut off the one turn
        # that fixes the failing tests on a warm session.
        _impl_work_deadline = implement_work_deadline(_impl_deadline, _impl_budget_s)
        _warm_fix_ran = [False]
        # WHEN THE STAGE'S CLOCK STARTED (the `since` its deadline is extended from): a model-slot wait
        # before the first session reads its deadline is queue time too (BOSSAPP-1450).
        set_llm_context(stage_deadline=_impl_work_deadline,
                        stage_deadline_since=(_impl_deadline - _impl_budget_s)
                        if _impl_deadline is not None else None)

        def _impl_over_budget(final: bool = False) -> bool:
            nonlocal _impl_deadline, _impl_work_deadline, _impl_budget_s
            dl = _impl_deadline if (final or _warm_fix_ran[0]) else _impl_work_deadline
            # BOSSAPP-814 seam: time parked at the MCP gateway for a person is not spent.
            from . import stage_clock
            if dl is None:
                return False
            # Parks unreadable: not over budget within the grace, then judged on the last pause
            # read (stage_clock.extended_or_last; None = judge nothing now).
            limit = stage_clock.extended_or_last(run_id, dl, since=_impl_deadline - _impl_budget_s)
            if limit is None or time.time() < limit:
                return False
            try:
                with _transaction(engine) as c:
                    from . import run_liveness as _liveness

                    quiet_for = _liveness.seconds_since_activity(c, run_id)
            except Exception:  # noqa: BLE001 — unreadable activity: no extension
                _log_caught(logger)
                quiet_for = None
            if not _stage_time.may_extend(seconds_since_activity=quiet_for,
                                          extensions_used=_impl_extensions[0]):
                return True
            _impl_extensions[0] += 1
            _impl_deadline += _stage_time.EXTENSION_SECONDS
            _impl_budget_s += _stage_time.EXTENSION_SECONDS
            if _impl_work_deadline is not None:
                _impl_work_deadline += _stage_time.EXTENSION_SECONDS
            set_llm_context(stage_deadline=_impl_deadline if (final or _warm_fix_ran[0])
                            else _impl_work_deadline)
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.stage_extended", "boss", "code_task_run",
                           run_id, {"stage": "implement",
                                    "added_minutes": _stage_time.EXTENSION_SECONDS // 60,
                                    "extension": _impl_extensions[0],
                                    "last_activity_seconds_ago": int(quiet_for or 0)})
            return False

        def _within_budget(call, model):
            """A session the deadline ended is a finished attempt (its tests then run), not a
            pipeline error."""
            try:
                return call()
            except RuntimeError as exc:
                if not (_impl_over_budget() and "timed out" in str(exc)):
                    raise
                _log_caught(logger)
                return {"summary": "(the implement stage reached its time limit)",
                        "cost_usd_micros": 0, "usage": {}, "model": model, "session_id": None}

        _cost_extra = [0]

        def _install_until_it_passes(agent, model, session_id, stage: str):
            """EDIT -> BOSS'S EXACT INSTALL -> REPEAT, IN THE SAME WARM SESSION, BEFORE ANY GATE.
            A failed install goes straight back to the session that wrote the tree, with npm's
            error and one instruction, and BOSS installs again after every reply, until it passes,
            the rounds run out or the implement budget ends. So the agent cannot hand off a
            workspace BOSS cannot install (HelpDesk AI: crun_6eaa478dc33a42c6bdb7 and its retry
            crun_1fdfea1c9c904a8083dd each fixed one conflict after BOSS's last check). Returns
            the session id to continue with."""
            sid = [session_id]

            def _emit(kind, data):
                with _transaction(engine) as c:
                    emit_event(c, project_id, kind, "boss", "code_task_run", run_id,
                               {"stage": stage, **data})

            def _ask(prompt) -> bool:
                if not sid[0]:
                    return False
                try:
                    rc = agent.run_role(prompt, root, model=model, resume_session_id=sid[0])
                except Exception:  # noqa: BLE001 — the verify that follows names the failure
                    _log_caught(logger)
                    return False
                _cost_extra[0] += int(rc.get("cost_usd_micros") or 0)
                sid[0] = rc.get("session_id") or sid[0]
                return True

            verification_target.install_rounds(_install_check, _ask,
                                               over_budget=_impl_over_budget, emit=_emit)
            return sid[0]

        def _remember_impl_session(agent, model) -> None:
            """The implement session that wrote this run's tree, on the run row
            (state.impl_session): what a repair child of this lineage resumes
            (carried_implement_session) instead of cold-starting — BOSSAPP-1001. Recorded with
            the engine and model the session ran on, so the child resumes only the SAME route.
            Best-effort bookkeeping, never fatal; reads the enclosing impl_session_id."""
            if not impl_session_id:
                return
            try:
                rec = {"session_id": str(impl_session_id),
                       "engine": str(getattr(agent, "engine", "") or ""),
                       "model": str(model or ""),
                       "native": not str(impl_session_id).startswith(SESSION_PREFIX)}
                with _transaction(engine) as c:
                    c.execute(sql(
                        "UPDATE code_task_runs SET state=jsonb_set(COALESCE(state,'{}'::jsonb), "
                        "'{impl_session}', CAST(:s AS JSONB)), updated_at=now() WHERE id=:id"),
                        {"s": json.dumps(rec), "id": run_id})
            except Exception:  # noqa: BLE001 — bookkeeping never fails a run
                _log_caught(logger)

        test_arbitrations: list[dict] = []  # CODE_WRONG/TEST_WRONG rulings on failing tests

        # The arbiter runs when implement tests fail, before `if do_review` assigns the
        # review clone. Until then the tree under test is `root`. Leaving this unbound was
        # a NameError on every failing implement, so the arbiter never ruled and never
        # failed closed (BOSSAPP-967). The review block below rebinds it when it exists.
        review_root = root

        def _arbitrate_tests(test_output: str, round_i) -> str:
            """TEST ARBITRATION: before an implementer chases the oracle, establish that the
            oracle is right. An over-specified test is unsatisfiable, and every round spent
            against it is wasted. A `test_wrong` ruling goes to the test-author lane ONLY (never
            the implementer's session, so `coder_did_not_edit_tests` keeps meaning). Returns the
            ruling. One function for the warm round and the same-model warm fix of implement."""
            nonlocal cost
            with _transaction(engine) as c:
                _phase(c, "test_arbitration")
            # The arbiter is ledgered under its OWN stage (BOSSAPP-998): booked as review_code
            # it overstated review spend and made arbiter spend invisible. It still RUNS on the
            # review_code route (same reviewer lane), and _route stamps that route_id on the
            # context, so the row keeps its route.
            set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id,
                            run_id=run_id, stage="test_arbitration")
            a_arb, m_arb = _route("review_code")
            r_arb = a_arb.run_role(
                _test_arbiter_prompt(
                    title, criteria, instructions=instructions, test_output=test_output,
                    change=_render_change_for_review(
                        {fc.path: fc.content for fc in sandbox.diff()})),
                review_root, read_only=True, model=m_arb)
            cost += int(r_arb.get("cost_usd_micros") or 0)
            ruling, target = _parse_arbiter(r_arb.get("summary", ""))
            test_arbitrations.append({
                "round": round_i, "ruling": ruling, "target": target,
                "rationale": (r_arb.get("summary") or "")[:1200]})
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.test_arbitration", "boss",
                           "code_task_run", run_id,
                           {"round": round_i, "ruling": ruling, "target": target})
            if ruling == "test_wrong":
                with _transaction(engine) as c:
                    _phase(c, "write_tests")
                set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id,
                                run_id=run_id, stage="write_tests")
                a_ta, m_ta = _route("write_tests")
                r_ta = a_ta.run_role(
                    _test_amend_prompt(criteria, target, r_arb.get("summary", "")),
                    root, model=m_ta)
                cost += int(r_ta.get("cost_usd_micros") or 0)
            return ruling

        _budget_exhausted = [False]
        _warm_fix_attempted = [False]
        _warm_context_tokens = [0]
        baseline_record = None
        # ONE CAP (implement_attempts), the escalation included; another round and a pricier
        # model only for a failure the change caused (failure_caused).
        _caused = [True]
        for attempt in range(implement_attempts(max_repair)):
            _impl_ran[0] = True
            baseline_record = None
            if _warm_fix[0] and attempt:
                # This attempt IS the warm fix: it runs in the reserved slice.
                _warm_fix_ran[0] = True
                set_llm_context(stage_deadline=_impl_deadline)
            escalate_impl = (attempt == max_repair and attempt > 0 and _caused[0]
                             and not _warm_fix[0])
            if escalate_impl and not use_microvm and impl_session_id and not _warm_fix_attempted[0]:
                # BOSSAPP-780: always run a same-model warm fix round with failing tests BEFORE
                # paying for a cold model switch that throws away the prompt cache.
                _warm_fix[0] = True
                _warm_fix_ran[0] = True
                escalate_impl = False
                set_llm_context(stage_deadline=_impl_deadline)
            if escalate_impl:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.step_escalating", "boss",
                               "code_task_run", run_id,
                               {"step": "implement", "reason": "tests_not_passing_on_oss",
                                "action": "retry_on_frontier", "attempt": attempt})
            # `attempt` counts IN-RUN repair passes, so a CROSS-RUN retry starts at 0 and used to
            # receive the full build prompt — "implement the task" — telling an agent whose working
            # tree already contains a finished 2,300-line app to build it. The only hint otherwise
            # was the iteration-feedback text buried in `instructions`. A repair must PATCH what is
            # there, not re-derive it, so a cross-run retry is treated as a repair from its first
            # pass, carrying the reviewers' findings as the concrete evidence to fix.
            # STAGE-BOUNDARY STEERING: fold in anything the operator sent while this run has
            # been executing, so a wrong direction costs one stage instead of the whole run.
            _steer = take_pending_guidance(
                engine, run_id, stage="implement" if do_separate_tests else "solo")
            if _steer:
                base_impl_prompt = base_impl_prompt + _guidance_block(_steer)
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.steered", "operator",
                               "code_task_run", run_id,
                               {"stage": "implement", "count": len(_steer),
                                "guidance": [i.get("text", "")[:200] for i in _steer]})
            _cross_run_repair = _is_repair and attempt == 0
            if attempt == 0 and not _cross_run_repair:
                impl_prompt = base_impl_prompt
                _iref = getattr(sandbox, "integration_ref", None)
                # Emit it either way, so the next failure is diagnosable instead of guessable.
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.integration_ref", "boss",
                               "code_task_run", run_id,
                               {"ref": _iref,
                                "error": getattr(sandbox, "integration_fetch_error", None),
                                "available": bool(_iref)})
                if _iref:
                    impl_prompt = impl_prompt + (
                        f"\n\n=== INTEGRATION BRANCH AVAILABLE ===\n"
                        f"`{_iref}` is fetched in this repo and holds work merged since this "
                        "branch was cut. If your task refers to code you cannot find, it is "
                        f"probably there: inspect it with `git show {_iref}:<path>` or "
                        f"`git diff HEAD..{_iref} --stat`.\n"
                        "TO BRING IT IN, DO NOT COMMIT. BOSS detects your work as UNCOMMITTED "
                        "changes in the tree (`git add -A; git diff --cached`), so anything you "
                        "commit yourself becomes INVISIBLE to it and is dropped from the PR. "
                        f"Use `git merge --no-commit --no-ff {_iref}` (leaves changes staged), "
                        f"or `git checkout {_iref} -- <paths>` for specific files. Resolve any "
                        "conflicts, leave everything staged/uncommitted, and keep BOTH sides' "
                        "functionality unless told otherwise.")
            else:
                _ev = evidence_text
                if _cross_run_repair and not (_ev or "").strip():
                    # THE WHOLE ITERATION FEEDBACK, not only the note: the person's note, the
                    # previous attempt's failing gates and verify output tail
                    # (code_task_service.previous_failure_block) and the reviewers' findings.
                    _hist = fctx.get("feedback_history") or [{}]
                    _ev = ((instructions.split("=== ITERATION FEEDBACK", 1)[-1]
                            .split("\n", 1)[-1].strip()
                            if "=== ITERATION FEEDBACK" in instructions else "")
                           or _hist[-1].get("fix_note")
                           or "(see the iteration feedback in the task instructions)")
                impl_prompt = _repair_prompt(base_impl_prompt, _ev, max(1, attempt))
                _repair_evidence = _ev
            if use_microvm:
                res2 = _guest_stage(
                    "implement", "implement" if do_separate_tests else "solo", impl_prompt,
                    test_cmds=list(verify_commands),
                    stage_title=f"SE: implement — {title}" + (f" (repair {attempt})" if attempt else ""),
                    engine_override=_vm_escalation("implement", escalate_impl, "final_attempt"))
                r2 = {"cost_usd_micros": res2.cost_usd_micros, "summary": res2.summary,
                      "usage": res2.usage, "model": stage_routes["implement"]["model"]}
                if do_separate_tests:
                    # The guest cloned the committed tests: any test file in ITS diff means
                    # the implementer edited a test — the tamper condition.
                    tests_untouched = not any(_is_test_path(fc.path) for fc in res2.diff)
                    impl_changes = [fc for fc in res2.diff if not _is_test_path(fc.path)]
                    tampered = [fc.path for fc in res2.diff if _is_test_path(fc.path)]
                else:  # tier 0: one agent wrote code + tests, commit both
                    test_files = [fc.path for fc in res2.diff if _is_test_path(fc.path)]
                    impl_changes = list(res2.diff)
                    tampered = []
                # Commit ONLY non-test changes (tamper edits are discarded); the next retry
                # VM re-clones the frozen tests + this attempt's committed impl from the branch.
                _commit_stage(impl_changes, f"governed: implement (SE) — {title[:60]}"
                              + (f" [repair {attempt}]" if attempt else ""),
                              deleted=[p for p in getattr(res2, "deleted", None) or []
                                       if not _is_test_path(p)])
                _replan_microvm()
                if not use_microvm:
                    _checkpoint("implement" + (f"-repair{attempt}" if attempt else ""))
                # Same reason as the design above: state was only written at the END, so a
                # spend-limit kill lost the record of WHICH files this task built — which is
                # exactly what the preview resolver needs to pick the right app.
                try:
                    with _transaction(engine) as c:
                        c.execute(sql(
                            "UPDATE code_task_runs SET state=COALESCE(state,'{}'::jsonb) "
                            "|| jsonb_build_object('impl_files', CAST(:f AS JSONB)), "
                            "updated_at=now() WHERE id=:id"),
                            {"f": json.dumps([p for p in accumulated
                                              if not _is_test_path(p)]), "id": run_id})
                except Exception:  # noqa: BLE001 — bookkeeping never fails a run
                    _log_caught(logger)
                    pass
                if not attempt:
                    _mark_stage_done("implement")
                impl_files = [p for p in accumulated if not _is_test_path(p)]
                # Authoritative verification: the guest RUNNER (our code, in-VM) executed the
                # test command after the agent stopped — that in-VM result is the verdict.
                with _transaction(engine) as c:
                    _phase(c, "run_tests")
                tests_passed = bool(res2.tests_passed)
                test_exit_code = res2.tests[0].exit_code if res2.tests else None
                fail_output = (res2.tests[0].stdout if res2.tests else "") or ""
                if not tests_passed:
                    # A refused loopback connect, named (app_runtime_contract, Phase 0b-C).
                    fail_output = _contract_refused(fail_output)
            else:
                set_llm_context(stage="implement" if do_separate_tests else "solo")
                _prev_route = dict(stage_routes.get("implement") or {})
                _route_kw = {
                    "warm_context_tokens": _warm_context_tokens[0] if impl_session_id else 0,
                    "warm_fix_attempted": _warm_fix_attempted[0],
                    "current_effort": _prev_route.get("effort")
                    or getattr(settings, "build_effort_writing", None),
                }
                a, m = ((tuple(_esc_route) if _esc_route
                         else _route_escalated("implement", **_route_kw))
                        if escalate_impl else _route("implement", **_route_kw))
                # Resume-based repair: continue the implementer's own session so the
                # repair rides the warm prompt cache (task context + its prior work are
                # cache READS, not fresh ingestion). Escalated attempts stay cold —
                # different model, fresh eyes. Cold full-prompt fallback if resume fails.
                # A session is never switched to another model mid-flight: a route that
                # moved (the router escalated after repeated failures) starts cold too.
                _same_route = (_prev_route.get("engine"), _prev_route.get("model")) == (
                    stage_routes["implement"].get("engine"), stage_routes["implement"].get("model"))
                resume_sid = impl_session_id if (attempt and not escalate_impl
                                                 and _same_route) else None
                if attempt and not _same_route:
                    # BOSSAPP-780: escalate WITH EVIDENCE, not cold/blind — hand the stronger
                    # model the failing tests, the current implementation diff, and any prior
                    # review findings so it does not re-derive from scratch.
                    from .model_router.escalation import build_escalation_handoff

                    try:
                        _diff_text = _render_change_for_review(
                            {fc.path: fc.content for fc in sandbox.diff()})
                    except Exception:  # noqa: BLE001
                        _diff_text = ""
                    _handoff = build_escalation_handoff(
                        failing_tests=_repair_evidence if attempt else "",
                        diff=_diff_text,
                        prior_attempts=attempt,
                        prior_model=str(_prev_route.get("model") or _prev_route.get("engine") or ""),
                        signal="tests_failed",
                    )
                    impl_prompt = _repair_prompt(base_impl_prompt, _handoff, max(1, attempt))
                # A CROSS-RUN REPAIR RESUMES THE PARENT ATTEMPT'S SESSION (BOSSAPP-1001). The
                # child's first pass IS the repair, and the parent's implement session already
                # holds the task, the repo and its own work warm — a cold start here re-paid the
                # CLI preamble plus full repo re-onboarding every round (audit BOSSAPP-997).
                # Same role only, same engine+model only, native sessions only
                # (carried_implement_session); anything else keeps today's cold start.
                _carried_resume = False
                if resume_sid is None and _cross_run_repair and not escalate_impl:
                    resume_sid = carried_implement_session(
                        fctx, agent=a, model=m,
                        stage="implement" if do_separate_tests else "solo")
                    _carried_resume = bool(resume_sid)
                if resume_sid:
                    try:
                        r2 = a.run_role(
                            (_cross_run_resume_prompt(
                                _repair_evidence + _brief_items.checklist_note(_items),
                                max(1, attempt))
                             + (_guidance_block(_steer) if _steer else "")
                             if _carried_resume
                             else _repair_resume_prompt(evidence_text, attempt)), root,
                            model=m, resume_session_id=resume_sid)
                        _warm_fix_attempted[0] = True
                        if _carried_resume:
                            _from = (fctx.get("resume_implement_session") or {}).get("from_run")
                            with _transaction(engine) as c:
                                emit_event(c, project_id, "code_task.implement_session_resumed",
                                           "boss", "code_task_run", run_id,
                                           {"from_run": _from, "session_id": resume_sid,
                                            # The engine's word, not BOSS's: a resume an engine
                                            # quietly answered with a NEW session shows here and
                                            # in the ledger's session ids.
                                            "reused": r2.get("session_id") == resume_sid})
                    except Exception:
                        _log_caught(logger)
                        if _carried_resume:
                            # HONESTY RULE: a failed resume (expired session, engine error)
                            # falls back to the cold start it does today — the degradation
                            # re-adds only the old cost, and says so.
                            try:
                                with _transaction(engine) as c:
                                    emit_event(c, project_id,
                                               "code_task.implement_resume_fell_back", "boss",
                                               "code_task_run", run_id,
                                               {"from_run": (fctx.get("resume_implement_session")
                                                             or {}).get("from_run"),
                                                "why": "the engine could not resume the parent "
                                                       "attempt's session; cold start instead"})
                            except Exception:  # noqa: BLE001 — the fallback still runs
                                _log_caught(logger)
                        if _impl_over_budget():
                            r2 = {"summary": "(the implement stage reached its time limit)",
                                  "cost_usd_micros": 0, "usage": {}, "model": m,
                                  "session_id": None}
                        else:
                            r2 = a.run_role(impl_prompt, root, model=m,
                                            parallel_agents=_build_fan_out(engine, project_id,
                                                                           settings))
                else:
                    # The first implement fans out (build_speed); a repair resumed on its own
                    # session stays one agent: it is a focused fix, not parallel volume.
                    fan = _build_fan_out(engine, project_id, settings)
                    split = None
                    if not fan and attempt == 0:
                        _record_split_off(engine, project_id, run_id, settings, "implement")
                    if fan and attempt == 0 and not escalate_impl:
                        # SPLIT BY BOSS (parallel_build), after the tamper snapshot: no part
                        # may touch QA's frozen tests even inside the paths it owns.
                        _frozen = set(test_files or []) if do_separate_tests else set()
                        split = _run_split(a, m, impl_prompt, fan, tests=False,
                                           protect=(lambda rel: rel in _frozen))
                    r2 = (split.as_role_result() if split is not None
                          else _within_budget(lambda: a.run_role(impl_prompt, root, model=m,
                                                                 parallel_agents=fan), m))
                impl_session_id = r2.get("session_id") or impl_session_id
                cost += int(r2.get("cost_usd_micros") or 0)
                # FINISH THE WORK BEFORE JUDGING IT. The implementer hitting its turn cap
                # returns a PARTIAL change, and the pipeline used to hand that half-built diff
                # straight to the reviewers — who correctly found it wanting, which triggered a
                # full from-scratch repair that hit the same cap again. Measured on one small
                # feature: implement ran 41/40 turns twice, and the run spent 28 sessions /
                # 96 model-minutes / $39 without ever finishing the feature.
                # Resuming the implementer's OWN session continues the work on a warm cache
                # (its prior turns are cache reads, not fresh ingestion), which is both far
                # cheaper and far faster than re-deriving the change from zero.
                _cont = 0
                _max_cont = max(0, int(getattr(settings, "code_impl_max_continuations", 3) or 3))
                while (check_is_inconclusive(r2.get("summary", ""))
                       and _cont < _max_cont and impl_session_id and not _impl_over_budget()):
                    _cont += 1
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.implement_continued", "boss",
                                   "code_task_run", run_id,
                                   {"continuation": _cont, "of": _max_cont,
                                    "reason": "implementer hit its turn cap — resuming its own "
                                              "session to finish, not judging a partial change"})
                    try:
                        rc = a.run_role(
                            "Your previous turn ended because you reached your turn or spend "
                            "limit, not because the work was done. CONTINUE from exactly where you stopped and "
                            "FINISH the task. Do not restart or re-plan. When the change is "
                            "complete and the tests pass, end with a summary of what you changed.",
                            root, model=m, resume_session_id=impl_session_id,
                            max_turns=int(getattr(settings, "code_agent_max_turns", 40) or 40))
                    except Exception:
                        _log_caught(logger)
                        break
                    cost += int(rc.get("cost_usd_micros") or 0)
                    impl_session_id = rc.get("session_id") or impl_session_id
                    r2 = {**r2, "summary": (rc.get("summary") or r2.get("summary", ""))}
                # BOSS's own install passes before the hand-off is judged (or the rounds end).
                impl_session_id = _install_until_it_passes(a, m, impl_session_id, "implement")
                _remember_impl_session(a, m)
                cost += _cost_extra[0]
                _cost_extra[0] = 0
                # A FIX ROUND'S REQUIRED INPUTS (BOSSAPP-948, local_review.fix_brief): the brief
                # numbered a person's line comments; the implementer's RESPONSE lines become its
                # reply on each thread (Fixed with the commit, or Disputed with a reason).
                _required_human = [rc_ for rc_ in _open_operator_comments(engine, run_id, project_id)
                                   if str(getattr(rc_, "ref", "") or "").startswith("lcc_")]
                if _required_human:
                    _record_comment_responses(
                        engine, run_id, project_id,
                        review_comments.implementer_order(_required_human),
                        r2.get("summary") or "", round_i=attempt,
                        changed_files=[fc.path for fc in sandbox.diff()])
                if do_separate_tests:
                    tests_untouched = tests_before == _hash_files(root, test_files)
                    tampered = [p for p in test_files
                                if _hash_files(root, [p])[p] != tests_before.get(p)]
                else:  # tier 0: the implementer wrote the tests too
                    test_files = [fc.path for fc in sandbox.diff() if _is_test_path(fc.path)]
                    tampered = []
                if _remediation:
                    # BOSS'S OWN EDITS TO THE FILE COME FIRST: the gate verifies the tree that
                    # ships, never one BOSS changes after it (_shape_remediation_tree).
                    try:
                        _shape_remediation_tree(engine, run_id, root, _remediation, sandbox)
                    except Exception:  # noqa: BLE001 — the fidelity check below shapes it again
                        _log_caught(logger)
                impl_files = [fc.path for fc in sandbox.diff() if not _is_test_path(fc.path)]
                # Authoritative verification — BOSS runs the tests itself.
                with _transaction(engine) as c:
                    _phase(c, "run_tests")
                test_result = _run_verify()
                tests_passed = bool(test_result.ok)
                test_exit_code = test_result.exit_code
                fail_output = ((test_result.stdout or "") + (test_result.stderr or ""))
                if not tests_passed:
                    fail_output = _contract_refused(fail_output)

            if _steer:
                # The guidance this pass read, answered in the build's conversation with what the
                # pass changed (build_conversation.guidance_applied).
                try:
                    _steer_files = list(dict.fromkeys([*impl_files, *(test_files or [])]))
                except NameError:  # no tests listed on this path
                    _steer_files = list(impl_files)
                report_guidance_applied(
                    engine, run_id, _steer, "implement" if do_separate_tests else "solo",
                    _steer_files)
            # Executable gate for handing this attempt to the frontier panel: an
            # implementation exists, the tests were untouched, and they pass. Anything else
            # is repairable with concrete feedback (a plain test failure, a tamper, or an
            # empty implementation) — the mutation/review panel is NOT re-run per retry.
            # L1 baseline-aware verification: a failing test that also fails on the base commit
            # (pre_existing) or errors before any assertion ran (environment) is never the
            # change's fault — the gate decides on caused failures only, and a round is never
            # spent chasing a failure the change did not introduce.
            if not tests_passed and impl_files and tests_untouched:
                try:
                    baseline_record = classify_against_base(
                        project_id=project_id, root=root, base_branch=base_branch,
                        test_cmd=test_cmd, fail_output=fail_output,
                        cwd_rel=last_verify_cwd or ".", engine=engine)
                except Exception:  # noqa: BLE001 — baseline classification never blocks a build
                    _log_caught(logger)
                    baseline_record = None
                if baseline_record is not None:
                    with _transaction(engine) as c:
                        c.execute(sql(
                            "UPDATE code_task_runs SET state=jsonb_set(COALESCE(state,'{}'::jsonb), "
                            "'{baseline}', CAST(:b AS JSONB)), updated_at=now() WHERE id=:id"),
                            {"b": json.dumps(baseline_record.as_dict()), "id": run_id})
                        emit_event(c, project_id, "code_task.baseline_classified", "boss",
                                   "code_task_run", run_id,
                                   {"attempt": attempt, "caused": len(baseline_record.caused),
                                    "pre_existing": len(baseline_record.pre_existing),
                                    "environment": len(baseline_record.environment)})
                    _record_environment_signatures(engine, project_id, run_id, baseline_record)
            gate_tests_passed = tests_passed or bool(
                baseline_record is not None and not baseline_record.caused) or (
                # A CONFIG-ONLY CHANGE: the validator (input fidelity, just below) is its test;
                # the repository's suite is the regression seat's, not this loop's.
                _config_only and _co_guards.config_only(_remediation, impl_files, root=root))
            ok = gate_tests_passed and tests_untouched and bool(impl_files)
            # INPUT FIDELITY, EVERY ATTEMPT: the output against the input it must come from (a
            # copied answer, an added block, a claim no command backs). A violation is this
            # attempt's failure, sent back with its exact reasons — passing tests never excuse it.
            _fidelity = None
            if _remediation:
                _fidelity = _fidelity_check(engine, run_id, root, _remediation, sandbox,
                                            summary=r2.get("summary"), test_cmd=test_cmd)
                _validation = _fidelity.pop("_validation", None)
                ok = ok and bool(_fidelity.get("ok"))
            _caused[0] = (not ok) and failure_caused(
                tests_passed=tests_passed, impl_files=impl_files,
                tests_untouched=tests_untouched, baseline=baseline_record,
                fidelity_ok=(_fidelity.get("ok") if _fidelity is not None else None),
                remediation=_remediation)
            repair_log.append({"attempt": attempt, "tests_passed": tests_passed,
                               "tests_untouched": tests_untouched,
                               "impl_files": len(impl_files), "caused": _caused[0],
                               **({"input_fidelity": [v["code"] for v in _fidelity["violations"]]}
                                  if _fidelity is not None else {}),
                               "cost_usd_micros": int(r2.get("cost_usd_micros") or 0)})
            learning_writeback.observe(engine, project_id=project_id, hook="repair_checkpoint",
                                       run_id=run_id, attempt=attempt, passed=ok,
                                       tests_passed=tests_passed, output=fail_output,
                                       command=test_cmd, failing=failing_tests(fail_output),
                                       files=impl_files, summary=r2.get("summary"))
            _r2_usage = r2.get("usage") if isinstance(r2.get("usage"), dict) else {}
            _warm_context_tokens[0] = (
                int(_r2_usage.get("prompt_tokens") or 0)
                + int(_r2_usage.get("cache_read_tokens") or 0)
                + int(_r2_usage.get("cache_write_tokens") or 0)
            )
            if escalate_impl and ok:
                escalated_recovered = True
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.step_recovered", "boss",
                               "code_task_run", run_id,
                               {"step": "implement", "recovered_by": "frontier_retry",
                                "attempt": attempt})
            _cur_impl_route = stage_routes.get("implement") or {}
            if _cur_impl_route.get("route_id") and (escalate_impl or _cur_impl_route.get("escalated")):
                from .model_router.outcomes import record_route_outcome

                with _transaction(engine) as c:
                    record_route_outcome(
                        c,
                        route_id=str(_cur_impl_route["route_id"]),
                        project_id=project_id,
                        unit_id=run_id,
                        repo=spec.get("repo") or None,
                        task_type=str(spec.get("task_kind") or "unknown"),
                        stage="implement",
                        tier=str(_cur_impl_route.get("tier") or "frontier"),
                        engine=_cur_impl_route.get("engine"),
                        model=_cur_impl_route.get("model"),
                        mode="smart" if stage_router.is_smart() else "fixed",
                        tests_passed=bool(tests_passed),
                        stage_passed=bool(ok),
                        escalated=True,
                        escalation_signal="tests_failed",
                        escalation_strategy="tier_escalation",
                        escalation_rescued=bool(ok),
                        list_cost_usd_micros=int(r2.get("cost_usd_micros") or 0),
                    )
            if ok or attempt >= max_repair or _warm_fix_ran[0]:
                break
            if not _caused[0]:
                # NOT THE CHANGE'S FAILURE: no repair round, no pricier model (failure_caused).
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.repair_skipped", "boss",
                               "code_task_run", run_id,
                               {"attempt": attempt,
                                "why": ("the remediation needed no change" if not impl_files
                                        else "every failing test fails on the base commit "
                                             "too or could not run here")})
                break
            _can_warm_fix = (not use_microvm and bool(impl_session_id)
                             and not _impl_over_budget(final=True))
            if _impl_over_budget() and _can_warm_fix and not _warm_fix[0]:
                # PAST THE WORK SLICE, INSIDE THE RESERVE: no further cold attempt, one warm fix.
                _warm_fix[0] = True
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.warm_fix_reserved", "boss",
                               "code_task_run", run_id,
                               {"stage": "implement", "attempt": attempt,
                                "reserve_seconds": WARM_FIX_RESERVE_SECONDS,
                                "budget_minutes": _impl_budget_s // 60})
            elif _impl_over_budget():
                # No fix round past the budget: fail now, with the failing tests named.
                _budget_exhausted[0] = True
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.stage_budget_exhausted", "boss",
                               "code_task_run", run_id,
                               {"stage": "implement", "budget_minutes": _impl_budget_s // 60,
                                "attempt": attempt, "failing_tests": failing_tests(fail_output)})
                break
            if attempt == max_repair - 1 and not use_microvm and not _warm_fix[0]:
                _before = dict(stage_routes.get("implement") or {})
                try:
                    _esc_route[:] = list(_route_escalated("implement"))
                    _after = stage_routes.get("implement") or {}
                    _same = (_after.get("engine"), _after.get("model")) == (
                        _before.get("engine"), _before.get("model"))
                except Exception:  # noqa: BLE001 — unknown routes keep the escalation
                    _log_caught(logger)
                    _same = False
                if _same:
                    # THE FIX ROUND HAPPENS HERE, BEFORE ANY REVIEW: the same session, warm, with
                    # the failing tests as its evidence. A cold "frontier" pass on the same model
                    # bought nothing, and reviewing code whose tests fail cost the Notes Lite
                    # check 12 minutes of panel time on a build that then failed anyway.
                    _warm_fix[0] = True
                    # THE ENGINE AND THE MODEL THAT RAN, never null: a route that leaves the
                    # model to the engine's default reports what the last attempt ran on.
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.escalation_skipped", "boss",
                                   "code_task_run", run_id,
                                   {"step": "implement", "reason": "same_model",
                                    **escalation_route_record(_before, r2),
                                    "instead": "warm_fix_round"})
            repair_attempts += 1
            if verification_target.install_environment_failure(_install_fail[0]):
                break
            # Evidence for the router: the next implement boundary may move up a tier
            # (Smart mode's escalation rules; Fixed mode ignores the ledger).
            stage_router.signal("implement", "tests_failed")
            if not impl_files:
                evidence_text = ("No implementation file was produced. You must create or modify "
                                 "implementation source file(s) (never the test files) so the "
                                 "frozen tests can pass.")
            elif not tests_untouched:
                evidence_text = (
                    f"You modified FROZEN test file(s): {', '.join(tampered) or '(a test file)'}. "
                    "The tests are the spec and must stay byte-for-byte unchanged. Implement "
                    "against them as written; do not touch them.")
                # Local substrate keeps one working tree across retries — restore the tests
                # to their authored content so the next attempt starts from the real spec.
                if not use_microvm:
                    _bytes_restore(root, tests_orig)
            elif gate_tests_passed and _fidelity is not None and not _fidelity.get("ok"):
                # The tests pass; only the input fidelity failed. Its evidence is set below.
                evidence_text = ""
            elif _install_fail[0] and not use_microvm:
                # BOSS's clean install failed: nothing else ran. Said as that, with npm's error
                # and what to do, not as failing tests to fix "in the implementation only".
                evidence_text = verification_target.install_repair_evidence(
                    _install_fail[0], fail_output)
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.install_failed", "boss",
                               "code_task_run", run_id,
                               {"stage": "implement", "attempt": attempt,
                                "command": _install_fail[0].get("command"),
                                "summary": _install_fail[0].get("summary")})
            elif baseline_record is not None and baseline_record.caused:
                # Only the failures the change actually caused go to the repair prompt — a
                # pre_existing or environment failure in the same run is never the implementer's
                # to chase.
                _caused_text = "\n\n".join(
                    f"$ {test_cmd} (exit {test_exit_code}) — {c.test_id}\n{c.evidence[-3000:]}"
                    for c in baseline_record.caused)
                evidence_text = verification_target.attach_failing_sources(_caused_text, root)
            else:
                # STRUCTURED FINDINGS, NOT A STDOUT TAIL (BOSSAPP-960): which test failed, on
                # which assertion, in which file — parsed once here (repair_findings), rendered
                # in the review channel's FINDING grammar. Falls back to the legacy tail when
                # nothing parses, so unparseable evidence still arrives.
                evidence_text = verification_target.attach_failing_sources(
                    repair_findings.evidence_block(
                        fail_output, command=test_cmd, exit_code=test_exit_code),
                    root,
                ) + verification_target.missing_package_note(fail_output)
                if (_warm_fix[0] and do_separate_tests and not use_microvm
                        and getattr(settings, "code_test_arbiter_enabled", True)):
                    # THE ARBITER BEFORE THE SAME-MODEL WARM FIX: the implementer may not edit
                    # tests, so a wrong test (one that fails typecheck, or asks for what the
                    # criteria never said) is the test author's to amend, never a fix to chase.
                    try:
                        if _arbitrate_tests(fail_output[-6000:], f"implement-{attempt}") == "test_wrong":
                            # The oracle was amended by its author: it is the frozen spec now.
                            tests_before = _hash_files(root, test_files)
                            tests_orig = _bytes_snapshot(root, test_files)
                            evidence_text = (
                                "The test author amended the tests the arbiter ruled wrong. Run "
                                "the tests again and fix what still fails, in the "
                                "implementation only.\n" + evidence_text)
                        else:
                            evidence_text = ("The arbiter confirmed these tests are CORRECT: fix "
                                             "the implementation, do NOT touch the tests.\n"
                                             + evidence_text)
                    except Exception:  # noqa: BLE001 — the warm fix runs with the plain evidence
                        _log_caught(logger)
            if _fidelity is not None and not _fidelity.get("ok"):
                # THE FIDELITY VIOLATION IS THE EVIDENCE when the tests pass (the tests' output
                # would only say "ok"), and is added to it when they do not.
                _fid_text = _input_fidelity.repair_evidence(_fidelity)
                evidence_text = (_fid_text if gate_tests_passed and tests_untouched and impl_files
                                 else f"{evidence_text}\n\n{_fid_text}".strip())
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.input_fidelity_failed", "boss",
                               "code_task_run", run_id,
                               {"attempt": attempt,
                                "violations": [{k: v.get(k) for k in ("code", "path", "source")}
                                               for v in _fidelity["violations"]][:20]})

        # The implement budget ends with the stage: later writing turns are not cut by it.
        set_llm_context(stage_deadline=None, stage_deadline_since=None)
        if _budget_exhausted[0] or (_impl_over_budget(final=True) and not tests_passed):
            with _transaction(engine) as c:
                c.execute(sql(
                    "UPDATE code_task_runs SET state=jsonb_set(COALESCE(state,'{}'::jsonb), "
                    "'{stage_budget}', CAST(:b AS JSONB)), updated_at=now() WHERE id=:id"),
                    {"b": json.dumps({"stage": "implement", "exhausted": True,
                                      "budget_minutes": _impl_budget_s // 60,
                                      "failing_tests": failing_tests(fail_output)}),
                     "id": run_id})
        if _remediation and _fidelity is not None and not _fidelity.get("ok"):
            # STILL NOT A REMEDIATION OF ITS INPUT AFTER THE REPAIR ROUNDS: the build fails here,
            # coded, before any review is spent on it. Never a draft PR (a copied answer must not
            # ship) and never a waiver (agents own it): failure_owner reads input_fidelity_failed
            # as the app's to fix and starts a new build with these violations as its brief.
            return _fail_input_fidelity(engine, run_id, project_id, _fidelity, _validation,
                                        attempts=repair_attempts + 1)
        # CHECKERS COME FROM THE REPO, IN ANY WORKFLOW (input_fidelity.repo_checks): a build
        # with no remediation contract still runs every validator the repo declares whose
        # `applies_to` matches a file it touched; the record feeds the same packet (Checks).
        # A repo that declares none is untouched: nothing runs, nothing is recorded.
        if not _remediation and not use_microvm and sandbox is not None:
            _repo_checks = _run_repo_checks(engine, run_id, project_id, root, sandbox,
                                            sf.github, repo_base_branch)
            if _repo_checks:
                _validation = _input_fidelity.lead_record(_repo_checks)
        # THE BRIEF'S ITEMS, CHECKED AGAINST WHAT CHANGED (BOSSAPP-1355). The frozen tests are a
        # floor: the implementer's FINAL report is read against the files it actually changed. A
        # FIXED no changed file backs, or no line at all, sends it back ONCE — after the loop, so
        # the send-back never spends a repair slot or escalates, and a rework that breaks the
        # tests is reverted to the passing tree. Whatever is still not fixed (also with no repair
        # rounds, also after the send-back) is recorded and handed to review and acceptance.
        _items_record: dict = {}
        _items_judge_note = ""
        _items_uncovered: list[str] = []
        _items_excused: list = []
        if _items:
            _final_report = str(r2.get("summary") or "")
            _asm = _brief_items.assess(_items, _final_report, impl_files)
            _sent_back = _reworked = _reverted = False
            _snap_tree = (_tree_snapshot(root) if (
                _asm.send_back and tests_passed and impl_files and tests_untouched
                and not use_microvm and not _impl_over_budget(final=True)) else None)
            if (not _snap_tree and _asm.send_back and tests_passed and impl_files
                    and tests_untouched and not use_microvm
                    and not _impl_over_budget(final=True)):
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.brief_items_send_back_skipped", "boss",
                               "code_task_run", run_id,
                               {"why": "the tree could not be snapshotted, so a rework could "
                                       "not be undone",
                                "unaddressed": [i.key for i in _asm.send_back][:80]})
            if _snap_tree:      # no snapshot to come back to, no rework
                _sent_back = True
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.brief_items_sent_back", "boss",
                               "code_task_run", run_id,
                               {"items": len(_items),
                                "unaddressed": [i.key for i in _asm.send_back][:80]})
                _note = _brief_items.sendback_note(_asm.send_back)
                try:
                    set_llm_context(stage="implement" if do_separate_tests else "solo")
                    _ra, _rm = _route("implement")
                    if impl_session_id:
                        _rr = _ra.run_role(_repair_resume_prompt(_note, 1), root, model=_rm,
                                           resume_session_id=impl_session_id)
                    else:
                        _rr = _ra.run_role(_repair_prompt(base_impl_prompt, _note, 1), root,
                                           model=_rm)
                    cost += int(_rr.get("cost_usd_micros") or 0)
                    impl_session_id = _rr.get("session_id") or impl_session_id
                    _final_report = str(_rr.get("summary") or "") + "\n" + _final_report
                    _untouched = (not do_separate_tests
                                  or tests_before == _hash_files(root, test_files))
                    _tr = _run_verify()
                    if _tr.ok and _untouched:
                        _reworked = True
                        tests_passed, test_exit_code = True, _tr.exit_code
                        impl_files = [fc.path for fc in sandbox.diff()
                                      if not _is_test_path(fc.path)] or impl_files
                    else:
                        _reverted = True
                except StackUnsupportedError:
                    raise
                except Exception:  # noqa: BLE001 — the passing tree stands
                    _log_caught(logger)
                    _reverted = True
                if _reverted:
                    if not _tree_restore(root, _snap_tree):
                        logger.warning("brief items: the tree could not be restored for %s",
                                       run_id)
                    _tr = _run_verify()     # the evidence is the passing tree's again
                    tests_passed, test_exit_code = bool(_tr.ok), _tr.exit_code
                if _reverted:
                    _final_report = str(r2.get("summary") or "")   # the rework is not in the tree
                _asm = _brief_items.assess(_items, _final_report, impl_files)
            # The test writer's side: every item tested or excused, an empty report covers
            # nothing (the gate fails closed).
            if do_separate_tests:
                _qa_said = str((locals().get("r1") or {}).get("summary") or "")
                _have = _brief_tests.defined(root, _all_test_paths(root))
                _items_uncovered = [i.key for i in _brief_items.uncovered(_items, _qa_said, _have)]
                _items_excused = _brief_items.excused(_items, _qa_said, _have)
            _items_judge_note = _brief_items.judge_block(_asm.not_done, _items_excused)
            instructions = instructions + _items_judge_note
            _items_record = {"items": len(_items), **_asm.record(),
                             "excused": [i.key for i in _items_excused],
                             "sent_back": _sent_back, "reworked": _reworked,
                             "reverted": _reverted}
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.brief_items_judged", "boss",
                           "code_task_run", run_id, _items_record)
        # Freeze implement-time verify so later panel/mutation probes cannot
        # replace the official /report evidence.
        official_verify_output = last_verify_output
        official_tests_passed = tests_passed
        official_test_exit = test_exit_code

        # QUALITY LOOP — one bounded improve pass after a green authoritative test run
        # when UI/UX evidence is thin. Frozen tests stay frozen. If the pass breaks
        # tests, restore the last green implementation files.
        workspace_evidence: dict = {}
        quality_passes_used = 0
        _app_id = str((fctx.get("qa_benchmark") or {}).get("id") or "").strip() or None
        try:
            workspace_evidence = collect_workspace_evidence_from_root(root, app_id=_app_id)
            workspace_evidence = merge_official_jtbd(
                workspace_evidence,
                (fctx.get("qa_benchmark") or {}).get("acceptance_scenarios"),
            )
            workspace_evidence = bind_verify_log_to_jtbd(
                workspace_evidence, last_verify_output
            )
        except Exception:  # noqa: BLE001
            _log_caught(logger)
            workspace_evidence = {}
        # A UI PASS IS FOR AN APP WITH A PAGE (BOSSAPP-1332). FXQuote, an API-only Go service,
        # got this pass for its "thin UI evidence" — it had no UI at all — and the pass wrote
        # web/index.html, which then made the tree an "app" with a preview and a UX sign-off
        # nobody asked for. Decided by the app's kind from its tree, never by the brief's words.
        _kind_now = _app_kind_of(root, _app_scope) or {}
        _ui_pass_applies = _kind_now.get("kind") != "service"
        if not _ui_pass_applies and should_run_quality_pass(
                workspace_evidence, tests_passed=bool(tests_passed and impl_files)):
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.quality_pass_skipped", "boss",
                           "code_task_run", run_id,
                           {"reason": "service", "why": _kind_now.get("why") or ""})
        if _ui_pass_applies and should_run_quality_pass(
            workspace_evidence, tests_passed=bool(tests_passed and impl_files),
        ):
            try:
                snapshot = _bytes_snapshot(root, impl_files)   # restored byte-exact
            except OSError:
                snapshot = {}
            q_prompt = quality_improve_prompt(workspace_evidence, title=title)
            with _transaction(engine) as c:
                emit_event(
                    c, project_id, "code_task.quality_pass", "boss",
                    "code_task_run", run_id,
                    {"reason": "thin_ui_ux_evidence", "attempt": 1},
                )
            q_ok = tests_passed
            try:
                if use_microvm:
                    qres = _guest_stage(
                        "quality", "implement", q_prompt, test_cmds=list(verify_commands),
                        stage_title=f"SE: quality — {title}",
                    )
                    q_changes = [fc for fc in qres.diff if not _is_test_path(fc.path)]
                    _commit_stage(q_changes, f"governed: quality — {title[:60]}",
                                  deleted=[p for p in getattr(qres, "deleted", None) or []
                                           if not _is_test_path(p)])
                    _replan_microvm()
                    q_ok = bool(qres.tests_passed)
                    if q_ok:
                        tests_passed = True
                        test_exit_code = qres.tests[0].exit_code if qres.tests else test_exit_code
                        impl_files = [p for p in accumulated if not _is_test_path(p)] or impl_files
                else:
                    set_llm_context(stage="quality")
                    qa, qm = _route("implement")
                    # THE IMPLEMENTER'S OWN SESSION GOES ON (BOSSAPP-1513): it already holds the
                    # tree it wrote, so it improves it without re-reading it. FORKED: this pass
                    # may be reverted below, and a reverted pass must not live on in the session
                    # later fix rounds resume. An engine that cannot fork, or has no sessions,
                    # starts the pass fresh, on the same complete prompt, as before.
                    _qr = qa.run_role(q_prompt, root, model=qm, resume_session_id=impl_session_id,
                                      resume_fallback="fresh", fork_session=True)
                    q_test = _run_verify()
                    q_ok = bool(q_test.ok)
                    if q_ok:
                        # Only a kept pass carries on: a reverted one's edits are not the tree.
                        impl_session_id = (_qr or {}).get("session_id") or impl_session_id
                        tests_passed = True
                        test_exit_code = q_test.exit_code
                        official_tests_passed = True
                        official_test_exit = q_test.exit_code
                        official_verify_output = last_verify_output
                        impl_files = [
                            fc.path for fc in sandbox.diff() if not _is_test_path(fc.path)
                        ] or impl_files
            except StackUnsupportedError:
                raise
            except Exception:  # noqa: BLE001 — quality pass must not sink a green run
                _log_caught(logger)
                q_ok = False
            reverted = False
            if not q_ok and snapshot:
                # BOSSAPP-1029: remove any untracked/new files the failed quality pass added and
                # restore the snapshot, then re-verify so tests_passed is proven on the restored tree.
                _before_paths = set(snapshot.keys())
                if not use_microvm:
                    for fc in sandbox.diff():
                        if fc.path not in _before_paths and not _is_test_path(fc.path):
                            try:
                                (root / fc.path).unlink(missing_ok=True)
                            except OSError:
                                pass
                try:
                    _bytes_restore(root, snapshot)
                except OSError:
                    pass
                reverted = True
                if not use_microvm:
                    _q_recheck = _run_verify()
                    tests_passed = bool(_q_recheck.ok)
                    official_tests_passed = tests_passed
                    official_test_exit = _q_recheck.exit_code
                    official_verify_output = last_verify_output
                else:
                    tests_passed = True
            quality_passes_used = 1
            repair_log.append(quality_pass_record(
                attempt=1, tests_passed=q_ok and not reverted, reverted=reverted,
                gaps=[{"dimension": "ui"}, {"dimension": "ux"}],
            ))
            try:
                workspace_evidence = collect_workspace_evidence_from_root(root, app_id=_app_id)
            except Exception:  # noqa: BLE001
                _log_caught(logger)
                pass

        # A REPAIR IS NEVER REVIEWED WITHOUT THE WORK IT REPAIRS (repair_lost_the_work): a
        # harness verdict now, not review rounds and gates spent on an empty change.
        if _is_repair and not use_microvm:
            def _load_prev(rid: str) -> Optional[dict]:
                with _transaction(engine) as c:
                    return load_code_task_run(c, rid)
            _lost = repair_lost_the_work(previous_attempt_paths(_load_prev, fctx), root,
                                         scope=_app_scope)
            if _lost:
                with _transaction(engine) as c:
                    _release(budget, c, project_id, reservation_id,
                             "repair without the work it repairs", run_id=run_id)
                    emit_event(c, project_id, "code_task.repair_lost_the_work", "boss",
                               "code_task_run", run_id,
                               {"parent_run_id": fctx.get("parent_run_id"),
                                "app_scope": _app_scope})
                    return _fail(c, run_id, project_id, _lost, failure_class="infra",
                                 reason_code="repair_without_the_work")

        # REVIEW PANEL (tier >= 2). The read-only checks — adversarial review, security review, and
        # the full-suite regression run — are independent, so they run CONCURRENTLY, bounded by
        # code_agent_max_concurrency (the lane capacity: extra checks wait for a free slot, and any
        # authorised model impersonates the role when one frees up). check_tests mutates the workdir,
        # so it runs afterwards, serially.
        r3 = {"cost_usd_micros": 0, "summary": "", "model": None}
        r4 = {"cost_usd_micros": 0, "summary": "", "model": None}
        r5 = {"cost_usd_micros": 0, "summary": "", "model": None}
        r6 = {"cost_usd_micros": 0, "summary": "", "model": None}
        verdict = "skipped"
        sec_verdict = "skipped"
        cons_verdict = "skipped"
        review_confidence = None  # #9: fraction of the refute panel that could not refute
        deferred_findings: list[dict] = []  # sub-threshold review findings → follow-up task
        # The acceptance check's record (acceptance_gate.judge), when its seat sat.
        _acceptance_record: Optional[dict] = None
        # EVERY CHECK'S TABLE, oldest first (BOSSAPP-1323): kept on the run as history; a later
        # check never erases an earlier one, and a check that refused to judge (wrong folder, a
        # reviewer that never saw the tree) never replaces a judged table.
        _acceptance_history: list[dict] = []
        _acceptance_judged: dict = {}
        if _recheck:
            # A RE-CHECK STARTS FROM THE CHANGE'S LAST JUDGED TABLE (#168 review M1): its
            # history continues, and a re-check whose own check refused or did not run never
            # replaces that verdict on the PR.
            try:
                with _transaction(engine) as _c:
                    _of = load_code_task_run(_c, str(fctx.get(_change_recheck.OF_KEY) or ""))
                _change_recheck.seed_acceptance(_of, _acceptance_history, _acceptance_judged)
            except Exception:  # noqa: BLE001 — no earlier table: the re-check's own stands
                _log_caught(logger)
        panel_size = 1
        review_seat = None  # the panel seat whose findings stand for the review (§6.4)
        review_cost = 0
        mutation_caught = None
        # The probe's mutant, kept so a fix round re-probes the SAME bug (mutation_probe).
        _mutant: dict = {}
        # PASS 1 DOES NOT OWE TEST STRENGTH (mutation_probe.strength_is_advisory): its tests
        # are told no P2, so a surviving mutant is information, never a failed gate or a round.
        from .build_scope import more_tests_pass as _more_tests_pass
        from . import mutation_probe
        _strength_advisory = mutation_probe.strength_is_advisory(
            more_tests_pass=_more_tests_pass())
        regressions_ok = None
        panel_parallel = False
        # A CHANGE TO CI IS ALWAYS REVIEWED, whatever the risk tier (services/ci_gate.py): the
        # adversarial reviewer gets the workflow checklist, the security seat sits, and BOSS's own
        # deterministic workflow checks are added to the review's findings.
        try:
            _ci_files = ci_gate.workflow_changes(
                {**(accumulated if use_microvm else {fc.path: fc.content for fc in sandbox.diff()}),
                 # A DELETED workflow is a CI change too (content ""), reviewed like an edit.
                 **{p: None for p in _deleted_now()}})
        except Exception:  # noqa: BLE001 — an unreadable diff is reviewed as tiered
            _log_caught(logger)
            _ci_files = {}
        _ci_static = ci_gate.findings_block(ci_gate.static_review(_ci_files)) if _ci_files else ""
        if _ci_files and not do_review:
            do_review = True
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.ci_change_reviewed", "boss", "code_task_run",
                           run_id, {"files": list(_ci_files), "risk_tier": risk_tier,
                                    "reason": "a change to .github/workflows/ is always reviewed"})
        if do_review:
            with _transaction(engine) as c:
                _phase(c, "review_panel")
            panel: dict = {}
            panel_cost = {"v": 0}
            lock = threading.Lock()

            # Micro-VM substrate: the working tree the reviewers judge is the WORK BRANCH
            # (the committed guest diffs), materialized as a fresh read-only host clone.
            # Reviewers only READ it — all execution of the generated code stays in VMs.
            review_root = root
            if use_microvm:
                review_sandbox = provider.acquire(task_id=f"{run_id}-review",
                                                  tenant_id=project_id)
                review_sandbox.provision(owner, repo, base_branch=guest_base,
                                         work_branch=work_branch, token=token, egress=egress_access,
                                         web_base=clone_web_base)
                review_root = review_sandbox.path

            # Pre-resolve routes on the MAIN thread (the agent cache is not locked); the
            # closures only call run_role. Each check runs in a pool thread, and a NEW
            # thread starts with an EMPTY ContextVar context — the run identity set above
            # does not propagate. Each closure re-publishes it (plus its own stage) first.
            review_agent, review_model = _route("review_code")
            security_agent, security_model = _route("security_check")
            consistency_agent, consistency_model = _route("consistency_check")

            # REFUTE PANEL (#9): k independent adversarial reviewers, each fresh-context and
            # read-only, each trying to refute the change. Members can be spread across
            # engines (code_review_panel_engines) for model diversity; otherwise they share
            # the review lane (independent samples still de-noise a single critic). Aggregated
            # by quorum into one verdict + a confidence score. panel_size 1 == pre-#9 behavior.
            # Per-run overrides (spec) take precedence over the deployment default — lets a
            # bake-off vary panel size across configs in ONE batch (mirrors repair_retries).
            panel_size = max(1, int(
                spec.get("review_panel_size", getattr(settings, "code_review_panel_size", 1)) or 1))
            review_quorum = float(
                spec.get("review_panel_quorum", getattr(settings, "code_review_panel_quorum", 0.5))
                or 0.5)
            panel_engines = [e.strip() for e in
                             (settings.code_review_panel_engines or "").split(",") if e.strip()]
            review_members = []  # (agent, model) per panel seat
            for i in range(panel_size):
                if panel_engines:
                    review_members.append((_agent_for(panel_engines[i % len(panel_engines)]), None))
                else:
                    review_members.append((review_agent, review_model))
            panel["review_votes"] = [None] * panel_size

            # Hand every reviewer the actual change inline so it JUDGES instead of burning agentic
            # turns rediscovering the diff (the real review-latency root cause). Reviewers still
            # run in the read-only tree and can open any file for deeper context.
            # THE WHOLE CHANGE (review_input.build): the live diff plus every path the lineage
            # changed, so a seeded attempt's reviewer is not handed "(no file changes detected)".
            _review_change = _review_change_now()
            change_block = _change_block_with_integrity(_review_change)

            # AUTO-ESCALATION (acceptance criterion #3): the pre-flight estimate can be
            # wrong — re-check the SAME caps against the real diff now that the fix lane
            # has actually written one, and hand off to the full pipeline's review panel
            # if it blew the budget, carrying the fix lane's red test forward.
            if lane == fix_lane_triage.LANE_FIX:
                _esc = fix_lane_runner.check_escalation(
                    spec, files=len(_review_change.paths),
                    lines=sum(c.count("\n") + 1 for c in _review_change.files.values()),
                    touched_paths=_review_change.paths,
                    carried_test=fctx.get("red_first"))
                if _esc.escalated:
                    lane = fix_lane_triage.LANE_FULL
                    fctx["lane"] = lane
                    fctx["lane_escalated"] = True
                    fctx["lane_escalation_reason"] = _esc.reason
                    fctx["carried_failing_test"] = _esc.carried_test
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.fix_lane_escalated", "boss",
                                   "code_task_run", run_id,
                                   {"reason": _esc.reason, "files": len(_review_change.paths)})

            # A REPAIR RE-REVIEWS WHAT IT CHANGED (repair_review_scope). crun_b32b4a26, the
            # repair of HelpDesk's SLA timers, changed four files and its first panel re-read the
            # whole 21-file change: review_code and consistency_check ~7 min each, to confirm
            # fixes. Each scopable seat now judges the repair's delta against the change the
            # parent's seat last reviewed, with its own findings to confirm — unless a guardrail
            # (no prior review, a big repair, files nobody named) sends it to the full review.
            # Same seats, same model routing. security_check scopes too (BOSSAPP-1000): it
            # always re-read the FULL change on repairs, the single costliest habit the audit
            # measured in the panel; the same guardrails send a doubtful repair to the full
            # security review.
            _scope_blocks = _repair_review_scope_blocks(
                engine, run_id=run_id, project_id=project_id, fctx=fctx,
                change=_review_change, baseline=_seed_baseline,
                enabled=(lane != fix_lane_triage.LANE_FIX))

            def _make_review(seat, seat_agent, seat_model):
                def _run():
                    # Each seat of a real panel signs its own act (factory §6.4); a panel of
                    # one is just the review.
                    set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id, run_id=run_id,
                                    stage="review_code",
                                    seat=(seat + 1) if panel_size > 1 else None)
                    _seat_prompt = _review_prompt(title, criteria, instructions=instructions,
                                                  ui=ui_task,
                                                  change=_scope_blocks.get("review_code")
                                                  or change_block,
                                                  operator=_operator_review_block(
                                                      engine, run_id, project_id))
                    if lane == fix_lane_triage.LANE_FIX:
                        # ONE combined correctness+security reviewer (acceptance criterion
                        # #2) instead of separate review_code/security_check seats.
                        _seat_prompt = fix_lane_runner.combined_review_prompt(
                            _seat_prompt, _security_prompt(title, instructions=instructions,
                                                           criteria=criteria, change=change_block))
                    rr, hollow = _judge_seat("review_code", lambda pre: seat_agent.run_role(
                        pre + _seat_prompt, review_root, read_only=True, model=seat_model))
                    with lock:
                        panel_cost["v"] += int(rr.get("cost_usd_micros") or 0)
                        if hollow:
                            _hollow_seats["review_code"] = hollow
                    # A review that never saw the change casts no vote: never `survived`.
                    panel["review_votes"][seat] = (
                        rr, "not_run" if hollow else _parse_verdict(rr.get("summary", "")))
                return _run

            review_checks = [_make_review(i, a, m) for i, (a, m) in enumerate(review_members)]

            def _do_security():
                set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id, run_id=run_id,
                                stage="security_check")
                rr, hollow = _judge_seat("security_check", lambda pre: security_agent.run_role(
                    pre + _security_prompt(title, instructions=instructions, criteria=criteria,
                                           change=_scope_blocks.get("security_check")
                                           or change_block),
                    review_root, read_only=True, model=security_model))
                with lock:
                    panel_cost["v"] += int(rr.get("cost_usd_micros") or 0)
                    if hollow:
                        _hollow_seats["security_check"] = hollow
                # A security check that never saw the change is not `clean`.
                panel["security"] = (rr, "hollow" if hollow
                                     else _parse_security(rr.get("summary", "")))

            def _do_full():
                if use_microvm:
                    _replan_microvm()
                    # Full-suite regression runs in its OWN VM (echo engine = no agent,
                    # just clone the work branch and execute the suite).
                    set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id, run_id=run_id,
                                    stage="regression")
                    rr = _guest_stage("run_all_tests", "regression", "Run the full test suite.",
                                      test_cmds=list(verify_commands),   # APP-3: web-aware regression target
                                      stage_title=f"Regression — {title}",
                                      engine_override="echo")
                    panel["full"] = bool(rr.tests_passed)
                else:
                    # Official canaries already ran the authoritative suite
                    # during implement. Re-running here clobbers last_verify_output
                    # and can start a leftover webServer. Reuse that result.
                    if _app_id:
                        panel["full"] = bool(tests_passed)
                    else:
                        try:
                            panel["full"] = bool(_run_verify(record=False).ok)
                        except StackUnsupportedError:
                            # A seat's error is recorded, not raised: never read as passed.
                            panel["full"] = False
                            raise

            def _do_consistency():
                set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id, run_id=run_id,
                                stage="consistency_check")
                rr, hollow = _judge_seat("consistency_check", lambda pre: consistency_agent.run_role(
                    pre + _consistency_prompt(title, criteria, design, instructions=instructions,
                                              change=_scope_blocks.get("consistency_check")
                                              or change_block),
                    review_root, read_only=True, model=consistency_model))
                with lock:
                    panel_cost["v"] += int(rr.get("cost_usd_micros") or 0)
                    if hollow:
                        _hollow_seats["consistency_check"] = hollow
                panel["consistency"] = (rr, "hollow" if hollow
                                        else _parse_consistency(rr.get("summary", "")))

            # WHICH seats sit on the panel is a profile choice. The default is the full
            # adversarial panel; `lean` narrows it to ["regression"] so a prototype run keeps
            # test-first discipline and the "does it actually run" signal, without the three
            # LLM seats that argue about the code. A dropped seat is recorded as not_run (see
            # the setdefaults above) rather than silently passing — advisory mode then ships
            # the PR with that stated plainly, instead of pretending the check was clean.
            # A profile's leniency applies only INSIDE its own tier range. `sensitive` work
            # (auth, secrets, payments) overrides the tier cap upward — and if the narrowed
            # seat list survived that override, `lean` would become a way to ship credential
            # handling with no security review at all. Above tier 1 the full panel is restored
            # no matter what the profile asked for.
            enabled_seats = review_panel_seats(lane, risk_tier, profile, ci_files=bool(_ci_files),
                                               full_panel=_full_panel)
            if _config_only:
                enabled_seats = config_only_seats(enabled_seats)

            # ONE SESSION SITS EVERY LLM SEAT (BOSSAPP-1000, audit 997 §7.3). The three seats
            # were three separate full CLI sessions over the SAME inline change — $375.98/month
            # of the panel's $389.91 — each paying its own repo onboarding to judge a text the
            # others had already read. One session (review_panel.combined_prompt) now reads the
            # change once and casts every enabled seat's verdict in its own marked section,
            # parsed by the SAME review_verdict grammar; a section the session does not deliver
            # is judged by that seat's own session, exactly as before. A refute panel of k > 1
            # keeps its independent review sessions (the votes must not share a context), and
            # the fix lane keeps its own combined reviewer.
            _merged_seats = [s for s in review_panel.SEATS if s in enabled_seats]
            _merge_panel = (panel_size == 1 and lane != fix_lane_triage.LANE_FIX
                            and len(_merged_seats) >= 2)

            def _do_merged_panel():
                set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id,
                                run_id=run_id, stage=review_panel.STAGE)
                sections: list = []
                if "review_code" in _merged_seats:
                    _rc_scoped = _scope_blocks.get("review_code")
                    sections.append(("review_code", _review_prompt(
                        title, criteria, instructions=instructions, ui=ui_task,
                        change=_rc_scoped or "", ctx=False,
                        operator=_operator_review_block(engine, run_id, project_id))
                        + ("" if _rc_scoped else ci_gate.review_clause_for(change_block))))
                if "security_check" in _merged_seats:
                    sections.append(("security_check", _security_prompt(
                        title, instructions=instructions, criteria=criteria,
                        change=_scope_blocks.get("security_check") or "", ctx=False)))
                if "consistency_check" in _merged_seats:
                    sections.append(("consistency_check", _consistency_prompt(
                        title, criteria, design, instructions=instructions,
                        change=_scope_blocks.get("consistency_check") or "", ctx=False)))
                # The task context and the change are in the prompt ONCE (the whole point);
                # a repair-scoped seat carries its own delta block inside its section instead.
                _shared = [s for s, _ in sections if not _scope_blocks.get(s)]
                common = (_ctx_block(title, instructions, criteria)
                          + (_change_clause(change_block) if _shared else ""))
                rr, hollow = _judge_seat(review_panel.STAGE, lambda pre: review_agent.run_role(
                    pre + review_panel.combined_prompt(sections, common=common),
                    review_root, read_only=True, model=review_model))
                with lock:
                    panel_cost["v"] += int(rr.get("cost_usd_micros") or 0)
                parts = review_panel.split(rr.get("summary", ""), [s for s, _ in sections])
                fallback: list = []
                for seat in [s for s, _ in sections]:
                    section = (parts.get(seat) or "").strip()
                    if hollow:
                        # One session, one sight of the change: a session that never saw it is
                        # hollow for EVERY seat it sat — recorded as not reviewed, never a pass.
                        with lock:
                            _hollow_seats[seat] = hollow
                        section = rr.get("summary", "")
                    elif not section:
                        fallback.append(seat)
                        continue
                    if seat == "review_code":
                        # The merged session's cost rides the review seat's result, so the
                        # evidence books one session once (the other seats record 0).
                        panel["review_votes"][0] = (
                            {**rr, "summary": section},
                            "not_run" if hollow else _parse_verdict(section))
                    elif seat == "security_check":
                        panel["security"] = (
                            {"summary": section, "cost_usd_micros": 0,
                             "model": rr.get("model")},
                            "hollow" if hollow else _parse_security(section))
                    else:
                        panel["consistency"] = (
                            {"summary": section, "cost_usd_micros": 0,
                             "model": rr.get("model")},
                            "hollow" if hollow else _parse_consistency(section))
                for seat in fallback:  # a missing section: that seat's own session, as before
                    if seat == "review_code":
                        review_checks[0]()
                    elif seat == "security_check":
                        _do_security()
                    else:
                        _do_consistency()
                _merged_record.update(
                    {"seats": [s for s, _ in sections], "fallback": fallback,
                     "hollow": bool(hollow),
                     "cost_usd_micros": int(rr.get("cost_usd_micros") or 0)})
                try:
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.review_panel_merged", "boss",
                                   "code_task_run", run_id, dict(_merged_record))
                except Exception:  # noqa: BLE001 — the record must not sink the panel
                    _log_caught(logger)

            # ONLY THE SEATS THAT ARE ENABLED RUN, and the pool is sized from them. Every seat
            # used to be handed in regardless, while the pool was sized from the enabled
            # checks: after review_skipped_tests_failing the "skipped" seats ran one after
            # another for up to 480 s (crun_decc93: skip 22:49:14, review_degraded 22:57:15).
            guarded = panel_seats(enabled_seats, review_checks, security=_do_security,
                                  regression=_do_full, consistency=_do_consistency,
                                  merged=_do_merged_panel if _merge_panel else None)
            # Panel checks are independent + read-only, so run them ALL in parallel rather
            # than in slow batches of code_agent_max_concurrency (which is tuned for the
            # general lane). A low general concurrency was serializing the panel into ~2-3
            # batches of ~7-10min each → ~20min wall-clock. Provider 429s are handled by the
            # adapter's retry, so wider parallelism here is safe.
            # THE PROJECT'S OWN SETTING, when it has one. A knob that changes nothing is
            # worse than no knob: this is the number an operator turns when review is
            # saturating the box, so it has to be the number that is read.
            from .project_settings import effective as _effective_setting
            with _transaction(engine) as _sc:
                _lanes = _effective_setting(
                    _sc, project_id, settings, "code_agent_max_concurrency")
            # Floor of 6, capped by the panel: project_settings.effective_review_lanes.
            max_workers = effective_review_lanes(_lanes, panel_size=len(guarded))
            # UNDER MEMORY PRESSURE THE PANEL SITS ONE SEAT AT A TIME (stability spec §4b.3,
            # L1+): each seat is a ~300 MB CLI, and six at once is what tips a small machine
            # into swap. Slower, and it finishes.
            # project_settings.memory_limited_seats: the same reading Govern shows on the board.
            try:
                from .project_settings import memory_limited_seats
                with _transaction(engine) as _lc:
                    _seats_now = memory_limited_seats(_lc)
                if _seats_now is not None:
                    max_workers = min(max_workers, _seats_now)
            except Exception:  # noqa: BLE001 — an unread level never changes the panel
                _log_caught(logger)
                pass
            # Safe defaults so a check that times out / errors DEGRADES instead of crashing or
            # auto-passing: security 'not_run' still BLOCKS (security_clean requires 'clean');
            # adversarial/consistency 'not_run' proceed (they block only on refuted/drift).
            panel.setdefault("security", (None, "not_run"))
            panel.setdefault("consistency", (None, "not_run"))
            panel.setdefault("full", True)
            review_errors: list[str] = []

            max_workers = max(1, min(max_workers, len(guarded) or 1))
            panel_parallel = max_workers > 1
            # A DEADLINE PER SEAT, started when that seat starts (review_seats.run_seats): a
            # seat queued behind a slow one is not charged for the wait. A seat past it has its
            # own processes ended (it is a `claude -p` subprocess; Future.cancel() never stopped
            # a running one) and its slot freed. Unfinished checks keep their safe defaults.
            # The merged panel seat keeps the SAME deadline: it reads the change once and
            # writes three short verdicts (the slowest single seat measured 336-348 s against
            # a 900 s default), and its hollow/not_run degradation is the same as any seat's.
            review_deadline = int(getattr(settings, "code_agent_review_timeout_seconds", 900) or 900)
            _seat_run = _run_seats(
                guarded, max_workers=max_workers, seat_deadline_s=review_deadline,
                owner_id=lambda label: f"{run_id}:{label}",
                kill_strays=lambda: _kill_stray_review_processes(root, review_root))
            review_errors.extend(_seat_run.errors.values())
            _halt_if_needs_person()
            if _seat_run.timed_out:
                review_errors.append(
                    f"{len(_seat_run.timed_out)} review check(s) exceeded {review_deadline}s "
                    f"({', '.join(_seat_run.timed_out)}) — degraded. The deadline counts each "
                    "check's own work from when it started; time waiting for a model slot is "
                    "not counted (BOSS_CODE_AGENT_REVIEW_TIMEOUT_SECONDS sets it)")
                review_errors.append(
                    f"terminated {_seat_run.killed} stuck review process(es) past the deadline"
                    if _seat_run.killed else
                    "no stuck review process found to terminate (already exited)")
            if review_errors:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.review_degraded", "boss",
                               "code_task_run", run_id,
                               {"errors": review_errors[:8], "deadline_s": review_deadline})
            cost += panel_cost["v"]
            # Aggregate the refute panel -> (verdict, confidence). Keep a representative
            # reviewer result for the evidence/summary — prefer a refuting seat so a human
            # sees the concrete defect that sank the gate.
            votes = [v for v in panel["review_votes"] if v]
            verdict, review_confidence = _aggregate_panel([vd for _, vd in votes], review_quorum)
            r3 = next((rr for rr, vd in votes if vd == "refuted"),
                      votes[0][0] if votes else r3)
            if panel_size > 1:
                # Which seat's findings stand for the review, so its comments are signed by
                # that seat's act and not the panel's (factory spec §6.4).
                review_seat = next(
                    (i + 1 for i, v in enumerate(panel["review_votes"]) if v and v[0] is r3),
                    None)
            review_cost = sum(int((rr or {}).get("cost_usd_micros") or 0) for rr, _ in votes)
            r4, sec_verdict = panel["security"]
            r6, cons_verdict = panel["consistency"]
            # A degraded/failed check leaves a (None, "not_run") slot; downstream builds the
            # evidence dict with r4.get(...)/r6.get(...). Never let a None result crash the run —
            # normalize to an empty result so the check just reads as "not_run" (still gated).
            _empty = {"cost_usd_micros": 0, "summary": "", "model": None}
            r3 = r3 or _empty
            # HELD TO THIS RUN'S ORIGINAL (remediation_review): a refuting seat's findings about
            # another file are set aside; the partner's own lines keep blocking, said as such.
            _rem_scoped = [(_scope_remediation_review(rr, _remediation, root), vd)
                           for rr, vd in votes]
            if any(sc[1] for sc, _ in _rem_scoped):
                _demoted_all = [d for sc, _ in _rem_scoped for d in sc[1]]
                r3 = next((sc[0] for (sc, _), (orig, _v) in zip(_rem_scoped, votes)
                           if orig is r3), r3)
                _rescoped = [("refuted" if vd == "refuted"
                              and _parse_verdict((sc[0] or {}).get("summary", "")) == "refuted"
                              else ("survived" if vd == "refuted" else vd))
                             for sc, vd in _rem_scoped]
                verdict, review_confidence = _aggregate_panel(_rescoped, review_quorum)
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.review_scoped_to_input", "boss",
                               "code_task_run", run_id,
                               {"scoped": _demoted_all[:20],
                                "file": str((_remediation or {}).get("output") or "")})
            if _ci_static:
                r3 = {**r3, "summary": (r3.get("summary") or "") + _ci_static}
            r4 = r4 or _empty
            r6 = r6 or _empty
            regressions_ok = panel["full"]

            # check tests (mutation) — plant one bug, expect the tests to FAIL. THE PLANT IS
            # CODE, NOT A MODEL (BOSSAPP-1004, audit 997 §7.7): a write-capable model session
            # used to flip the one operator (87 calls, $13.93/month); the re-probe already
            # replanted deterministically, so the first plant now does too
            # (mutation_probe.plant_first) — no model call, no write-capable session in the
            # panel. In the micro-VM substrate the suite runs against the mutant in ITS OWN VM
            # (echo engine: clone + apply the mutant + run the suite) and the mutant is simply
            # never committed — nothing to restore.
            # Official /report reads tests_passed + last_verify_output. The mutation
            # probe is supposed to fail; never let that failure clobber implement-time
            # evidence. Skip the probe when authoritative verify already failed.
            implement_verify_output = last_verify_output
            implement_tests_passed = tests_passed
            implement_test_exit = test_exit_code
            implement_verify_cwd = last_verify_cwd
            if not tests_passed or _config_only:
                # (A config-only change wrote no tests: there is nothing to mutate-check.)
                mutation_caught = None
            else:
                with _transaction(engine) as c:
                    _phase(c, "check_tests")
                _mu_read = ((lambda p: accumulated.get(p)) if use_microvm
                            else (lambda p: _bytes_read_text(root / p)))
                # ONLY FILES THE CRITERIA COVER, NEVER A CONNECTOR'S (mutation_probe.targets).
                _mu_targets = mutation_probe.targets(
                    impl_files, criteria, connector_files=_connector_files(engine, run),
                    read=_mu_read)
                _planted = (mutation_probe.plant_first(_mu_targets, read=_mu_read)
                            if _mu_targets else None)
                if _planted is None:
                    # Nothing the plant knows how to flip: the probe did not run — recorded
                    # as inconclusive, never guessed and never a model fallback.
                    mutation_caught = None
                    r5 = {"cost_usd_micros": 0, "model": None,
                          "summary": "mutation probe not run: no deterministic mutation site "
                                     "in the targeted implementation files"}
                elif use_microvm:
                    _replan_microvm()
                    res5 = _guest_stage(
                        "check_tests", "check_tests", "Run the full test suite.",
                        test_cmds=[mutation_probe.apply_command(_planted)]
                        + list(verify_commands),
                        stage_title=f"Mutation probe — {title}", engine_override="echo")
                    r5 = {"cost_usd_micros": res5.cost_usd_micros,
                          "summary": _planted.description, "model": None}
                    # A real suite FAILS on the planted bug. Only meaningful if the apply
                    # step actually changed an implementation file in the guest.
                    mutated = any(not _is_test_path(fc.path) for fc in res5.diff)
                    mutation_caught = (not bool(res5.tests_passed)) if mutated else None
                else:
                    # serial: it edits the workdir, then restores it so the PR diff is
                    # unchanged. Every implementation file is snapshotted (and restored).
                    orig_raw = _bytes_snapshot(root, impl_files)   # restored byte-exact
                    orig = _bytes_texts(orig_raw)
                    if orig and _planted.path in orig:
                        r5 = {"cost_usd_micros": 0, "summary": _planted.description,
                              "model": None}
                        _ws_write(root / _planted.path, _planted.mutated)
                        _mutant = mutation_probe.capture(
                            orig, {**orig, _planted.path: _planted.mutated})
                        mut = _run_verify(record=False)
                        mutation_caught = not bool(mut.ok)
                        # The mutation probe's restore: crun_966aa44e died HERE on a
                        # file the coder had copied in read-only (workspace_perms).
                        _bytes_restore(root, orig_raw)
                        last_verify_output = implement_verify_output
                        tests_passed = implement_tests_passed
                        test_exit_code = implement_test_exit
                        last_verify_cwd = implement_verify_cwd

        # IaC VERIFY LANE (spec 05 §3.2 / T3): whenever the produced diff touches
        # Terraform/HCL files, run fmt/validate/lint/security/plan-dry with NO cloud
        # credentials in the environment. Each step lands as its own iac_* gate in the
        # fail-closed final gate below, so a red lane blocks the run exactly like
        # failing tests do.
        changed_files = (dict(accumulated) if use_microvm
                         else {fc.path: fc.content for fc in sandbox.diff()})
        iac_result = None
        if detect_iac_files(changed_files):
            with _transaction(engine) as c:
                _phase(c, "iac_verify")
            iac_result = _run_iac_lane(settings, files=changed_files,
                                       workdir=None if use_microvm else root)

        # FINAL GATE — fail-closed; only the checks that apply at this tier.
        # A REPAIR continuation that finds the prior code already correct makes NO new diff
        # (impl_files empty) — but the work branch still HAS that test-passing code. Treat a no-op
        # iteration on already-good code as "code present" so a CONVERGED run isn't false-failed.
        _is_repair_iteration = _is_repair
        # Regression floor, evaluated at every tier (see the snapshot after provision).
        # Compares TEST COUNT, not file hashes. Hash equality flagged every edit as
        # "weakened", including strengthening ones: on PR #62 it blocked a change that
        # renamed a misnamed test, kept its assertion, and ADDED a case for the gap it had
        # never covered (test_streak 16 -> 17 tests, test_persistence 22 -> 24). Editing a
        # test file is normal; LOSING coverage is the regression. A file that is deleted, or
        # comes back with fewer tests than it had, is what must never pass silently.
        # Declared by the task (create/extend/retry may set it) — never inferred, so an agent
        # cannot grant itself permission by deciding a deletion was reasonable.
        _retirement_allowed = bool(spec.get("allow_test_retirement"))
        _weakened: list[str] = []
        for _p in preexisting_tests:
            _fp = root / _p
            if not _fp.exists():
                _weakened.append(f"{_p} (deleted)")
                continue
            try:
                _now_n = len(_TEST_DEF_RE.findall(_fp.read_text(errors="ignore")))
            except OSError:
                continue
            _was_n = preexisting_test_counts.get(_p, 0)
            if _now_n < _was_n:
                _weakened.append(f"{_p} ({_was_n} -> {_now_n} tests)")
        if _manifest_tampered[0]:
            _weakened.append(f"boss.verify.yaml (tampered: {_manifest_tampered[0]})")
        _halt_if_needs_person()
        gates = {
            "code_written": (bool(impl_files) or (_is_repair_iteration and tests_passed)
                             # A re-check writes nothing; the change is the lineage's.
                             or (_recheck and bool(_lineage_paths or submitted_paths))),
            "written_tests_pass": tests_passed,
            # An existing test that was edited or deleted is the one way a green suite can
            # still mean "we broke something" — so this gate holds at tier 0 too.
            # TEST RETIREMENT. A blanket ban on removing tests makes some correct changes
            # IMPOSSIBLE, not merely gated. Consolidating two stock apps required deleting
            # four tests that existed only to assert the app being retired was still present:
            # main's suite asserted `web-stocks/` EXISTS while this branch's consolidation
            # guard asserted it must NOT. Both were "existing tests", so every attempt was
            # trapped — delete and main's tests fail, keep and the guard fails. Five attempts
            # and ~$40 went into a task that was unsatisfiable under the gate's own rules, and
            # a human ultimately deleted the tests by hand.
            #
            # So retirement becomes a DECLARED, JUSTIFIED act rather than a forbidden one:
            # a task may set allow_test_retirement, and every removal is then recorded with
            # the reason and surfaced on the PR for a human to reverse. The gate still fails
            # for UNdeclared removals — an agent quietly deleting an inconvenient test is the
            # thing this guard exists to catch, and that is unchanged.
            "existing_tests_intact": (not _weakened) or (_retirement_allowed and not _manifest_tampered[0]),
            # Web/official: echo stubs and missing vite/playwright cannot ship.
            "web_package_honest": True,
            # recorded below whether allowed or not, so the PR always states what went
        }
        # THE QUALITY BAR (quality_bar.py): from here every assignment to `gates` goes through
        # the bar, so a gate that fails but does not block at this bar is a follow-up, never a
        # failure, at the first judgement and at every re-judgement after a fix round.
        gates = _quality_bar.BarGates(_qbar, _qover, gates)
        gates.info = dict(_qinfo)
        if (_config_only and _fidelity is not None
                and _co_guards.config_only(_remediation, impl_files, root=root)):
            # THE VALIDATOR IS THE GATE of a config-only change (the input-fidelity gate set
            # just below): the gates of the stages it does not run are not applicable, at every
            # assignment after this one too — recorded as skipped, never as passed.
            for _g in _co_guards.CONFIG_ONLY_GATES:
                gates.not_applicable_because(_g, _co_guards.CONFIG_ONLY_WHY)
        if _remediation and _fidelity is not None:
            # A HELD GATE (checks_failing.HELD_GATES): a copied or invented output never opens
            # a pull request past it, at any bar (quality_bar.FLOOR).
            gates[_input_fidelity.GATE] = bool(_fidelity.get("ok"))
        if _repo_checks and _validation is not None:
            # "CHECKS MUST PASS": a strict workflow (or the production bar) blocks the merge on
            # an open P0/P1; otherwise the findings are reported on Checks and do not block —
            # the light lane. Never a build gate: the merge card's packet decides.
            _validation["blocking"] = bool(_qinfo.get("checks_must_pass")) \
                or _qbar == "production"
        if _qinfo.get("lowered_by"):
            # A bar BELOW the project's (or a per-gate map) was granted at the start door to a
            # person with settings:update: on the run's record, never silent.
            with _transaction(engine) as c:
                emit_event(c, project_id, "quality_bar.lowered", "boss", "code_task_run", run_id,
                           {"bar": _qbar, "source": _qinfo.get("source"),
                            "by": _qinfo.get("lowered_by"), "gate_overrides": dict(_qover)})
        gates.flaky_ref = _flaky_tests

        def _set_acceptance_gate(rec) -> None:
            # The acceptance gate at this bar: P1 must-haves block at standard, P1+P2 at
            # production, nothing at prototype; what the bar lets through is a follow-up, and
            # the record says so (acceptance_gate._unresolved skips a record the bar accepted).
            _ok, _soft = _quality_bar.acceptance_verdict(rec, gates.bar)
            gates.set_bar_aware(_acceptance_gate.GATE, _ok, _soft)
            if _ok and isinstance(rec, dict) and not _acceptance_gate.passed(rec):
                rec["bar"] = {"bar": gates.bar, "nonblocking": True}

        #: The broken-tests check's state when it is unknown ({state, why}); on the evidence.
        _old_tests: dict = {}

        def _set_nothing_broke(ok_) -> None:
            # BROKEN EXISTING TESTS at this bar (quality_bar.broken_tests_block): standard blocks
            # when a failing test is on a P0/P1 path or touches the changed area; prototype only
            # for P0 (startup, auth, health); production always. The rest is a follow-up.
            if ok_:
                gates["nothing_broke"] = True
                _old_tests.clear()
                return
            _pre = suite_failures_not_caused(baseline_record)
            if _pre:
                # ALREADY FAILING ON THE BASE COMMIT (baseline_verify, the same sandboxed
                # runner): not this change's — never a block, never a follow-up to "fix" it
                # (laptop chain 2026-12-02: northgate/internal/proxy fails in the sandbox on
                # any commit and blocked a config-only change's merge).
                gates["nothing_broke"] = True
                _old_tests.clear()
                _old_tests.update({"state": "pre_existing", "why": _pre})
                return
            _suite_out = official_verify_output or last_verify_output or ""
            _names = failing_tests(_suite_out, limit=40)
            if not _names and _config_only and _co_guards.config_only(_remediation, impl_files,
                                                                    root=root):
                # A CONFIG-ONLY CHANGE WHOSE SUITE NAMED NO FAILING TEST. Only a suite that RAN
                # NO TESTS is not applicable (the validator is this change's check). One that
                # could not run HERE is "couldn't check" — recorded, no follow-up build to "fix"
                # an unnamed failure. One that CRASHED or gave no result FAILS: a config file can
                # break the app's own load (PR #436 review). A NAMED failing test still blocks.
                _outcome, _said = _co_guards.config_only_suite_outcome(_suite_out)
                _old_tests.clear()
                if _outcome == "no_tests":
                    gates.not_applicable_because("nothing_broke", _said)
                    _old_tests.update({"state": "not_applicable", "why": _said})
                elif _outcome == "could_not_run":
                    # UNPROVEN (PR #441 review): no base compare said the base fails the same
                    # way, so it is not excused — the gate and every surface say it failed.
                    gates["nothing_broke"] = False
                    _old_tests.update({"state": "unknown", "why": _said})
                else:
                    gates["nothing_broke"] = False
                    _old_tests.update({"state": "crashed", "why": _said})
                return
            _blocks, _why = _quality_bar.broken_tests_block(gates.bar, _names)
            gates.set_bar_aware("nothing_broke", not _blocks, [_why] if not _blocks else [])
            # NO TEST NAMED: the check is UNKNOWN, with why (never "old tests broke").
            _old_tests.clear()
            _old_tests.update(_quality_bar.old_tests_state(_why) or {})

        def _set_review(ok_, deferred_) -> None:
            # The review at this bar: a refutation that named no issue, or a review that never
            # saw the change, is a FOLLOW-UP on the gate below production (never "passed"), so
            # the PR, the console and production_needs all see it was not judged here.
            gates["code_review_passed"] = ok_
            _lines = [str(f.get("text")) for f in deferred_ or ()
                      if isinstance(f, dict) and f.get("bar_followup")]
            if ok_ and _lines:
                gates.note_followup("code_review_passed", _lines)

        def _set_consistent(verdict_, summary_) -> None:
            _ok, _follow = _quality_bar.consistency_passes(gates.bar, verdict_, summary_)
            gates["consistent"] = _ok
            if _ok and _follow:
                gates.note_followup("consistent", [])
        _web_contract: dict | None = None
        if _manifest_governs:
            # The repo defines its own verification (boss.verify.yaml): its suites ran above.
            _web_contract = verification_target.manifest_web_contract()
        elif _last_stack_plan[0] is not None:
            # A MULTI-SERVICE APP: the contract is the FRONT END's package.json, not the app
            # directory's (which, laid out right, has none). No front end, no web package.
            _sp = _last_stack_plan[0]
            if _sp.frontend is not None:
                try:
                    _web_contract = verification_target.evaluate_web_package_contract(
                        _sp.dir_of(_sp.frontend),
                        runners=(verification_target.NEXT_RUNNERS
                                 if _sp.frontend.framework == "next"
                                 else __import__("boss_engine.services.build_scope",
                                                 fromlist=["web_runners"]).web_runners()))
                except Exception:  # noqa: BLE001
                    _log_caught(logger)
                    _web_contract = {"ok": False, "stubs": ["unreadable"], "missing_runners": []}
                gates["web_package_honest"] = bool(_web_contract.get("ok"))
        elif _web_verify:
            try:
                # THE DIRECTORY THE TESTS RAN IN. With no app id this resolved to the repository
                # root, and a shared repo's root package.json "lacked" vite and @playwright/test
                # that helpdesk-ai/package.json declares (crun_cb6e15f4).
                _ran_in = (root / last_verify_cwd) if last_verify_cwd and last_verify_cwd != "." \
                    and not Path(last_verify_cwd).is_absolute() else None
                from .build_scope import web_runners

                _web_contract = verification_target.evaluate_web_package_contract(
                    _ran_in if _ran_in is not None and _ran_in.is_dir()
                    else _gate_app_dir(),
                    runners=web_runners(),
                )
            except Exception:  # noqa: BLE001
                _log_caught(logger)
                _web_contract = {"ok": False, "stubs": ["unreadable"], "missing_runners": []}
            gates["web_package_honest"] = bool(_web_contract.get("ok"))

        # THE APP RUNS — proven here, not discovered by the operator's first preview.
        #
        # The Lead Triage Inbox build (crun_3e370c11, PR paramg/boss-sandbox#218) passed every
        # gate and completed; its preview then failed twice on "ImportError: attempted relative
        # import with no known parent package". Nothing between "tests pass" and "done" had ever
        # started the app. So once the suite is green, BOSS starts what the build declared (or,
        # failing a declaration, what the preview would start) and requires an HTTP answer.
        # A failure is a WORK gate with the app's own error, fed back to the implementer.
        def _check_app_serves(files: dict) -> dict:
            from .preview_service import (lineage_impl_files, lineage_start_failure,
                                          prove_app_serves)
            # BOSS copies dist/ and node_modules/ to prove the app serves: everything the run
            # made must be readable to it first (crun_8e9b3b0e: Permission denied on both).
            from . import workspace_perms as _wsp
            _wsp.normalize(root)

            with _transaction(engine) as c:
                _phase(c, "serve_check")
            # THE LINEAGE, NOT THIS DIFF ALONE. A follow-up of a declared app whose diff does
            # not contain the boss.preview.command proved `python3 main.py` instead of the
            # declared command the preview runs (second review of f16b5d4). The proof is given
            # the same file list the preview uses (lineage_impl_files) plus this diff.
            try:
                lineage = lineage_impl_files(engine, run)
                # WHAT THIS BUILD SITS ON, if it is known not to start (ENT-REC-09): a repair
                # that wrote nothing runnable is proved again, never passed as "unchanged".
                base_failed = lineage_start_failure(engine, run)
            except Exception as exc:  # noqa: BLE001 — a fact about BOSS, not about the code
                _log_caught(logger)
                record = {"ok": False, "harness": True, "command": None, "source": "none",
                          "error": f"could not read this app's lineage to check it: "
                                   f"{type(exc).__name__}: {exc}"[:600]}
            else:
                # Held to serving only when the lineage DECLARED a run command or the run
                # builds a named full-stack app — never inferred from the code (third review
                # of b63717c), never `web_app_build`, which every build-on-existing/extend
                # carries, CLIs and libraries included.
                _run_needs, _run_bound = _app_run_declarations(engine, run)
                # THE PRE-CHECK'S APP-ENVIRONMENT HALF, ON THIS TREE, BEFORE THE PROOF: what the
                # app requires in build / preview / deploy and whether anyone may give it, so
                # the run learns "DEMO_PASSWORD cannot be bound for a build" before the proof
                # dies on it (workflow_precheck.app_env_on_tree). Recorded, never a gate here.
                _precheck_app_env(engine, run, root, list(files.keys()) + list(lineage or []))
                record = prove_app_serves(
                    root, list(files.keys()), lineage=lineage,
                    known_service=serve_proof_known_service(spec, fctx),
                    timeout=float(getattr(settings, "code_task_serve_check_timeout_seconds",
                                          180) or 180),
                    probe_paths=_connector_probe_paths(engine, run) or None,
                    # WHAT THE APP DECLARES, so a session key BOSS generates is there (fresh,
                    # throwaway) and a secret only a person sets is named, not crashed on.
                    needs=_run_needs, bound=_run_bound, base_failed=base_failed,
                )
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.app_serve_checked", "boss",
                           "code_task_run", run_id,
                           {k: (v[:600] if isinstance(v, str) else v)
                            for k, v in record.items()})
            return record

        app_serves_record: dict = {"skipped": "the tests did not pass, so there is no app to start"}
        _serve_skip = app_serves_check_skip_reason(
            fctx, command_runtime=getattr(settings, "sandbox_command_runtime", "subprocess"),
            use_microvm=use_microvm)
        if _serve_skip:
            app_serves_record = {"skipped": _serve_skip}
        elif tests_passed:
            app_serves_record = _check_app_serves(changed_files)
            gates["app_serves"] = bool(app_serves_record.get("ok"))
        # F2: an applied template's two gates, ADDED to the above (stream S2, §2.3).
        _template_record = _template_gates(
            engine, run, sandbox, root=root,
            cwd=(root / last_verify_cwd) if last_verify_cwd and not Path(str(last_verify_cwd)).is_absolute()
            else _gate_app_dir(changed_files),
            changed_files=changed_files, tests_passed=bool(tests_passed), use_microvm=use_microvm,
            stack_plan=_last_stack_plan[0], serve=app_serves_record)
        if _template_record:
            gates.update(_template_record["gates"])
        # A SECRET IN QA'S FIXTURE GOES BACK TO QA. The coder may not edit tests and QA was never
        # re-run, so this finding used to survive every repair round (crun_b4613dcf,
        # crun_ce7e8841). One narrow test-author turn changes only the flagged lines, then the
        # gates re-run unchanged. Findings in implementation files stay the coder's.
        fixture_repair_record: Optional[dict] = None
        if _template_record and gates.get("no_committed_secrets") is False:
            from . import fixture_secret_repair as _fsr

            _scan = ((_template_record.get("evidence") or {}).get("secret_scan") or {})
            _qa_f, _coder_f = _fsr.split_secret_findings(
                _scan.get("findings") or [],
                qa_owns=lambda p: _qa_authors_tests and _is_test_path(p))
            if _qa_f:
                _retry_of_secret_fail = _fsr.parent_failed_on_test_secrets(fctx)
                if use_microvm:
                    fixture_repair_record = {
                        "attempted": False, "findings": _qa_f,
                        "skipped": "the micro-VM lane has no in-place QA turn; findings stand"}
                else:
                    with _transaction(engine) as c:
                        _phase(c, "fixture_repair")
                        emit_event(c, project_id, "code_task.fixture_repair_started", "boss",
                                   "code_task_run", run_id,
                                   {"findings": _qa_f[:20], "coder_findings": len(_coder_f),
                                    "retry_of_secret_failure": _retry_of_secret_fail})

                    def _fixture_qa_turn(prompt: str) -> dict:
                        nonlocal cost
                        set_llm_context(stage="write_tests")
                        _a, _m = _route("write_tests")  # the TEST AUTHOR's role, not the coder's
                        _r = _a.run_role(prompt, root, model=_m)
                        cost += int(_r.get("cost_usd_micros") or 0)
                        return _r

                    from ..templates.secret_scan import scan_files as _scan_files

                    fixture_repair_record = _fsr.repair_fixture_secrets(
                        root=root, findings=_qa_f, run_qa=_fixture_qa_turn,
                        rerun_tests=lambda: bool(_run_verify(record=False).ok),
                        tests_passed_before=bool(tests_passed), test_cmd=test_cmd,
                        rescan=lambda files: _scan_files(files))
                fixture_repair_record["retry_of_secret_failure"] = _retry_of_secret_fail
                fixture_repair_record["coder_findings"] = len(_coder_f)
                if fixture_repair_record.get("attempted") and not fixture_repair_record.get("reverted"):
                    # THE GATES RE-RUN, exactly as strict, on the repaired tree.
                    changed_files = {fc.path: fc.content for fc in sandbox.diff()}
                    _template_record = _template_gates(
                        engine, run, sandbox, root=root,
                        cwd=(root / last_verify_cwd) if last_verify_cwd and not Path(str(last_verify_cwd)).is_absolute()
                        else _gate_app_dir(changed_files),
                        changed_files=changed_files, tests_passed=bool(tests_passed),
                        use_microvm=use_microvm, stack_plan=_last_stack_plan[0],
                        serve=app_serves_record)
                    if _template_record:
                        gates.update(_template_record["gates"])
                    fixture_repair_record["gate_after"] = bool(gates.get("no_committed_secrets"))
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.fixture_repair_finished", "boss",
                               "code_task_run", run_id,
                               {k: fixture_repair_record.get(k) for k in
                                ("repaired", "reverted", "reasons", "gate_after", "skipped",
                                 "changed_files", "cost_usd_micros")})
        _tpl_gates = dict(gates) if _template_record else ({} if _tpl_applies else None)

        if _weakened and _retirement_allowed:
            with _transaction(engine) as c:
                c.execute(sql(
                    "UPDATE code_task_runs SET finalize_ctx="
                    "COALESCE(finalize_ctx,'{}'::jsonb) || jsonb_build_object("
                    "'retired_tests', CAST(:r AS JSONB)), updated_at=now() WHERE id=:id"),
                    {"r": json.dumps(_weakened), "id": run_id})
                emit_event(c, project_id, "code_task.tests_retired", "boss",
                           "code_task_run", run_id,
                           {"retired": _weakened,
                            "declared_by": "task spec (allow_test_retirement)",
                            "note": "surfaced on the PR so a human can reverse it"})
        if do_separate_tests:
            gates["tests_written_first"] = bool(test_files)
            gates["coder_did_not_edit_tests"] = tests_untouched
        _other_app_files: list[str] = []
        _app_scope_note: list[Optional[str]] = [None]
        _app_scope_said = [False]

        def _app_scope_record() -> dict:
            return {"app": _write_scope[0], "other_app_files": _other_app_files[:40],
                    **({"unjudged": _app_scope_note[0]} if _app_scope_note[0] else {})}

        def _whole_change_paths() -> Optional[list[str]]:
            """THE PULL REQUEST'S WHOLE CHANGE, not this attempt's (whole_change): the tree
            against the merge base of the PR's base branch and the work, renames off — never a
            two-dot diff against the base's tip, which counts what other apps merged since. A
            shallow checkout is deepened to reach it. None without one (the micro-VM substrate,
            no history to be had): what still differs cannot be told, so the gate is not judged
            rather than judged on paths an earlier attempt may have restored."""
            fallback = None
            base = str((_release_target or {}).get("pr_base") or repo_base_branch or "").strip()
            if use_microvm or not base or sandbox is None:
                return fallback
            ref = f"refs/remotes/origin/{base}"
            from . import whole_change
            from .git_safety import tree_git

            def _fetch(*args: str) -> None:
                sandbox._git(["fetch", *args], redact=token or None)  # noqa: SLF001

            try:
                have = tree_git(root, "rev-parse", "--verify", "--quiet", ref, timeout=20)
                if have is None or have.returncode != 0:
                    _fetch("--depth", "50", "origin", f"{base}:{ref}")

                def _deepen() -> None:
                    _fetch("--deepen", "200", "origin", f"{base}:{ref}")
                    try:
                        _fetch("--deepen", "200", "origin", work_branch)
                    except Exception:  # noqa: BLE001 — a first build's branch is not pushed yet
                        pass

                paths = whole_change.paths_since_base(root, ref, deepen=_deepen)
            except Exception:  # noqa: BLE001 — the lineage's own record still judges
                _log_caught(logger)
                paths = None
            return paths if paths is not None else fallback

        def _judge_stayed_in_app() -> None:
            """THE DIFF STAYS IN ITS APP (ENT-REC-51): a change to another app's files — a
            sibling of the app this build is for, in a repository of several — fails
            `stayed_in_app`, whichever turn wrote it. No scope, no gate."""
            if not _write_scope[0]:
                return
            _change = _whole_change_paths()
            if _change is None:
                # NOT JUDGED, SAID SO: no merge base to measure the pull request's change from.
                _app_scope_note[0] = ("not judged: BOSS could not find where this branch left "
                                      "its base, so it cannot tell which files the pull request "
                                      "still changes")
                gates.pop(STAYED_IN_APP_GATE, None)
                if not _app_scope_said[0]:
                    _app_scope_said[0] = True
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.app_scope_unjudged", "boss",
                                   "code_task_run", run_id,
                                   {"app": _write_scope[0], "why": _app_scope_note[0]})
                return
            _app_scope_note[0] = None
            _other_app_files[:] = _app_root_mod.foreign_app_paths(
                root, _change, _write_scope[0], exempt=_write_exempt)
            gates[STAYED_IN_APP_GATE] = not _other_app_files
            try:
                evidence["app_scope"] = _app_scope_record()
            except NameError:  # the first judgement runs before `evidence` exists (below)
                pass
            if _other_app_files:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.other_app_changed", "boss",
                               "code_task_run", run_id,
                               {"app": _write_scope[0], "files": _other_app_files[:40]})

        def _other_app_note() -> str:
            return (f"THE CHANGE EDITS ANOTHER APP'S FILES. This build is for `{_write_scope[0]}/`;"
                    " restore each of these to the base branch and make the change inside "
                    f"`{_write_scope[0]}/` instead:\n"
                    + "\n".join(f"- {f}" for f in _other_app_files[:40]))

        _judge_stayed_in_app()

        #: THE APPROVED PLAN IS THE SCOPE (build_coverage, G20/G27): its record, once judged.
        _coverage_record: dict = {}

        def _judge_plan_complete() -> None:
            """Every package the approved plan lists has files on the tree the PR will carry,
            and every file a person said to remove is gone. Nothing to check, no gate."""
            if use_microvm or _recheck:
                return
            try:
                _pd = fctx.get("parent_design") if isinstance(fctx.get("parent_design"), dict) \
                    else {}
                _planned = _build_coverage.planned_components(
                    design if isinstance(design, dict) else None,
                    carried=fctx.get(_build_coverage.KEY) or (),
                    extra_text=str((_pd or {}).get("plan") or ""))
                _removals = [str(x) for x in fctx.get(_build_coverage.REMOVALS_KEY) or [] if x]
                if not _planned and not _removals:
                    return
                for _pc in _planned:
                    if _pc not in _write_exempt:
                        _write_exempt.append(_pc)
                _rec = _build_coverage.check(root, _planned, _removals)
            except Exception:  # noqa: BLE001 — a check that cannot run never invents a failure
                _log_caught(logger)
                return
            _coverage_record.clear()
            _coverage_record.update(_rec)
            gates[_build_coverage.GATE] = bool(_rec["ok"])
            try:
                evidence[_build_coverage.GATE] = dict(_rec)
            except NameError:  # the first judgement runs before `evidence` exists (below)
                pass
            if not _rec["ok"]:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.plan_incomplete", "boss",
                               "code_task_run", run_id,
                               {"missing": _rec["missing"], "still_present": _rec["still_present"],
                                "words": _rec["words"]})

        _judge_plan_complete()

        #: THE DEPLOY'S OWN VALIDATOR ON THE MANIFESTS THIS CHANGE WRITES (deploy_manifest_gate).
        _manifest_record: dict = {}

        def _judge_deploy_manifest() -> None:
            """Every boss.deploy.yaml the pull request adds or changes parses exactly as Infra ›
            Deploy will parse it. No manifest in the change, no gate."""
            if use_microvm:
                return
            try:
                _paths = _whole_change_paths()
                if _paths is None:
                    _paths = ([fc.path for fc in sandbox.diff()] if sandbox is not None
                              else list(changed_files))
                _rec = _deploy_manifest_gate.check(root, _paths)
            except Exception:  # noqa: BLE001 — a check that cannot run never invents a failure
                _log_caught(logger)
                return
            _manifest_record.clear()
            if not _rec["checked"]:
                gates.pop(_deploy_manifest_gate.GATE, None)
                return
            _manifest_record.update(_rec)
            gates[_deploy_manifest_gate.GATE] = bool(_rec["ok"])
            try:
                evidence[_deploy_manifest_gate.GATE] = dict(_rec)
            except NameError:  # the first judgement runs before `evidence` exists (below)
                pass
            if not _rec["ok"]:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.deploy_manifest_invalid", "boss",
                               "code_task_run", run_id, {"invalid": _rec["invalid"][:10]})

        _judge_deploy_manifest()
        _brief_missing: list[str] = []
        if _named_tests and not _recheck:
            # HELD TO ITS OWN BRIEF (BOSSAPP-1330): every test the brief or its plan names exists
            # in the suite, and ran where the suite's output lists what it ran.
            _brief_missing = _brief_tests.missing(
                _named_tests, root,
                _all_test_paths(root),
                official_verify_output or "")
            gates["brief_tests_written"] = not _brief_missing
            if _brief_missing:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.brief_tests_missing", "boss",
                               "code_task_run", run_id,
                               {"named": _named_tests[:40], "missing": _brief_missing[:40]})
        if _items and do_separate_tests and _items_uncovered:
            # EVERY BRIEF ITEM IS TESTED OR EXCUSED (BOSSAPP-1355): a test that exists, or the
            # test writer's word that no unit test can judge it (never for a source-code finding).
            gates["brief_tests_written"] = False
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.brief_items_uncovered", "boss",
                           "code_task_run", run_id,
                           {"items": len(_items), "uncovered": _items_uncovered[:80]})
        # BOUND BEFORE THE BRANCH THAT FILLS IT.
        #
        # This was declared inside `if do_review:` and read at the bottom of the function
        # regardless, so every run with do_review False -- which is every run at risk_tier 0 --
        # died with "cannot access local variable 'skipped_seats'". It is a UnboundLocalError,
        # so it surfaced as reason_code=pipeline_exception / failure_class=infra, which reads as
        # a platform problem rather than a two-line bug.
        skipped_seats: dict[str, str] = {}
        _prev_reviewed_files: Optional[dict[str, str]] = None
        if do_review:
            # SEVERITY-CALIBRATED: a NIT must not sink a phase the way a BLOCKER does. Findings
            # below the threshold are carried in `deferred_findings` and spawned as their own
            # task after the PR opens, so nothing the reviewer caught is lost.
            _rev_pass, _blocking, _deferred = _review_gate_from_findings(
                r3.get("summary", ""), verdict,
                _quality_bar.review_block_severity(_qbar, _qinfo.get("review_severity")))
            deferred_findings = _deferred
            _set_review(_rev_pass, _deferred)
            gates["security_clean"] = sec_verdict == "clean"
            # A SEAT THE PROFILE DID NOT CONVENE IS NOT A FAILED CHECK.
            # Removing a reviewer from the panel while leaving its gate expecting a verdict
            # made that gate FAIL ("not_run" != "clean"), and a failing gate is exactly what
            # the in-run convergence loop below tries to fix — by running the very reviewer
            # the profile had disabled, one at a time instead of in parallel. So `lean` ran
            # the full adversarial review anyway, slower. Measured on crun_9b8e732b:
            # review_code 11 turns/$0.66 + security_check 10 turns/$0.56 on a run whose
            # panel was ["regression"].
            # Mark them satisfied-because-not-applicable, and record WHY in the evidence so
            # the PR still says plainly that no reviewer looked at this.
            for _seat, _gate in _seat_policy.SEAT_GATES.items():
                _why_skipped = _seat_policy.skip_reason(_seat, enabled_seats, profile)
                if _why_skipped and _config_only and _seat in _co_guards.CONFIG_ONLY_SKIPS:
                    _why_skipped = _co_guards.CONFIG_ONLY_WHY
                if _why_skipped:
                    # The flow treats it as satisfied; the RECORD says skipped, never passed
                    # (gates_skipped → _record_quality_gate, the PR, the console, the
                    # retrospective — all read seat_policy).
                    gates[_gate] = True
                    # NB: `evidence` is not bound until further down, so collect here and
                    # merge below. Reading it here would NameError exactly when a profile
                    # skips a seat — i.e. on every lean run.
                    skipped_seats[_seat] = _why_skipped
            if mutation_caught is not None and not _strength_advisory:
                gates["tests_strong_enough"] = mutation_caught
            if regressions_ok is not None:
                _set_nothing_broke(regressions_ok)
            # block on explicit drift, and on a check that never saw the change (review_input)
            _set_consistent(cons_verdict, r6.get("summary", ""))

            # THE ACCEPTANCE CHECK (acceptance_gate.py, BOSSAPP-1211): the WHOLE branch held
            # against the root run's must-haves and the PRD's tested-and-gating list, by an
            # LLM reviewer on the consistency lane, plus the required stack's manifest. Before
            # the gate decision, so a missing must-have is decided like any other fact.
            def _run_acceptance_check(**kwargs) -> tuple[dict, int]:
                # Every check is a row and its gaps are ledger rows (BOSSAPP-1216), after the
                # reviewer's model calls, in a transaction of its own.
                rec, spent = _judge_acceptance_check(**kwargs)
                _ledger_acceptance_check(engine, run_id, project_id, rec, root=review_root)
                return (_acceptance_gate.keep_history(_acceptance_history, rec,
                                                      _acceptance_judged,
                                                      keep_on_not_run=_recheck), spent)

            def _judge_acceptance_check(max_turns: Optional[int] = None,
                                        max_budget_usd: Optional[float] = None,
                                        batch_size: Optional[int] = None) -> tuple[dict, int]:
                _stack: dict = {}
                _source: dict = {"root": True}
                try:
                    # The ticket's prose is read by a model BEFORE the check's transaction
                    # opens (BOSSAPP-1233): no model call inside an open transaction (1232).
                    set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id,
                                    run_id=run_id, stage=_acceptance_gate.SEAT)
                    _acceptance_gate.prepare_contract(engine, run_id=run_id, fctx=fctx,
                                                      own_spec=spec, agent=consistency_agent,
                                                      model=consistency_model)
                    _head_sha: Optional[str] = None
                    _prior_acc: Optional[dict] = None
                    if review_root is not None:
                        try:
                            from .git_safety import tree_git

                            _hg = tree_git(review_root, "rev-parse", "HEAD", timeout=10)
                            _dg = tree_git(review_root, "status", "--porcelain", timeout=10)
                            if (_hg is not None and _hg.returncode == 0
                                    and _dg is not None and _dg.returncode == 0
                                    and not _dg.stdout.strip()):
                                _head_sha = _hg.stdout.strip() or None
                        except Exception:  # noqa: BLE001
                            _head_sha = None
                    with _transaction(engine) as c:
                        _acc_spec, _source = _acceptance_gate.items_spec(
                            c, run_id=run_id, fctx=fctx, own_spec=spec)
                        if _head_sha:
                            from .acceptance import checks as _checks
                            from .acceptance import ledger as _ledger

                            _lin = _ledger.lineage_of(c, run_id)
                            if _lin:
                                _prior_acc = _checks.latest(
                                    c, project_id=project_id,
                                    lineage_root_run_id=_lin["lineage"],
                                    layer="build_gate", head_sha=_head_sha)
                    if _head_sha and _prior_acc is None:
                        _cand = _acceptance_judged.get("record")
                        if isinstance(_cand, dict) and str(_cand.get("head_sha") or "") == _head_sha:
                            _prior_acc = _cand
                    _items = _acceptance_gate.acceptance_items(_acc_spec)
                    _dropped = _acceptance_gate.items_dropped(_acc_spec)
                    _stack = _acceptance_gate.stack_manifest_check(review_root, _acc_spec)
                    document_check = (document_route.current()
                                      if document_route is not None else None)
                    if document_check is not None and not _source.get("ticket_id"):
                        record = pushed_review.documentation_acceptance(
                            _items, stack=_stack, source=_source, dropped=_dropped,
                            head=reviewed_document_head, paths=submitted_paths, check=document_check,
                            verdict=verdict, votes=votes, suspect=_suspect_seats)
                        if record is not None:
                            return record, 0
                    if not _items:
                        return _acceptance_gate.judge([], None, _stack, root=review_root,
                                                      source=_source), 0
                    set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id,
                                    run_id=run_id, stage=_acceptance_gate.SEAT)
                    _turns = max_turns or int(getattr(
                        settings, "code_agent_review_max_turns", 16) or 16)
                    # EVERY ITEM IS JUDGED: one pass per MAX_ITEMS batch (run_check).
                    # An escalation that LIFTS the ceiling which stopped a pass passes it here
                    # (acceptance_gate.escalation_plan); otherwise the session's own ceiling.
                    _ceiling = ({"max_budget_usd": float(max_budget_usd)}
                                if max_budget_usd is not None else {})
                    return _acceptance_gate.run_check(
                        _items, title=title, stack=_stack, root=review_root, source=_source,
                        dropped=_dropped, batch_size=batch_size,
                        prior=_prior_acc, head_sha=_head_sha,
                        # The run's own recorded test command, when it passed (AR-31).
                        checks=([{"command": test_cmd, "ok": True}]
                                if test_cmd and tests_passed else []),
                        ask=lambda prompt: consistency_agent.run_role(
                            prompt + _items_judge_note, review_root, read_only=True,
                            model=consistency_model,
                            max_turns=_turns, **_ceiling))
                except Exception as exc:  # noqa: BLE001 — a check that could not run is not a pass
                    _log_caught(logger)
                    rec = _acceptance_gate.judge([], None, _stack, root=None, source=_source)
                    if rec["verdict"] in ("no_items", "met"):
                        rec["verdict"] = "not_run"
                    # The class only: an exception's text can carry a connection URL.
                    rec["why"] = f"the check could not run ({type(exc).__name__})"
                    return rec, 0

            if _acceptance_gate.SEAT in enabled_seats:
                with _transaction(engine) as c:
                    _phase(c, _acceptance_gate.SEAT)
                _acceptance_record, _acc_cost = _run_acceptance_check()
                cost += _acc_cost
                _set_acceptance_gate(_acceptance_record)
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.acceptance_checked", "boss",
                               "code_task_run", run_id,
                               {"verdict": _acceptance_record.get("verdict"),
                                "counts": _acceptance_record.get("counts"),
                                "missing": _acceptance_record.get("missing"),
                                "stack_missing": (_acceptance_record.get("stack") or {})
                                .get("missing") or []})
        if iac_result is not None:
            gates.update(_iac_gates(iac_result))

        steps_run = ((["prd_design"] if (design or {}).get("source") == "approved_prd"
                      else ["standards", "spec", "plan", "review_plan"]) if do_design else []) \
            + (["write_tests"] if do_separate_tests else []) + ["implement"] \
            + (["review_code", "security_check", "check_tests", "run_all_tests", "consistency_check"]
               if do_review else []) \
            + (["iac_verify"] if iac_result is not None else []) \
            + (["serve_check"] if "app_serves" in gates else [])
        if _config_only:
            steps_run = [st for st in steps_run if st not in _co_guards.CONFIG_ONLY_SKIPS]
        workspace_evidence = bind_test_outcomes(
            workspace_evidence or {}, tests_passed=bool(tests_passed),
        )
        from .independence import assess_independence, independence_gate as _ig
        _reviewer_independence = {}
        try:
            _ria = assess_independence(
                (build_engine, r2.get('model') or None),
                [(review_engine, r3.get('model') or None)])
            _rig = _ig(_ria, required_level=str(getattr(
                settings, 'independence_required_level', 'family') or 'family'))
            _reviewer_independence = {'passed': bool(_rig.get('passed')),
                                       'level': _ria.get('min_level'),
                                       'required': _rig.get('required_level'),
                                       'reasons': _rig.get('reasons') or []}
        except Exception:  # noqa: BLE001 — a failed measurement reads as not independent
            _log_caught(logger)
            _reviewer_independence = {'passed': False, 'level': 'unknown',
                                       'required': 'family', 'reasons': ['not measured']}

        # The document route is re-proven for the record too: a checkout that moved after the
        # check answered fails the run here (DocumentRouteBroken), never a PR body about it.
        document_check = document_route.current() if document_route is not None else None
        evidence = {
            "risk_tier": risk_tier,
            "profile": profile["name"],
            **({"app_scope": _app_scope_record()} if _write_scope[0] else {}),
            **({"web_package_contract": _web_contract} if _web_contract is not None else {}),
            # A multi-service app: its services, the backend BOSS started and what ran against it.
            **({"stack_verify": dict(_stack_record)} if _stack_record else {}),
            # Named here (not written earlier) because `evidence` does not exist until this
            # point — writing to it above was a latent crash that would have fired precisely
            # when a run DID weaken an existing test, i.e. when the gate matters most.
            **({"weakened_existing_tests": _weakened[:20]} if _weakened else {}),
            **({"tampered_verify_manifest": _manifest_tampered[0]} if _manifest_tampered[0] else {}),
            # The broken-tests check, when no failing test could be named: UNKNOWN with why
            # (the same dict, so a later re-judgement updates it).
            "old_tests": _old_tests,
            # What BOSS started, and whether it answered — the receipt for the app_serves gate.
            "app_serves": app_serves_record,
            # F2: the applied template's gates' receipt (which template, its tests, the scan).
            **({"template": _template_record["evidence"]} if _template_record else {}),
            # The QA fixture repair of a secret-gate finding in its own tests, when one ran.
            **({"fixture_repair": fixture_repair_record} if fixture_repair_record else {}),
            "steps_run": steps_run,
            "cost_usd_micros": cost,
            "stage_costs": {
                "write_tests": int(r1.get("cost_usd_micros") or 0),
                "implement": int(r2.get("cost_usd_micros") or 0),
                # #9: whole refute panel (all seats), not just the representative seat r3.
                "review_code": review_cost or int(r3.get("cost_usd_micros") or 0),
                "security_check": int(r4.get("cost_usd_micros") or 0),
                "check_tests": int(r5.get("cost_usd_micros") or 0),
                "consistency_check": int(r6.get("cost_usd_micros") or 0),
            },
            # #9 refute-panel verifier hardening: how many independent adversarial reviewers
            # judged, and the confidence (fraction that could NOT refute). None => single-pass
            # legacy path (panel disabled / not run).
            "review_panel_size": panel_size,
            "review_confidence": review_confidence,
            # Seats whose review did not see the change (review_input), and why. Their gates
            # fail as HOLLOW_GATE_REASON and the check is re-run, never the coder.
            "review_hollow": dict(_hollow_seats),
            # Seats whose verdict is suspect: the live tree changed while they sat and no
            # concurrent verify explains it (readonly_guard).
            "review_suspect": dict(_suspect_seats),
            # BOSSAPP-1000: the LLM seats sat ONE session (which seats, and any that fell
            # back to their own); absent = the pre-merge shape (refute panel / fix lane).
            **({"review_panel_merged": dict(_merged_record)} if _merged_record else {}),
            "review_change_files": len(_review_change.paths),
            # THE ACCEPTANCE CHECK (acceptance_gate.py): per-item met/partial/missing with file
            # evidence, and its findings as FINDING lines for the checks-failing PR and follow-up.
            **({_acceptance_gate.KEY: _acceptance_record,
                _acceptance_gate.SUMMARY_KEY: _acceptance_gate.findings_summary(
                    _acceptance_record)} if _acceptance_record else {}),
            # The same list object: later checks of this run append to it in place.
            _acceptance_gate.HISTORY_KEY: _acceptance_history,
            "security_verdict": sec_verdict,
            "consistency_verdict": cons_verdict,
            # IaC verify lane (T3): the full per-step JSON result rides the quality-gate
            # evidence / review packet like the other stage summaries (None = no IaC in
            # the diff, lane not run).
            "iac_verify": iac_result.to_dict() if iac_result is not None else None,
            # T4: whether the task itself was classified IaC (infrastructure persona
            # applied to the qa/impl/solo prompts; routing recorded in finalize_ctx).
            "iac_task": iac_task,
            "mutation_caught": mutation_caught,
            # Pass 1: the probe's verdict is information; the More tests pass owns strength.
            "tests_strength": ({"advisory": True, "mutation_caught": mutation_caught,
                                "why": "pass 1 tests cover the critical paths only (no P2); "
                                       "the More tests pass owns test strength"}
                               if _strength_advisory and mutation_caught is not None else None),
            "regressions_ok": regressions_ok,
            # L1: the final baseline classification (caused/pre_existing/environment), so a
            # failure never caused by this change is named as such on the PR, not hidden.
            **({"baseline": baseline_record.as_dict()} if baseline_record is not None else {}),
            # Sub-threshold review findings ship WITH the change and become their own task —
            # recorded here so the receipt shows what was knowingly deferred, not hidden.
            "deferred_findings": deferred_findings,
            "test_arbitrations": test_arbitrations,
            "panel_parallel": panel_parallel,
            "design": design,
            "assumptions": list((design or {}).get("assumptions") or []),
            "plan_ok": design.get("plan_ok") if do_design else None,
            # Resolved per-step routing (VAG B2): model=None means the engine's default ran —
            # fall back to what the step actually reported.
            "stage_models": {
                s: r.get("model") or {"write_tests": r1, "implement": r2, "review_code": r3,
                                      "security_check": r4, "check_tests": r5,
                                      "consistency_check": r6}.get(s, {}).get("model")
                for s, r in stage_routes.items()
            },
            "stage_engines": {s: r.get("engine") for s, r in stage_routes.items()},
            # Every stage's route (model_router): tier, reason, escalation, and the signals.
            "routing": stage_router.evidence(),
            "engine": stage_routes.get("implement", {}).get("engine", build_engine),
            "build_engine": build_engine,
            "review_engine": review_engine,
            # The build's database decision (build_services.decide), shown on the build page.
            **({"build_database": dict(_build_database)} if _build_database else {}),
            "model": r2.get("model") or r2.get("usage", {}).get("model"),
            "review_model": (r3.get("model") or r3.get("usage", {}).get("model")
                             or r4.get("model") or r6.get("model")),
            "substrate": "microvm" if use_microvm else "local",
            "sandbox_task_ids": guest_vm_ids,
            "test_author_independent": do_separate_tests,
            # The tests the brief names and the ones the suite lacks (BOSSAPP-1330).
            "brief_tests": {"named": _named_tests[:40], "missing": _brief_missing[:40],
                            "items": len(_items), "items_uncovered": _items_uncovered[:80]},
            "brief_items": _items_record,
            # MEASURED, NOT ASSERTED (BOSSAPP-960): this flag used to be `do_review` — "a
            # review ran" — which read as independence on gates and dashboards while the
            # reviewer was the builder's own model. It now says what is true: a review ran AND
            # its lane is separated from the builder's (independence.separation). The full
            # assessment rides beside it for the gate pages.
            "reviewer_independent": do_review and bool(_reviewer_independence.get("passed")),
            "reviewer_independence": _reviewer_independence,
            "tests_passed": official_tests_passed, "adversarial_verdict": verdict,
            "test_files": test_files, "impl_files": impl_files,
            # What the repository already declares about how its apps run (a boss.deploy.yaml
            # the build did not write): preview and deploy read it (app_manifest).
            "repo_manifests": _deploy_manifests_in(root),
            # WHAT THE APP IS, from its own tree (preview_service.app_tree_kind): a service or
            # library's failed workflow Preview is skipped, never an app's (BOSSAPP-1308).
            "app_kind": _app_kind_of(root, _app_scope),
            **({"documentation_review": {"submitted_paths": submitted_paths,
                                         "check": document_check.command,
                                         "exit_code": document_check.exit_code,
                                         "application_tests": "not_applicable"}}
               if document_check is not None else {}),
            "test_command": document_check.command if document_check is not None else test_cmd,
            "test_exit_code": official_test_exit,
            "verify_cwd": last_verify_cwd,
            "last_verify_output": official_verify_output or last_verify_output,
            "tests": (
                [{
                    "command": last_verify_command or test_cmd,
                    "exit_code": test_exit_code,
                    "timed_out": False,
                    "ok": bool(tests_passed) and not _command_cannot_run(
                        last_verify_command or test_cmd, root, last_verify_cwd, use_microvm),
                    **({"failed_check": _failed_check[0]}
                       if _failed_check[0] and not tests_passed else {}),
                }]
                if test_cmd and test_exit_code is not None
                else []
            ),
            "files_changed": (len(impl_files) + len(test_files)) or None,
            "turns": (
                sum(
                    int((res or {}).get("turns") or ((res or {}).get("usage") or {}).get("turns") or 0)
                    for res in (r1, r2, r3, r4, r5, r6)
                    if isinstance(res, dict)
                ) or None
            ),
            # VAG Phase 3 repair loop: how many evidence-fed retries the implementer used
            # (0 = passed/failed first try) and the per-attempt outcome trail.
            "repair_attempts": repair_attempts, "repair_max": max_repair,
            "repair_log": repair_log, "impl_escalated_recovered": escalated_recovered,
            # INPUT FIDELITY (input_fidelity): the last attempt's verdict and the validator's
            # record (findings before, fixes, findings after) the step output carries.
            **({_input_fidelity.STATE_KEY: _fidelity} if _fidelity is not None else {}),
            **({_input_fidelity.VALIDATION_KEY: _validation} if _validation is not None else {}),
            "quality_passes": quality_passes_used,
            "ui_evidence": (workspace_evidence or {}).get("ui_evidence") or {},
            "ux_evidence": (workspace_evidence or {}).get("ux_evidence") or {},
            "capability_evidence": (workspace_evidence or {}).get("capability_evidence") or {},
            "interface_evidence": (workspace_evidence or {}).get("interface_evidence") or {},
            "qa_summary": r1.get("summary", "")[:400],
            "impl_summary": r2.get("summary", "")[:400],
            "review_summary": r3.get("summary", "")[:4000],
            "review_seat": review_seat,
            "security_summary": r4.get("summary", "")[:4000],
            "consistency_summary": r6.get("summary", "")[:1500],
        }
        # THE FINAL DIFF CAN STILL RAISE (G19): a sensitive path the plan did not name lifts the
        # merge gate to tier 3, with the paths, whatever the plan's tier was.
        try:
            with _transaction(engine) as c:
                _plan_gate_rec = c.execute(sql(
                    "SELECT state->'gate_tier' FROM code_task_runs WHERE id = :id"),
                    {"id": run_id}).scalar()
            if isinstance(_plan_gate_rec, str):
                _plan_gate_rec = json.loads(_plan_gate_rec)
        except Exception:  # noqa: BLE001 — no plan record: the diff is judged on its own
            _log_caught(logger)
            _plan_gate_rec = None
        _diff_raise = _diff_gate_tier(
            engine, project_id=project_id, run_id=run_id, spec={**spec, "title": title},
            changed=list(changed_files or {}), rigor_tier=risk_tier,
            root=None if use_microvm else root,
            plan_gate=_plan_gate_rec if isinstance(_plan_gate_rec, dict) else None)
        if _diff_raise:
            evidence["risk_tier"] = 3
            evidence["gate_tier_raised"] = _diff_raise
        if getattr(gates, "not_applicable", None):
            evidence["gates_skipped"] = {**dict(evidence.get("gates_skipped") or {}),
                                         **gates.not_applicable}
            # NOT APPLICABLE TO THIS KIND OF CHANGE (a config-only change's new-tests and
            # consistency gates): skipped, and never "needed" by a later, stricter bar
            # (quality_bar.production_needs) — no build of this change could ever run them.
            evidence["gates_not_applicable"] = dict(gates.not_applicable)
        if skipped_seats:
            # Record NOT-RUN seats on the run. `lean` marking these gates satisfied must never
            # read as "a reviewer approved this" — the PR has to say plainly that none looked.
            evidence.update({f"{k}_skipped": v for k, v in skipped_seats.items()})
            evidence["gates_skipped"] = {**dict(evidence.get("gates_skipped") or {}),
                                         **{_seat_policy.SEAT_GATES[k]: v
                                            for k, v in skipped_seats.items()}}

        # No gate judges a build whose engine could not run: its verdict is the harness's.
        _stop_on_harness_failure("quality gate")
        with _transaction(engine) as c:
            c.execute(sql("UPDATE code_task_runs SET state=CAST(:s AS JSONB), "
                           "usage=jsonb_build_object('cost_usd_micros', CAST(:cost AS bigint), "
                           "'model', CAST(:m AS text)), updated_at=now() WHERE id=:id"),
                      {"s": json.dumps(evidence), "cost": cost,
                       "m": evidence.get("model"), "id": run_id})
            qg_id, qg_status = _record_quality_gate(
                c, run_id=run_id, project_id=project_id, task_id=task_id, job_id=job_id,
                evidence=evidence, gates=gates)

        # Materialise the panel's findings as comments NOW — before any fix round runs — so the
        # implementer, the pull request and list_review_comments all read one recorded set
        # rather than three renderings of the same prose at three different moments. Placed
        # after `evidence` is assembled, for the reason the comment inside it already gives.
        _record_review_comments(engine, run_id, project_id, evidence)
        if do_review:
            _record_review_round(engine, run_id, project_id, round_i=0, seats={
                "review_code": {"verdict": verdict, "summary": r3.get("summary", ""),
                                "hollow": _hollow_seats.get("review_code")},
                "security_check": {"verdict": sec_verdict, "summary": r4.get("summary", ""),
                                   "hollow": _hollow_seats.get("security_check")},
                "consistency_check": {"verdict": cons_verdict, "summary": r6.get("summary", ""),
                                      "hollow": _hollow_seats.get("consistency_check")}},
                reviewed=repair_review_scope.snapshot(_review_change))
            _prev_reviewed_files = dict(_review_change.files)

        # ADVISORY first pass (web build, review=False): a failing quality check is SURFACED
        # (advisory_failing_gates → shown in the UI) but must NOT block. Record it and FALL THROUGH
        # to the PR-open path below so there's always a result to iterate on. (The earlier bug set
        # failing=[] but stayed inside the `!= pass` block, so it still blocked with an empty list.)
        if qg_status != "pass":
            failing = [k for k, v in gates.items() if not v]

            # IN-RUN CONVERGENCE: when the only failures are JUDGMENT gates, the agents
            # converse instead of blocking or re-running the pipeline — the panel's
            # concrete findings go back to the implementer (resuming its warm session,
            # so the context is cache reads), the frozen tests re-verify, and ONLY the
            # failed judges re-review the delta. Ships when every gate turns green;
            # falls back to the legacy paths below if it can't converge.
            # An experiment's arm (experiments.ARM_KNOBS) may set this build's rounds.
            _spec_rounds = spec.get("review_rounds") if isinstance(spec, dict) else None
            inrun_max = effective_review_rounds(
                _spec_rounds if isinstance(_spec_rounds, int)
                else getattr(settings, "code_review_inrun_max_rounds", 2))
            # ONE FIX ROUND FOR FAILING TESTS (a test two warm rounds could not satisfy is not
            # satisfied by a third: Notes Lite spent 16 minutes on rounds 2-3), and ALWAYS ONE
            # for a blocking finding from any judgment seat: review, security, consistency or a
            # weak suite. Test gates and security findings are convergeable for the reasons in
            # warm_fix_rounds; so is `tests_strong_enough`, whose absence from this set skipped
            # the round for every seat on crun_2d097414 ("Round 1 of 1"). With no warm session
            # (a streamed implement), the round starts a fresh one with the same findings.
            _convergeable = _CONVERGEABLE

            def _tpl_evidence() -> dict:
                return dict((_template_record or {}).get("evidence") or {})

            def _coder_owned_secrets() -> bool:
                # Every remaining secret finding is in a file the coder wrote (QA's go back to
                # QA first, fixture_secret_repair): the implementer's warm session removes it.
                _fs = (_tpl_evidence().get("secret_scan") or {}).get("findings") or []
                return bool(_fs) and not any(
                    _qa_authors_tests and _is_test_path(str(f.get("path") or "")) for f in _fs)

            inrun_max = warm_fix_rounds(failing, configured=inrun_max,
                                        repair_attempts=repair_attempts, use_microvm=use_microvm,
                                        template_evidence=_tpl_evidence(),
                                        coder_owned_secrets=_coder_owned_secrets())
            _fix_rounds_run = 0
            if verification_target.install_environment_failure(_install_fail[0]):
                inrun_max = 0
            if _recheck:
                inrun_max = 0          # a re-check reports; it never runs a fix round
            # THE LIGHT LANE: at most one fix round below production (quality_bar.fix_rounds).
            inrun_max = _quality_bar.fix_rounds(getattr(gates, "bar", _qbar), inrun_max)
            if inrun_max:
              try:  # a convergence failure must DEGRADE to the legacy paths, never kill the run
                for round_i in range(1, inrun_max + 1):
                    _fix_rounds_run = round_i
                    finding_bits = []
                    # TEST ARBITRATION: before making the implementer chase the oracle, establish
                    # that the oracle is right. An over-specified test is unsatisfiable, and every
                    # round spent against it is wasted.
                    if ("written_tests_pass" in failing
                            and getattr(settings, "code_test_arbiter_enabled", True)):
                        _tr = _run_verify()
                        if not _tr.ok and _install_fail[0]:
                            # BOSS's install failed, so no test ran: nothing for an arbiter to
                            # judge. The warm session gets npm's error and what to do.
                            finding_bits.append(verification_target.install_repair_evidence(
                                _install_fail[0], (_tr.stdout or "") + (_tr.stderr or "")))
                        elif not _tr.ok:
                            # A test_wrong ruling amends only the oracle (_arbitrate_tests).
                            if _arbitrate_tests(_tr.stdout, round_i) != "test_wrong":
                                finding_bits.append(
                                    "FAILING TESTS (the arbiter confirmed these tests are "
                                    "CORRECT — fix the implementation, do NOT touch the "
                                    "tests):\n" + (_tr.stdout or "")[:3000])
                    # THE REVIEW COMMENTS, as recorded when the review ran. One stored set is
                    # read here, posted on the pull request and shown by list_review_comments,
                    # so the implementer and a human are looking at the same thing. Operator
                    # comments sort first: a person who pointed at a line has said something
                    # more specific than a reviewer did, and a repair round is bounded.
                    _open = _open_review_comments(engine, run_id, project_id)
                    if _open:
                        finding_bits.insert(0, "REVIEW COMMENTS ON THIS CHANGE:\n"
                                            + review_comments.render_for_implementer(_open, root))
                    elif "code_review_passed" in failing:
                        # Nothing was recorded — a reviewer that emitted no parseable finding
                        # must still reach the implementer rather than be silenced.
                        finding_bits.append(_anchored_findings(
                            r3.get("summary") or "", root, stage="review_code",
                            header="ADVERSARIAL REVIEW FINDINGS:"))
                    if "consistent" in failing and not _open:
                        finding_bits.append(_anchored_findings(
                            r6.get("summary") or "", root, stage="consistency_check",
                            header="CONSISTENCY FINDINGS:"))
                    if "security_clean" in failing:
                        finding_bits.append(_anchored_findings(
                            r4.get("summary") or "", root, stage="security_check",
                            header="SECURITY FINDINGS:"))
                    if _acceptance_gate.GATE in failing and _acceptance_record:
                        # The must-haves the acceptance reviewer found missing, each with what
                        # it looked for: the warm round delivers them, the check re-runs after.
                        finding_bits.append(
                            "MUST-HAVES NOT DELIVERED (the acceptance check read the whole "
                            "branch; deliver each one for real — no stubs, no hard-coded demo "
                            "answers, in the required stack):\n"
                            + _acceptance_gate.findings_summary(_acceptance_record))
                    if STAYED_IN_APP_GATE in failing and _other_app_files:
                        finding_bits.append(_other_app_note())
                    if _build_coverage.GATE in failing and _coverage_record:
                        finding_bits.insert(0, _build_coverage.repair_brief(_coverage_record))
                    if _deploy_manifest_gate.GATE in failing and _manifest_record:
                        finding_bits.append(_deploy_manifest_gate.repair_brief(_manifest_record))
                    if "app_serves" in failing:
                        # The app's OWN error, not "preview timed out": this is what lets the
                        # implementer fix an ImportError instead of guessing at a port.
                        finding_bits.append(
                            "THE APP DOES NOT SERVE HTTP. "
                            + _app_serves_sentence(app_serves_record)[:2600]
                            + "\nFix the app (or its boss.preview.command) so that command "
                            "serves HTTP on $PORT.")
                    if "no_committed_secrets" in failing and _coder_owned_secrets():
                        # Path, line and rule only: the scan's report never repeats the value.
                        _sf = (_tpl_evidence().get("secret_scan") or {}).get("findings") or []
                        finding_bits.append(
                            "COMMITTED SECRET LITERALS (the secret scan; remove each one — read "
                            "the value from the environment (process.env / os.environ) and put "
                            "a placeholder such as ${NAME} or <your value> in examples and docs):\n"
                            + "\n".join(f"- {f.get('path')}:{f.get('line')} ({f.get('rule')})"
                                        for f in _sf[:30]))
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.inrun_convergence_round", "boss",
                                   "code_task_run", run_id,
                                   {"round": round_i, "of": inrun_max, "failing_gates": failing})
                        _phase(c, "implement")
                    # A TEST_WRONG round amends only the oracle — there is nothing for the
                    # implementer to do, and resuming it with an empty brief invites churn.
                    if finding_bits:
                        # BOSSAPP-780: record changes_requested and gate_failed as escalation
                        # signals INSIDE the run (not only on continuation runs).
                        from .model_router.escalation import REVIEW_GATES, build_escalation_handoff

                        if any(g in REVIEW_GATES for g in failing):
                            stage_router.signal("implement", "changes_requested")
                        if any(g not in REVIEW_GATES for g in failing):
                            stage_router.signal("implement", "gate_failed")
                        _prev_fix_route = dict(stage_routes.get("implement") or {})
                        set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id, run_id=run_id,
                                        stage="implement")
                        a_fix, m_fix = _route(
                            "implement",
                            warm_context_tokens=_warm_context_tokens[0] if impl_session_id else 0,
                            warm_fix_attempted=round_i > 1 or _warm_fix_attempted[0],
                            current_effort=_prev_fix_route.get("effort")
                            or getattr(settings, "build_effort_writing", None),
                        )
                        _fix_switched = (_prev_fix_route.get("engine"), _prev_fix_route.get("model")) != (
                            stage_routes["implement"].get("engine"),
                            stage_routes["implement"].get("model"),
                        )
                        # A ROUND THAT CHANGES NOTHING IS NOT A ROUND OF PROGRESS.
                        #
                        # Measured on a live loop (deepseek implementing, Claude reviewing): one
                        # fix round in two read the anchored comment, called two tools, edited
                        # NO file and returned a confident summary. The convergence budget is
                        # bounded, so a silent no-op spends a third of it and the next round
                        # starts from the same code with the same findings. Nothing in the run
                        # said so — the phase looked identical to one that worked.
                        _before = {fc.path: fc.content for fc in sandbox.diff()}
                        # The comments, numbered as shown, so the implementer's RESPONSE lines
                        # can be matched back and posted beside each one on the pull request.
                        _answered = review_comments.implementer_order(_open) if _open else []
                        # BOSSAPP-1029: any repair edit invalidates prior gate pass until re-verified.
                        _gate_tracker.invalidate(f"in-run fix round {round_i} started")
                        _fix_findings = "\n\n".join(finding_bits)
                        if _fix_switched:
                            # Escalated to a stronger model mid-run: start cold on the new model
                            # and pass failing tests + current diff + review findings.
                            _fix_findings = build_escalation_handoff(
                                review_findings=_fix_findings,
                                diff=_render_change_for_review(_before),
                                prior_attempts=round_i,
                                prior_model=str(_prev_fix_route.get("model")
                                                or _prev_fix_route.get("engine") or ""),
                                signal=("changes_requested"
                                        if any(g in REVIEW_GATES for g in failing)
                                        else "gate_failed"),
                            )
                        rfix = a_fix.run_role(
                            _targeted_fix_prompt(_fix_findings, round_i)
                            + ("\n" + review_comments.response_clause() if _answered else ""),
                            root, model=m_fix,
                            resume_session_id=None if _fix_switched else impl_session_id)
                        impl_session_id = rfix.get("session_id") or impl_session_id
                        cost += int(rfix.get("cost_usd_micros") or 0)
                        impl_session_id = _install_until_it_passes(
                            a_fix, m_fix, impl_session_id, "fix_round")
                        _remember_impl_session(a_fix, m_fix)
                        cost += _cost_extra[0]
                        _cost_extra[0] = 0
                        _after = {fc.path: fc.content for fc in sandbox.diff()}
                        if _answered:
                            _record_comment_responses(
                                engine, run_id, project_id, _answered, rfix.get("summary") or "",
                                round_i=round_i,
                                changed_files=[p for p in set(_before) | set(_after)
                                               if _before.get(p) != _after.get(p)])
                        if _after == _before:
                            logger.warning(
                                "code_task.fix_round_changed_nothing run=%s round=%s", run_id,
                                round_i)
                            with _transaction(engine) as c:
                                emit_event(c, project_id, "code_task.fix_round_noop", "boss",
                                           "code_task_run", run_id,
                                           {"round": round_i, "of": inrun_max,
                                            "failing_gates": failing,
                                            "cost_usd_micros": int(rfix.get("cost_usd_micros") or 0)})
                        r2 = {**r2, "summary": (rfix.get("summary") or r2.get("summary", ""))}
                    if "tests_strong_enough" in failing:
                        # A WEAK SUITE IS THE TEST AUTHOR'S TO FIX, never the implementer's (it
                        # may not edit tests): the lane that wrote them strengthens them against
                        # the bug the probe planted, and the probe re-runs below.
                        with _transaction(engine) as c:
                            _phase(c, "write_tests")
                        set_llm_context(routes=_route_ids(), db_engine=engine,
                                        project_id=project_id, run_id=run_id, stage="write_tests")
                        a_st, m_st = _route("write_tests")
                        r_st = a_st.run_role(
                            _strengthen_tests_prompt(criteria, (r5 or {}).get("summary") or "",
                                                     round_i),
                            root, model=m_st)
                        cost += int(r_st.get("cost_usd_micros") or 0)
                    if _remediation:
                        # A REVIEW-FIX ROUND WRITES THE TARGET TOO: the ruleset's autofix policy
                        # is enforced again (a `human` / `never` rule's lines put back, the
                        # finding left "Needs you" with `proposed`), and the record refreshed.
                        _fidelity = _fidelity_check(engine, run_id, root, _remediation, sandbox,
                                                    summary=r2.get("summary"), test_cmd=test_cmd)
                        _validation = _fidelity.pop("_validation", None)
                        gates[_input_fidelity.GATE] = bool(_fidelity.get("ok"))
                        evidence[_input_fidelity.STATE_KEY] = _fidelity
                        if _validation is not None:
                            evidence[_input_fidelity.VALIDATION_KEY] = _validation
                    # Re-verify against the oracle. `nothing_broke` is the same full-suite run
                    # (regressions_ok = panel["full"]), so one execution refreshes both gates.
                    _post = _run_verify()
                    tests_passed = bool(_post.ok)
                    official_tests_passed = tests_passed
                    official_test_exit = _post.exit_code
                    official_verify_output = last_verify_output
                    gates["written_tests_pass"] = tests_passed
                    if "nothing_broke" in gates:
                        _set_nothing_broke(tests_passed)
                    _judge_stayed_in_app()
                    _judge_plan_complete()
                    _judge_deploy_manifest()
                    if tests_passed and "app_serves" in gates:
                        # Green again: re-prove the app against the code as it now stands.
                        app_serves_record = _check_app_serves(
                            {fc.path: fc.content for fc in sandbox.diff()})
                        gates["app_serves"] = bool(app_serves_record.get("ok"))
                        evidence["app_serves"] = app_serves_record
                    if _template_record and set(failing) & _TEMPLATE_GATE_SET:
                        # THE TEMPLATE GATES ARE RE-JUDGED on the code as it now stands, exactly
                        # as strict: a consequence failure clears only if its cause did.
                        _tpl_changed = {fc.path: fc.content for fc in sandbox.diff()}
                        _template_record = _template_gates(
                            engine, run, sandbox, root=root,
                            cwd=(root / last_verify_cwd) if last_verify_cwd and not Path(str(last_verify_cwd)).is_absolute()
                            else _gate_app_dir(_tpl_changed),
                            changed_files=_tpl_changed, tests_passed=bool(tests_passed),
                            use_microvm=use_microvm, stack_plan=_last_stack_plan[0],
                            serve=app_serves_record) or _template_record
                        gates.update(_template_record["gates"])
                        _tpl_gates = dict(gates)
                    if not tests_passed:
                        # Still red is no longer a dead end: re-arbitrate next round (the fix may
                        # be partial, or an amended test still over-specified). Only exhausting
                        # the rounds drops through to the legacy repair/block paths.
                        failing = [k for k, v in gates.items() if not v]
                        if round_i >= inrun_max or unconvergeable_failing(
                                failing, template_evidence=_tpl_evidence(),
                                coder_owned_secrets=_coder_owned_secrets()):
                            break
                        continue
                    _review_change = _review_change_now()
                    change_block = _change_block_with_integrity(_review_change)
                    impl_files = [fc.path for fc in sandbox.diff()
                                  if not _is_test_path(fc.path)] or impl_files
                    # SCOPED TO WHAT THE FIX CHANGED (_fix_round_change). With nothing recorded
                    # as changed (a test-only round), the seat judges the whole change as before.
                    _fixed = ({p: c for p, c in _after.items() if _before.get(p) != c}
                              if finding_bits else {})

                    _answers = _implementer_answers(engine, run_id, project_id)

                    def _seat_change(prior: dict) -> str:
                        if not _fixed:
                            return _answers + change_block
                        return _fix_round_change((prior or {}).get("summary") or "", _fixed,
                                                 _answers)
                    _rc_prior, _r6_prior, _r4_prior = dict(r3), dict(r6), dict(r4)
                    # THE FAILED SEATS RE-REVIEW SIDE BY SIDE, as the first panel does. They read
                    # the same delta and do not depend on each other; one after another, a
                    # HelpDesk-lite round spent 6.5 min (07:31 -> 07:37) where the slowest seat
                    # alone took 2.7. Each thread publishes its own run identity and stage.
                    def _reseat_review():
                        set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id,
                                        run_id=run_id, stage="review_code")
                        rr, _hollow = _judge_seat("review_code", lambda pre: review_agent.run_role(
                            pre + _review_prompt(title, criteria, instructions=instructions,
                                                 ui=ui_task, change=_seat_change(_rc_prior),
                                                 operator=_operator_review_block(
                                                     engine, run_id, project_id)),
                            review_root, read_only=True, model=review_model))
                        return rr, _hollow

                    def _reseat_consistency():
                        set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id,
                                        run_id=run_id, stage="consistency_check")
                        rc2, _hollow = _judge_seat(
                            "consistency_check", lambda pre: consistency_agent.run_role(
                                pre + _consistency_prompt(title, criteria, design,
                                                          instructions=instructions,
                                                          change=_seat_change(_r6_prior)),
                                review_root, read_only=True, model=consistency_model))
                        return rc2, _hollow

                    def _reseat_security():
                        set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id,
                                        run_id=run_id, stage="security_check")
                        rs2, _hollow = _judge_seat(
                            "security_check", lambda pre: security_agent.run_role(
                                pre + _security_prompt(title, instructions=instructions,
                                                       criteria=criteria,
                                                       change=_seat_change(_r4_prior)),
                                review_root, read_only=True, model=security_model))
                        return rs2, _hollow

                    def _reseat_acceptance():
                        # The whole branch again, against the same items: never a delta.
                        rec, acc_cost = _run_acceptance_check()
                        return {"summary": rec.get("reply") or "", "cost_usd_micros": acc_cost,
                                "acceptance": rec}, None

                    _seat_fns = {"code_review_passed": ("review_code", _reseat_review),
                                 "consistent": ("consistency_check", _reseat_consistency),
                                 "security_clean": ("security_check", _reseat_security),
                                 _acceptance_gate.GATE: (_acceptance_gate.SEAT,
                                                         _reseat_acceptance)}
                    _wanted = [_seat_fns[gname] for gname in failing if gname in _seat_fns]
                    if _wanted:
                        with _transaction(engine) as c:
                            _phase(c, _wanted[0][0] if len(_wanted) == 1 else "review_panel")
                    # THE SAME DEADLINE AND OWNED-PROCESS KILL AS THE FIRST PANEL
                    # (review_seats.run_seats). A re-review used to wait with no timeout at all.
                    # A seat that did not finish (deadline or error) counts as HOLLOW: recorded
                    # as not having reviewed, never as a pass.
                    _rs_deadline = int(getattr(settings, "code_agent_review_timeout_seconds", 900)
                                       or 900)
                    _rs_run = _run_seats(
                        list(_wanted), max_workers=max(1, len(_wanted)),
                        seat_deadline_s=_rs_deadline,
                        owner_id=lambda label: f"{run_id}:reseat{round_i}:{label}",
                        kill_strays=lambda: _kill_stray_review_processes(root, review_root))
                    _halt_if_needs_person()
                    _reseat = {}
                    for stage_key, _fn in _wanted:
                        if _rs_run.finished(stage_key) and stage_key not in _rs_run.errors:
                            _reseat[stage_key] = _rs_run.results[stage_key]
                        else:
                            _why = (f"the re-review did not finish within {_rs_deadline}s"
                                    if stage_key in _rs_run.timed_out
                                    else _rs_run.errors.get(stage_key) or "the re-review failed")
                            _reseat[stage_key] = ({"summary": "", "cost_usd_micros": 0}, _why)
                    if _rs_run.timed_out or _rs_run.errors:
                        with _transaction(engine) as c:
                            emit_event(c, project_id, "code_task.review_degraded", "boss",
                                       "code_task_run", run_id,
                                       {"round": round_i, "deadline_s": _rs_deadline,
                                        "timed_out": list(_rs_run.timed_out),
                                        "errors": list(_rs_run.errors.values())[:8],
                                        "killed": _rs_run.killed})
                    if "code_review_passed" in failing:
                        rr, _hollow = _reseat["review_code"]
                        cost += int(rr.get("cost_usd_micros") or 0)
                        rr = _with_ci_static(rr, accumulated if use_microvm else sandbox.diff())
                        rr = _scope_remediation_review(rr, _remediation, root)[0]
                        if _hollow:
                            _hollow_seats["review_code"] = _hollow
                        else:
                            _hollow_seats.pop("review_code", None)
                        verdict = ("not_run" if _hollow
                                   else _parse_verdict(rr.get("summary", "")))
                        r3 = rr
                        review_confidence = 1.0 if verdict == "survived" else 0.0
                        _rev_pass, _blocking, _deferred = _review_gate_from_findings(
                            rr.get("summary", ""), verdict,
                            _quality_bar.review_block_severity(_qbar, _qinfo.get("review_severity")),
                            unchanged_context=(
                                {"prev_files": _prev_reviewed_files,
                                 "curr_files": _review_change.files,
                                 "prior_summary": _rc_prior.get("summary", ""),
                                 "stage": "review_code"}
                                if _prev_reviewed_files is not None else None
                            ),
                            bar=_qbar)
                        deferred_findings = _deferred
                        # Materialise the panel's findings as comments NOW, before any fix
                        # round runs, so the implementer and the pull request read the
                        # same artifact instead of two renderings of the same prose. THIS
                        # round's summary: `evidence` still holds the previous one until the
                        # round passes, which is how a re-review's findings were never recorded.
                        _record_review_comments(
                            engine, run_id, project_id,
                            {**evidence, "review_summary": rr.get("summary", "")},
                            round_i=round_i)
                        _record_review_round(engine, run_id, project_id, round_i=round_i, seats={
                            "review_code": {"verdict": verdict, "summary": rr.get("summary", ""),
                                            "hollow": _hollow}},
                            reviewed=repair_review_scope.snapshot(_review_change))
                        _set_review(_rev_pass, _deferred)
                    if "consistent" in failing:
                        rc2, _hollow = _reseat["consistency_check"]
                        cost += int(rc2.get("cost_usd_micros") or 0)
                        if _hollow:
                            _hollow_seats["consistency_check"] = _hollow
                        else:
                            _hollow_seats.pop("consistency_check", None)
                        cons_verdict = ("hollow" if _hollow
                                        else _parse_consistency(rc2.get("summary", "")))
                        r6 = rc2
                        _cons_demoted = False
                        if (cons_verdict == "drift"
                                and _quality_bar.demote_newly_noticed(_qbar)
                                and _prev_reviewed_files is not None):
                            from . import review_tools as _rt

                            _cons_raw = _parse_findings(
                                r6.get("summary", ""), stage="consistency_check")
                            _cons_cls = _rt.classify_unchanged_findings(
                                _cons_raw,
                                prev_files=_prev_reviewed_files,
                                curr_files=_review_change.files,
                                prior_summary=_r6_prior.get("summary", ""),
                                stage="consistency_check",
                            )
                            if _cons_cls and all(f.get("newly_noticed") for f in _cons_cls):
                                _cons_tagged = [
                                    {**f, "text": (f"[newly noticed] {f.get('text') or ''}"
                                                   if "newly noticed" not in str(f.get("text") or "").lower()
                                                   else f.get("text"))}
                                    for f in _cons_cls
                                ]
                                deferred_findings = list(deferred_findings) + _cons_tagged
                                _set_consistent("ok", "")
                                gates.note_followup(
                                    "consistent", [str(f["text"]) for f in _cons_tagged])
                                _cons_demoted = True
                        if not _cons_demoted:
                            _set_consistent(cons_verdict, r6.get("summary", ""))
                    if "security_clean" in failing:
                        rs2, _hollow = _reseat["security_check"]
                        cost += int(rs2.get("cost_usd_micros") or 0)
                        if _hollow:
                            _hollow_seats["security_check"] = _hollow
                        else:
                            _hollow_seats.pop("security_check", None)
                        sec_verdict = ("hollow" if _hollow
                                       else _parse_security(rs2.get("summary", "")))
                        r4 = rs2
                        _record_review_round(engine, run_id, project_id, round_i=round_i, seats={
                            "security_check": {"verdict": sec_verdict,
                                               "summary": rs2.get("summary", ""),
                                               "hollow": _hollow}},
                            reviewed=repair_review_scope.snapshot(_review_change))
                        _sec_demoted = False
                        if (sec_verdict == "issues"
                                and _quality_bar.demote_newly_noticed(_qbar)
                                and _prev_reviewed_files is not None):
                            from . import review_tools as _rt

                            _sec_raw = _parse_findings(
                                r4.get("summary", ""), stage="security_check")
                            _sec_cls = _rt.classify_unchanged_findings(
                                _sec_raw,
                                prev_files=_prev_reviewed_files,
                                curr_files=_review_change.files,
                                prior_summary=_r4_prior.get("summary", ""),
                                stage="security_check",
                            )
                            if _sec_cls and all(f.get("newly_noticed") for f in _sec_cls):
                                _sec_tagged = [
                                    {**f, "severity": "security",
                                     "text": (f"[newly noticed] {f.get('text') or ''}"
                                              if "newly noticed" not in str(f.get("text") or "").lower()
                                              else f.get("text"))}
                                    for f in _sec_cls
                                ]
                                deferred_findings = list(deferred_findings) + _sec_tagged
                                gates["security_clean"] = True
                                gates.note_followup(
                                    "security_clean", [str(f["text"]) for f in _sec_tagged])
                                _sec_demoted = True
                        if not _sec_demoted:
                            gates["security_clean"] = sec_verdict == "clean"
                    _prev_reviewed_files = dict(_review_change.files)
                    if _acceptance_gate.GATE in failing:
                        _ra, _ = _reseat[_acceptance_gate.SEAT]
                        cost += int(_ra.get("cost_usd_micros") or 0)
                        _acceptance_record = _ra.get("acceptance") or {"verdict": "not_run",
                                                                        "items": [], "stack": {}}
                        evidence[_acceptance_gate.KEY] = _acceptance_record
                        evidence[_acceptance_gate.SUMMARY_KEY] = (
                            _acceptance_gate.findings_summary(_acceptance_record))
                        _set_acceptance_gate(_acceptance_record)
                    if "tests_strong_enough" in failing:
                        # THE WEAK-SUITE SEAT RE-JUDGES: plant one bug again and expect the
                        # strengthened suite to catch it. Serial, after the read-only seats: it
                        # edits the tree, then restores it, as the first probe does.
                        with _transaction(engine) as c:
                            _phase(c, "check_tests")
                        _keep = (last_verify_output, tests_passed, test_exit_code, last_verify_cwd)
                        _orig_raw = _bytes_snapshot(root, impl_files)   # restored byte-exact
                        _orig = _bytes_texts(_orig_raw)
                        _caught = None
                        # THE SAME MUTANT the suite was strengthened against, planted again
                        # without a model call; a new one only when the code moved under it.
                        _replant = ({p: mutation_probe.reapply(_orig[p], b)
                                     for p, b in _mutant.items() if p in _orig}
                                    if _mutant and set(_mutant) <= set(_orig) else {})
                        _same_mutant = bool(_replant) and all(_replant.values())
                        # The code moved under the old mutant: a NEW deterministic plant
                        # (BOSSAPP-1004) — the same no-model mechanism as the first probe.
                        _newplant = None if _same_mutant else mutation_probe.plant_first(
                            mutation_probe.targets(
                                list(_orig), criteria,
                                connector_files=_connector_files(engine, run),
                                read=_orig.get) or list(_orig), read=_orig.get)
                        if _orig and (_same_mutant or _newplant is not None):
                            set_llm_context(routes=_route_ids(), db_engine=engine,
                                            project_id=project_id, run_id=run_id,
                                            stage="check_tests")
                            try:
                                if _same_mutant:
                                    for _mp, _mc in _replant.items():
                                        _ws_write(root / _mp, _mc)
                                else:
                                    r5 = {"cost_usd_micros": 0, "model": None,
                                          "summary": _newplant.description}
                                    _ws_write(root / _newplant.path, _newplant.mutated)
                                    _mutant = mutation_probe.capture(
                                        _orig, {**_orig, _newplant.path: _newplant.mutated})
                                _caught = not bool(_run_verify(record=False).ok)
                            finally:
                                _bytes_restore(root, _orig_raw)
                        last_verify_output, tests_passed, test_exit_code, last_verify_cwd = _keep
                        mutation_caught = _caught
                        evidence["mutation_caught"] = _caught
                        gates["tests_strong_enough"] = _caught is not False
                        _record_review_round(engine, run_id, project_id, round_i=round_i, seats={
                            "check_tests": {"verdict": ("caught" if _caught else
                                                        "survived" if _caught is False
                                                        else "not_run"),
                                            "same_mutant": _same_mutant,
                                            "summary": (r5 or {}).get("summary", ""),
                                            "hollow": None}})
                    failing = [k for k, v in gates.items() if not v]
                    evidence["review_hollow"] = dict(_hollow_seats)
                    if not failing:
                        evidence.update({
                            "adversarial_verdict": verdict,
                            "review_confidence": review_confidence,
                            "consistency_verdict": cons_verdict,
                            "cost_usd_micros": cost,
                            "impl_files": impl_files,
                            "review_summary": (r3.get("summary") or "")[:4000],
                            "consistency_summary": (r6.get("summary") or "")[:1500],
                            "inrun_convergence_rounds": round_i,
                            "deferred_findings": deferred_findings,
                            "test_arbitrations": test_arbitrations,
                        })
                        with _transaction(engine) as c:
                            c.execute(sql(
                                "UPDATE code_task_runs SET state=CAST(:s AS JSONB), "
                                "usage=jsonb_build_object('cost_usd_micros', "
                                "CAST(:cost AS bigint), 'model', CAST(:m AS text)), "
                                "updated_at=now() WHERE id=:id"),
                                {"s": json.dumps(evidence), "cost": cost,
                                 "m": evidence.get("model"), "id": run_id})
                            qg_id, qg_status = _record_quality_gate(
                                c, run_id=run_id, project_id=project_id, task_id=task_id,
                                job_id=job_id, evidence=evidence, gates=gates)
                            emit_event(c, project_id, "code_task.inrun_convergence_pass",
                                       "boss", "code_task_run", run_id, {"rounds": round_i})
                        break
                    if set(failing) - {"code_review_passed", "consistent", "app_serves",
                                       "security_clean", "tests_strong_enough"}:
                        break  # a non-judgment gate regressed — legacy handling below
              except StackUnsupportedError:
                raise
              except Exception as exc:  # noqa: BLE001
                _log_caught(logger)
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.inrun_convergence_degraded", "boss",
                               "code_task_run", run_id,
                               {"error": f"{type(exc).__name__}: {exc}"[:300]})
                failing = [k for k, v in gates.items() if not v]

            # ONE SECRET REPAIR TURN BEFORE A SECRET BLOCKS THE BUILD (repair_committed_secrets):
            # the scan's findings (file, line, rule — never the value) go to the implementer's
            # warm session in a turn of their own, then the tests, the serve proof and the
            # template gates re-run exactly as strict. Blocked below only if a secret remains.
            if (_template_record and gates.get("no_committed_secrets") is False
                    and not use_microvm and _coder_owned_secrets()):
                _rj: dict = {}

                def _secret_fix(prompt: str) -> dict:
                    nonlocal impl_session_id, cost
                    with _transaction(engine) as c:
                        _phase(c, "implement")
                    set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id,
                                    run_id=run_id, stage="implement")
                    a_sec, m_sec = _route("implement")
                    r_sec = a_sec.run_role(prompt, root, model=m_sec,
                                           resume_session_id=impl_session_id)
                    impl_session_id = r_sec.get("session_id") or impl_session_id
                    cost += int(r_sec.get("cost_usd_micros") or 0)
                    impl_session_id = _install_until_it_passes(
                        a_sec, m_sec, impl_session_id, "secret_repair")
                    _remember_impl_session(a_sec, m_sec)
                    cost += _cost_extra[0]
                    _cost_extra[0] = 0
                    return r_sec

                def _secret_rejudge() -> dict:
                    _post = _run_verify()
                    _rj["post"] = _post
                    _serve = app_serves_record
                    if bool(_post.ok) and "app_serves" in gates:
                        _serve = _check_app_serves({fc.path: fc.content for fc in sandbox.diff()})
                        _rj["serve"] = _serve
                    _changed = {fc.path: fc.content for fc in sandbox.diff()}
                    _rec = _template_gates(
                        engine, run, sandbox, root=root,
                        cwd=(root / last_verify_cwd) if last_verify_cwd and not Path(str(last_verify_cwd)).is_absolute()
                        else _gate_app_dir(_changed),
                        changed_files=_changed, tests_passed=bool(_post.ok),
                        use_microvm=use_microvm, stack_plan=_last_stack_plan[0], serve=_serve)
                    _rj["record"] = _rec
                    _scan = ((_rec or {}).get("evidence") or {}).get("secret_scan") or {}
                    return {"passed": bool(((_rec or {}).get("gates") or {}).get("no_committed_secrets")),
                            "findings": _scan.get("findings") or []}

                _sf0 = (_tpl_evidence().get("secret_scan") or {}).get("findings") or []
                try:
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.secret_repair_started", "boss",
                                   "code_task_run", run_id,
                                   {"findings": [{k: f.get(k) for k in ("path", "line", "rule")}
                                                 for f in _sf0[:20] if isinstance(f, dict)]})
                    secret_repair_record = repair_committed_secrets(
                        _sf0, run_fix=_secret_fix, rejudge=_secret_rejudge)
                except StackUnsupportedError:
                    raise
                except Exception as exc:  # noqa: BLE001 — the gate's verdict stands as it was
                    _log_caught(logger)
                    secret_repair_record = {"attempted": True, "cleared": False,
                                            "error": f"{type(exc).__name__}: {exc}"[:300]}
                _post = _rj.get("post")
                if _post is not None:
                    tests_passed = bool(_post.ok)
                    official_tests_passed = tests_passed
                    official_test_exit = _post.exit_code
                    official_verify_output = last_verify_output
                    if "written_tests_pass" in gates:
                        gates["written_tests_pass"] = tests_passed
                    if "nothing_broke" in gates:
                        _set_nothing_broke(tests_passed)
                if "serve" in _rj and "app_serves" in gates:
                    app_serves_record = _rj["serve"]
                    gates["app_serves"] = bool(app_serves_record.get("ok"))
                    evidence["app_serves"] = app_serves_record
                if _rj.get("record"):
                    _template_record = _rj["record"]
                    gates.update(_template_record["gates"])
                    _tpl_gates = dict(gates)
                    evidence["template"] = _template_record["evidence"]
                evidence["secret_repair"] = secret_repair_record
                failing = [k for k, v in gates.items() if not v]
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.secret_repair_finished", "boss",
                               "code_task_run", run_id,
                               {k: secret_repair_record.get(k) for k in
                                ("cleared", "findings_after", "cost_usd_micros", "error")})
                    if not failing:
                        c.execute(sql(
                            "UPDATE code_task_runs SET state=CAST(:s AS JSONB), updated_at=now() "
                            "WHERE id=:id"), {"s": json.dumps(evidence), "id": run_id})
                        qg_id, qg_status = _record_quality_gate(
                            c, run_id=run_id, project_id=project_id, task_id=task_id,
                            job_id=job_id, evidence=evidence, gates=gates)

            rounds_used = max(0, int(fctx.get("attempt", 1)) - 1)
            # Fallback 2 (not 0): a missing/blank config field must never SILENTLY disable the moat.
            max_repair_rounds = review_repair_rounds(settings)
            # THE LIGHT LANE: at most one cold repair round below production, then hand over.
            max_repair_rounds = _quality_bar.fix_rounds(getattr(gates, "bar", _qbar),
                                                        max_repair_rounds)
            # ONE CAP PER CAUSE (lineage_cap, ENT-REC-52). `attempt` restarts at 1 on a
            # follow-up, so its rounds read as unspent and the same broken test took a fourth
            # build. This build records the cause it stopped on, and the lineage's count of
            # builds that stopped on it decides: at the cap no repair child starts, and the PR
            # opens with no follow-up for a person to decide (_env_stop below).
            _stop_cause = _lineage_cap.cause_gate(failing)
            with _transaction(engine) as c:
                c.execute(sql(
                    "UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx,'{}'::jsonb) "
                    "|| jsonb_build_object(CAST(:k AS text), CAST(:v AS text)) WHERE id = :id"),
                    {"k": _lineage_cap.STOP_CAUSE, "v": _stop_cause, "id": run_id})
                _lineage_made, _lineage_cap_n = _lineage_cap.standing(c, run_id, _stop_cause)
            _lineage_spent = _lineage_made >= _lineage_cap_n
            if _lineage_spent:
                rounds_used = max(rounds_used, max_repair_rounds)
            gate_faults = classify_gate_faults(failing=failing, evidence=evidence)
            if verification_target.install_environment_failure(_install_fail[0]):
                evidence["install_failure"] = _install_fail[0]
                gate_faults = classify_gate_faults(failing=failing, evidence=evidence)
            # Non-final decomposition slices suppress the PR and advance the chain on
            # completed_no_pr. They must NOT take ship_with_dissent: that path marks the
            # slice completed, skips the deferred-findings follow-up (spawned only after a
            # PR opens), and lets advance_decomposition build the next slice on unresolved
            # security/test failures. Treat them like open_pr=false for gate disposition.
            from . import pull_request_owed as _pr_owed

            _nonfinal_slice = _pr_owed.nonfinal_slice(fctx) is not None
            # THE ONE DECISION (pull_request_owed.owed), as the delivery step asks it below.
            _can_ship_pr = _pr_owed.owed(spec, fctx) is None
            # WHAT IS STILL A BLOCKER after the warm round: it blocks on every profile.
            _blockers = unresolved_blockers(
                failing, review_summary=r3.get("summary", ""), security_verdict=sec_verdict,
                consistency_summary=r6.get("summary", ""), hollow=_hollow_seats)
            if _blockers:
                evidence["unresolved_blockers"] = _blockers
            # THE OPERATOR'S RULE (checks_failing.py): past the repair rounds a failing check
            # opens the PR (draft, labelled, listed) instead of parking for a waiver.
            from . import checks_failing as _checks_failing

            try:
                with _transaction(engine) as c:
                    _open_when_failing = _checks_failing.enabled(c, settings, project_id)
            except Exception:  # noqa: BLE001 — the default is the rule
                _log_caught(logger)
                _open_when_failing = _checks_failing.enabled(None, settings, project_id)
            # L2a run supervisor: watch this repair loop for stalled progress (same failing
            # gate signature across rounds, environment/refusal-only failures, the 3-round
            # cap) and, if tripped or invariant-forced, record a governed decision. Never
            # allowed to raise or block the existing flow — a supervisor failure degrades to
            # a no-op here, same as any other best-effort telemetry.
            _sup_decision = None
            _sup_reason = None
            try:
                from datetime import datetime as _datetime, timezone as _timezone

                from . import run_supervisor as _supervisor
                with _transaction(engine) as _c:
                    _signal_on = _supervisor.signal_enabled(_c, settings, project_id)
                # A round that failed nothing has nothing to supervise: judging it parked a
                # build that had just converged (crun_73e64e45, 2026-10-31).
                if _signal_on and gate_faults:
                    _history = list(fctx.get("supervisor_history") or [])
                    # This repair loop's own start marker: the first round to reach this hook
                    # stamps it, so `stall_minutes` measures wall-clock time stuck in THIS loop.
                    _started_at = fctx.get("supervisor_started_at")
                    if not _started_at:
                        _started_at = _datetime.now(_timezone.utc).isoformat()
                        fctx["supervisor_started_at"] = _started_at
                    _signal = _supervisor.evaluate_signal(
                        faults=gate_faults,
                        rounds_used=rounds_used,
                        max_repair_rounds=max_repair_rounds,
                        history=_history,
                        spend_usd_micros=int(fctx.get("spend_usd_micros") or 0),
                        started_at=_started_at,
                    )
                    _sup_reason = _signal.reason or None
                    if _signal.tripped or _signal.forced:
                        with _transaction(engine) as _c:
                            _judgement_on = _supervisor.judgement_enabled(_c, settings, project_id)
                        if _judgement_on:
                            # adapter=None routes through the real governed model call
                            # (run_supervisor._model_adapter / AgentService.decide); tests
                            # inject a stub adapter instead.
                            # A CONNECTION, not the engine: AgentService.decide executes on
                            # it. Passing `engine` failed every judgement ("'Engine' object has
                            # no attribute 'execute'") into a fail-closed stop_report, so the
                            # supervisor never consulted a model or Jev (boss-1, crun_73e64e45).
                            with _transaction(engine) as _jc:
                                _decision = _supervisor.decide(
                                    _jc, settings, project_id, run_id=run_id,
                                    signal=_signal, history=_history, adapter=None,
                                )
                        else:
                            _decision = {"action": _supervisor.STOP_REPORT,
                                         "reason": "judgement disabled by setting"}
                        with _transaction(engine) as _c:
                            _supervisor.record_decision(
                                _c, run_id=run_id, project_id=project_id,
                                signal=_signal, decision=_decision)
                            _supervisor.write_lesson(
                                _c, project_id=project_id, run_id=run_id,
                                signal=_signal, decision=_decision)
                        with _transaction(engine) as _c:
                            _action_on = _supervisor.action_enabled(_c, settings, project_id)
                        if _action_on:
                            _sup_decision = _decision
                    fctx["supervisor_history"] = _history + [
                        {"round": rounds_used, "faults": dict(gate_faults)}]
            except Exception:  # noqa: BLE001 — telemetry never blocks the repair loop
                _log_caught(logger)
                _sup_decision = None

            # THE DECISION IS ENFORCED, NOT JUST RECORDED: a round with zero caused failures
            # never proceeds unredirected (PRD 5.3 / AC2). stop_report/degraded short-circuit
            # straight to "block" (resolve_gate_failure_action never runs); reach_out also
            # short-circuits to "block", carrying its question; steer/change_approach/
            # platform_fix stash guidance for the next round's prompt but let the gates'
            # own action stand — the supervisor redirects the NEXT attempt, it does not
            # pre-empt THIS round's gate verdict.
            from . import run_supervisor_types

            _sup_action = (_sup_decision or {}).get("action")
            if _sup_action in (run_supervisor_types.STOP_REPORT, run_supervisor_types.DEGRADED):
                action = "block"
                fctx["supervisor_decision"] = _sup_decision
            elif _sup_action == run_supervisor_types.REACH_OUT:
                # The supervisor decided a person is needed -- pause and ask (L2b) instead of
                # falling into the generic quality-gate "block" path below, which assumes a
                # failing gate to explain and would have nothing to say for a round with zero
                # caused failures (PRD 5.3 / AC2).
                from . import person_wait

                fctx["supervisor_decision"] = _sup_decision
                question = (_sup_decision.get("question")
                            or "This build needs something only a person can provide.")
                fctx["supervisor_question"] = question
                _budget_adapter = SimpleNamespace(
                    release=lambda **_: _release(
                        budget, _c, project_id, reservation_id, question, run_id=run_id,
                    ),
                )
                with _transaction(engine) as _c:
                    person_wait.enter_waiting_on_person(
                        _c, _budget_adapter, run_id=run_id, project_id=project_id,
                        task_id=task_id, reason="supervisor_reach_out", question=question,
                    )
                return {"status": "waiting_on_person", "done": True,
                        "reason": "supervisor_reach_out", "message": question}
            else:
                if _sup_action in (run_supervisor_types.STEER,
                                    run_supervisor_types.CHANGE_APPROACH,
                                    run_supervisor_types.PLATFORM_FIX):
                    fctx["supervisor_steer"] = _sup_decision.get("note")
                action = resolve_gate_failure_action(
                    failing=failing,
                    advisory_gate=advisory_gate,
                    rounds_used=rounds_used,
                    max_repair_rounds=max_repair_rounds,
                    open_pr=_can_ship_pr,
                    never_block=bool(getattr(settings, "code_gate_never_block", True)),
                    faults=gate_faults,
                    template_repair_max=max_repair,
                    blockers=_blockers,
                    fix_round_ran=_fix_rounds_run > 0,
                    open_pr_when_failing=_open_when_failing,
                )
            if action == "inconclusive" and verification_target.install_environment_failure(
                    _install_fail[0]):
                action = "block"
            if action == "inconclusive":
                # The checks never finished, so nothing is known about the code. Re-run the
                # CHECK with an escalated budget — never the coding agent. Bounded; if it is
                # still inconclusive we ship with the dissent recorded honestly as "not
                # reviewed", which is a materially different claim from "review failed".
                escalations = int(fctx.get("check_escalations", 0) or 0)
                max_escalations = max(0, int(
                    getattr(settings, "code_review_max_escalations", 2) or 2))
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.check_inconclusive", "boss",
                               "code_task_run", run_id,
                               {"failing_gates": failing, "faults": gate_faults,
                                "escalation": escalations + 1, "of": max_escalations,
                                "reason": "check did not complete — escalating the CHECK, "
                                          "not repairing the code"})
                if escalations < max_escalations:
                    base_turns = int(getattr(settings, "code_agent_review_max_turns", 16) or 16)
                    escalated = min(120, base_turns * (2 ** (escalations + 1)))
                    for gate in failing:
                        if gate != "code_review_passed":
                            continue
                        with _transaction(engine) as c:
                            _phase(c, "review_code")
                        set_llm_context(routes=_route_ids(), db_engine=engine, project_id=project_id,
                                        run_id=run_id, stage="review_code")
                        _review_change = _review_change_now()
                        change_block = _change_block_with_integrity(_review_change)
                        # LIFT THE LIMIT THAT BOUND THE LAST REVIEW: one stopped at its spend
                        # ceiling is re-asked with a raised ceiling, not only more turns.
                        _rev_ceiling = _lifted_ceiling(
                            r3, _session_budget_ceiling(review_agent),
                            clamp=lambda usd: _lift_ceiling(usd, review_agent))
                        rr, _hollow = _judge_seat("review_code", lambda pre: review_agent.run_role(
                            pre + _review_prompt(title, criteria, instructions=instructions,
                                                 ui=ui_task, change=change_block,
                                                 operator=_operator_review_block(
                                                     engine, run_id, project_id)),
                            review_root, read_only=True, model=review_model,
                            max_turns=escalated, **_rev_ceiling))
                        cost += int(rr.get("cost_usd_micros") or 0)
                        rr = _with_ci_static(rr, accumulated if use_microvm else sandbox.diff())
                        rr = _scope_remediation_review(rr, _remediation, root)[0]
                        if _hollow:
                            _hollow_seats["review_code"] = _hollow
                        else:
                            _hollow_seats.pop("review_code", None)
                        evidence["review_hollow"] = dict(_hollow_seats)
                        verdict = ("not_run" if _hollow
                                   else _parse_verdict(rr.get("summary", "")))
                        _esc_prior_summary = r3.get("summary", "")
                        r3 = rr
                        _rev_pass, _blocking, _deferred = _review_gate_from_findings(
                            rr.get("summary", ""), verdict,
                            _quality_bar.review_block_severity(_qbar, _qinfo.get("review_severity")),
                            unchanged_context=(
                                {"prev_files": _prev_reviewed_files,
                                 "curr_files": _review_change.files,
                                 "prior_summary": _esc_prior_summary,
                                 "stage": "review_code"}
                                if _prev_reviewed_files is not None else None
                            ),
                            bar=_qbar)
                        deferred_findings = _deferred
                        # Materialise the panel's findings as comments NOW, before any fix
                        # round runs, so the implementer and the pull request read the
                        # same artifact instead of two renderings of the same prose.
                        _esc_round = 100 + escalations   # escalated checks after the rounds
                        _record_review_comments(
                            engine, run_id, project_id,
                            {**evidence, "review_summary": rr.get("summary", "")},
                            round_i=_esc_round)
                        _record_review_round(engine, run_id, project_id, round_i=_esc_round,
                                             seats={"review_code": {
                                                 "verdict": verdict,
                                                 "summary": rr.get("summary", ""),
                                                 "hollow": _hollow}})
                        _set_review(_rev_pass, _deferred)
                        evidence["review_summary"] = (rr.get("summary") or "")[:4000]
                        evidence["adversarial_verdict"] = verdict
                        evidence["review_escalated_turns"] = escalated
                    if (_acceptance_gate.GATE in failing
                            and (_acceptance_record or {}).get("verdict") == "not_run"
                            and (_acceptance_record.get("source") or {}).get("root", True)):
                        # THE ACCEPTANCE REVIEWER LEFT ITEMS UNANSWERED: ask it again before
                        # anything ships past it (never the coder) — LIFTING THE LIMIT THAT
                        # BOUND IT. A pass stopped at its spend ceiling is re-asked with a raised
                        # ceiling and smaller batches; raising only the turns re-ran it under the
                        # same $2 ceiling and it failed identically (crun_9a9a535c).
                        _plan = _acceptance_gate.escalation_plan(
                            _acceptance_record, max_turns=escalated,
                            default_ceiling_usd=_session_budget_ceiling(consistency_agent),
                            clamp=lambda usd: _lift_ceiling(usd, consistency_agent))
                        if _plan is None:
                            evidence["acceptance_escalation_refused"] = (
                                "the re-ask would run under the same limit that stopped it")
                        else:
                            with _transaction(engine) as c:
                                _phase(c, _acceptance_gate.SEAT)
                            _acceptance_record, _acc_cost = _run_acceptance_check(**_plan)
                            cost += _acc_cost
                            evidence["acceptance_escalation"] = dict(_plan)
                            evidence[_acceptance_gate.KEY] = _acceptance_record
                            evidence[_acceptance_gate.SUMMARY_KEY] = (
                                _acceptance_gate.findings_summary(_acceptance_record))
                            _set_acceptance_gate(_acceptance_record)
                    failing = [k for k, v in gates.items() if not v]
                    with _transaction(engine) as c:
                        c.execute(sql(
                            "UPDATE code_task_runs SET finalize_ctx="
                            "COALESCE(finalize_ctx,'{}'::jsonb) || jsonb_build_object("
                            "'check_escalations', CAST(:n AS int)), updated_at=now() "
                            "WHERE id=:id"), {"n": escalations + 1, "id": run_id})
                    gate_faults = classify_gate_faults(failing=failing, evidence=evidence)
                    _blockers = unresolved_blockers(
                        failing, review_summary=r3.get("summary", ""),
                        security_verdict=sec_verdict, consistency_summary=r6.get("summary", ""),
                        hollow=_hollow_seats)
                    action = resolve_gate_failure_action(
                        failing=failing, advisory_gate=advisory_gate,
                        rounds_used=rounds_used, max_repair_rounds=max_repair_rounds,
                        open_pr=_can_ship_pr,
                        never_block=bool(getattr(settings, "code_gate_never_block", True)),
                        faults=gate_faults, template_repair_max=max_repair,
                        blockers=_blockers, fix_round_ran=_fix_rounds_run > 0,
                        open_pr_when_failing=_open_when_failing)
                if action == "inconclusive":
                    # Escalations exhausted: ship, recording that the code was NOT reviewed.
                    # Still respect _can_ship_pr — a non-final slice / open_pr=false run must
                    # not ship_with_dissent and advance broken mid-chain work.
                    action = ("ship_with_dissent"
                              if (bool(getattr(settings, "code_gate_never_block", True))
                                  and _can_ship_pr)
                              else "block")
            # EVERY STOP GOES THROUGH THE OPERATOR'S RULE, whichever branch decided it (the
            # supervisor's stop_report short-circuit skipped it: crun_f5868a67, BOSSAPP-1319).
            if _recheck and action == "repair":
                # A RE-CHECK NEVER STARTS A REPAIR ROUND: it reports. A failing gate stops here
                # and the operator's rule (stop_or_open) labels the PR; the existing follow-up
                # rules decide the rest.
                action = "block"
            action = _checks_failing.stop_or_open(action, failing, faults=gate_faults,
                                                  open_pr=_can_ship_pr,
                                                  enabled=_open_when_failing,
                                                  reason=_sup_reason)
            # AN ENVIRONMENT/REFUSAL STOP opens its PR but never a follow-up (it would hit the
            # same broken environment or wait on the same person); the PR and card say why.
            _env_stop = (_checks_failing.environment_stop(failing, faults=gate_faults,
                                                          reason=_sup_reason)
                         if action == _checks_failing.ACTION else None)
            if action == _checks_failing.ACTION and _env_stop is None and _lineage_spent:
                _env_stop = _lineage_cap.REASON
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.lineage_attempts_spent", "boss",
                               "code_task_run", run_id,
                               {"attempts": _lineage_made, "cap": _lineage_cap_n,
                                "cause": _stop_cause, "failing_gates": failing,
                                "why": _lineage_cap.words(_lineage_made),
                                "next_step": _lineage_cap.NEXT_STEP})
            if action == "ship" and failing and advisory_gate:
                # ADVISORY first pass: surface the failing checks (their verdicts are already
                # recorded on the run, so the UI shows exactly which failed) but PROCEED to open the
                # PR + preview. No block, no dead-end — the user retries-to-improve when they want.
                #
                # AN ADVISORY FINDING IS STILL WORK (BOSSAPP-1212). Only the below-threshold
                # findings used to become the follow-up; the MAJOR and BLOCKER ones the panel
                # graded as blocking — the ones that matter — were recorded on the run and then
                # nothing acted on them (Northgate). Every failing seat's findings now ride the
                # follow-up, ahead of the deferred ones.
                deferred_findings = advisory_followup_findings(
                    failing, evidence, deferred_findings)
                with _transaction(engine) as c:
                    c.execute(sql(
                        "UPDATE code_task_runs SET finalize_ctx=COALESCE(finalize_ctx,'{}'::jsonb) "
                        "|| jsonb_build_object('advisory_failing_gates', CAST(:f AS JSONB)), "
                        "updated_at=now() WHERE id=:id"),
                        {"f": json.dumps(failing), "id": run_id})
                    emit_event(c, project_id, "code_task.gate_advisory", "boss",
                               "code_task_run", run_id, {"advisory_failing_gates": failing})
                # Fall through to GATE PASSED below — do NOT enter repair/block.
            elif action in ("ship_with_dissent", _checks_failing.ACTION):
                # AUTONOMY TERMINAL: convergence and repair are spent and the panel is still
                # unhappy. Ship, but make the dissent impossible to miss — the failing gates and
                # the reviewer's reasoning land on the run AND become their own task, so a human
                # can reverse this without having to discover it first.
                #
                # CHECKS FAILING (checks_failing.py): the same PR, made impossible to merge by
                # accident — a draft labelled `checks failing`, its description opening with
                # every failing gate and finding word for word (security first), and a merge
                # card a person answers with a reason. Both terminals record it: a PR with
                # failing checks is one thing, whichever rule let it open.
                _details = {}
                if verification_target.install_environment_failure(_install_fail[0]):
                    _details["written_tests_pass"] = verification_target.install_repair_evidence(
                        _install_fail[0])[:700]
                if "app_serves" in failing:
                    _details["app_serves"] = _app_serves_sentence(app_serves_record)[:700]
                if STAYED_IN_APP_GATE in failing and _other_app_files:
                    _details[STAYED_IN_APP_GATE] = ("another app's files changed: "
                                                    + ", ".join(_other_app_files[:5]))[:700]
                if _build_coverage.GATE in failing and _coverage_record:
                    # "missing: apps/web" leads the draft PR, the card and the follow-up.
                    _details[_build_coverage.GATE] = (
                        _build_coverage.words(_coverage_record) + ". "
                        + _build_coverage.repair_brief(_coverage_record))[:700]
                if _deploy_manifest_gate.GATE in failing and _manifest_record:
                    _details[_deploy_manifest_gate.GATE] = _deploy_manifest_gate.words(
                        _manifest_record)[:700]
                if "existing_tests_intact" in failing and _weakened:
                    # "Old tests broke" NAMES the tests: a file deleted, or fewer tests in it.
                    _details["existing_tests_intact"] = "; ".join(_weakened[:5])
                if _blockers:
                    for _g in _blockers:
                        _details.setdefault(_g, "a BLOCKER-level finding is still open after "
                                                "its fix round")
                if _acceptance_gate.GATE in failing and _acceptance_record:
                    _details[_acceptance_gate.GATE] = (
                        _acceptance_gate.headline(_acceptance_record)
                        or "the must-haves were not checked")
                checks_record = {
                    **_checks_failing.collect(failing, evidence, details=_details),
                    "hard": action == _checks_failing.ACTION,
                    "rounds_used": rounds_used, "quality_gate_id": qg_id,
                    **({"stopped": _checks_failing.stopped_record(
                        _env_stop, failing, attempts=(_lineage_made if _lineage_spent else None),
                        needs=((app_serves_record or {}).get("needs_secret")
                               if "app_serves" in failing
                               and gate_faults.get("app_serves") == "PERSON" else None),
                        why=str((_sup_decision or {}).get("reason") or ""),
                        headline=(_app_serves_headline_of(app_serves_record)
                                  if "app_serves" in failing else None))}
                       if _env_stop else {}),
                }
                evidence[_checks_failing.KEY] = checks_record
                dissent = {
                    "unresolved_gates": failing,
                    "adversarial_verdict": verdict,
                    "review_confidence": review_confidence,
                    "review_summary": (r3.get("summary") or "")[:2000],
                    "consistency_summary": (r6.get("summary") or "")[:1000],
                    "rounds_used": rounds_used,
                    "quality_gate_id": qg_id,
                }
                evidence["unresolved_dissent"] = dissent
                # Carry the failing gates and their open findings (verbatim, security first)
                # into the follow-up task, ahead of the deferred findings.
                deferred_findings = (_checks_failing.followup_findings(checks_record)
                                     + list(deferred_findings))
                with _transaction(engine) as c:
                    c.execute(sql(
                        "UPDATE code_task_runs SET state=CAST(:s AS JSONB), "
                        "finalize_ctx=COALESCE(finalize_ctx,'{}'::jsonb) "
                        "|| jsonb_build_object('unresolved_dissent', CAST(:d AS JSONB), "
                        "'checks_failing', CAST(:cf AS JSONB)), "
                        "updated_at=now() WHERE id=:id"),
                        {"s": json.dumps(evidence), "d": json.dumps(dissent),
                         "cf": json.dumps(checks_record), "id": run_id})
                    emit_event(c, project_id, "code_task.shipped_with_dissent", "boss",
                               "code_task_run", run_id, dissent)
                    if action == _checks_failing.ACTION:
                        emit_event(c, project_id, _checks_failing.OPENED_EVENT, "boss",
                                   "code_task_run", run_id,
                                   {"failing_gates": _checks_failing.gate_names(checks_record),
                                    "security": checks_record.get("security"),
                                    "findings": len(checks_record.get("findings") or []),
                                    "why": "the repair rounds are spent; the PR opens with its "
                                           "checks failing instead of waiting for a waiver"})
                # Fall through to GATE PASSED below — ship it.
            elif action == "repair":
                # AUTONOMOUS REVIEW-REPAIR (BOSS's moat: agents converge in a loop, not a human).
                # EVERY failure that reaches this quality gate is a code-quality issue a fresh full
                # re-run with the findings fed back can plausibly fix. Bounded by max_repair_rounds.
                _finish_vms(success=False)  # retain this round's VMs for inspection
                with _transaction(engine) as c:
                    _release(
                        budget, c, project_id, reservation_id,
                        f"auto review-repair (round {rounds_used + 1}): {failing}",
                        run_id=run_id,
                    )
                    emit_event(c, project_id, "code_task.review_repair_round", "boss",
                               "code_task_run", run_id,
                               {"round": rounds_used + 1, "of": max_repair_rounds,
                                "failing_gates": failing})
                # COOPERATIVE CANCELLATION. Cancelling marks the run row and kills the queued
                # JOB, but the pipeline already executing inside the worker keeps going — so a
                # run cancelled 25 minutes earlier reached this point, spawned a repair child,
                # and two runs burned tokens on the same lineage concurrently. Before spending
                # money on a child, confirm this run is still meant to be alive.
                with _transaction(engine) as c:
                    _cur = c.execute(sql("SELECT status FROM code_task_runs WHERE id=:id"),
                                     {"id": run_id}).scalar()
                if _cur in ("cancelled", "failed"):
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.repair_abandoned", "boss",
                                   "code_task_run", run_id,
                                   {"reason": f"run is {_cur}; not spawning a repair child",
                                    "failing_gates": failing})
                    return {"status": _cur, "done": True, "cancelled_before_repair": True}
                # PERSIST THE WORK BEFORE HANDING IT TO A REPAIR.
                # The sandbox is ephemeral and the work branch was only ever pushed when a PR
                # was opened. A run that goes to `repairing` never opens one, so its entire tree
                # was DESTROYED at teardown — and retry_code_task's promise to the next attempt
                # ("the previous attempt's code is ALREADY PRESENT in your working tree on
                # branch X") was false. The child cloned a branch that did not exist, found
                # nothing, and rebuilt from scratch. Proven on crun_bda12caa: it authored 2,320
                # lines, opened no PR, no lineage branch exists on the remote, and its reviewer
                # reported being handed "a different tree" with 158 tests instead of 240.
                # Every "repair" in this program has therefore been a disguised rebuild.
                try:
                    _files = (list(accumulated.items()) if use_microvm
                              else [(fc.path, fc.content) for fc in sandbox.diff()])
                    if _files:
                        _guard_write_boundary("repair_handoff", [p for p, _ in _files])
                    if _files and not _push_held("repair_handoff"):
                        sf.github.ensure_branch(work_branch, base_branch)
                        for _path, _content in _files:
                            sf.github.upsert_file(
                                work_branch, _path, _content,
                                f"wip({run_id}): persist attempt for repair")
                        _record_work_branch("repair_handoff")
                        with _transaction(engine) as c:
                            emit_event(c, project_id, "code_task.work_persisted", "boss",
                                       "code_task_run", run_id,
                                       {"branch": work_branch, "files": len(_files),
                                        "why": "so the repair patches this tree instead of "
                                               "rebuilding it from nothing"})
                except Exception as exc:  # never let persistence failure block the repair
                    _log_caught(logger)
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.work_persist_failed", "boss",
                                   "code_task_run", run_id,
                                   {"branch": work_branch,
                                    "error": f"{type(exc).__name__}: {exc}"[:200]})
                _save_workspace("repair_handoff")
                from .code_task_service import RetryNeedsPerson, retry_code_task
                try:
                    _repair_note = ("Autonomous review-repair: the quality gate blocked on "
                              f"{', '.join(failing)}. Address EVERY review finding below so ALL "
                              "gates pass, and do NOT regress the checks that already passed. If "
                              "'tests_strong_enough' failed, STRENGTHEN the tests so a one-line "
                              "mutation to the logic is caught."
                              # The app's own startup error, so the repair fixes THAT rather
                              # than rediscovering it (crun_3e370c11's ImportError).
                              + (" 'app_serves' failed: "
                                 + _app_serves_sentence(app_serves_record)[:1600]
                                 if "app_serves" in failing else "")
                              # The other app's files, by name, so the repair restores them.
                              + ("\n\n" + _other_app_note()
                                 if STAYED_IN_APP_GATE in failing and _other_app_files else "")
                              # The planned packages still missing, by name (G20).
                              + ("\n\n" + _build_coverage.repair_brief(_coverage_record)
                                 if _build_coverage.GATE in failing and _coverage_record else "")
                              # The manifest errors, exactly as the deploy words them.
                              + ("\n\n" + _deploy_manifest_gate.repair_brief(_manifest_record)
                                 if _deploy_manifest_gate.GATE in failing and _manifest_record
                                 else "")
                              # The must-haves the acceptance check found undelivered.
                              + ("\n\nMUST-HAVES NOT DELIVERED (the acceptance check read the "
                                 "whole branch; deliver each one for real):\n"
                                 + _acceptance_gate.findings_summary(_acceptance_record)[:4000]
                                 if _acceptance_gate.GATE in failing and _acceptance_record
                                 else ""))
                    # BOSS's own decision, so under the person's grant or not at all
                    # (retry_code_task(automatic=True)).
                    nxt = retry_code_task(engine, settings, jobs, run_id, fix_note=_repair_note,
                                          automatic=True)
                except RetryNeedsPerson as withheld:
                    with _transaction(engine) as c:
                        emit_event(c, project_id, "code_task.auto_retry_withheld", "boss",
                                   "code_task_run", run_id,
                                   {"why": str(withheld)[:300], "failing_gates": failing})
                        return _fail(c, run_id, project_id,
                                     f"The quality gate blocked on {', '.join(failing)}, and "
                                     f"{str(withheld)[0].lower()}{str(withheld)[1:]}",
                                     failure_class="needs_human", reason_code="repair_needs_person")
                with _transaction(engine) as c:
                    # Fenced: a stale execution must not be able to declare a repair round.
                    if not _fenced_status(
                            "repairing",
                            "phase='done', error=:e, finalize_ctx=COALESCE(finalize_ctx,'{}'::jsonb) "
                            "|| jsonb_build_object('review_repair_next_run', CAST(:nx AS text), "
                            "'review_repair_round', CAST(:rd AS int), "
                            "'failing_gates', CAST(:fg AS JSONB))",
                            {"e": f"Auto review-repair round {rounds_used + 1} (gates: {failing}); "
                                  f"iterating autonomously in {nxt.get('run_id')}.",
                             "fg": json.dumps(list(failing)),
                             "nx": nxt.get("run_id"), "rd": rounds_used + 1}):
                        emit_event(c, project_id, "code_task.terminal_write_refused", "boss",
                                   "code_task_run", run_id, {"attempted": "repairing"})
                return {"status": "repairing", "done": True, "review_repair": True,
                        "next_run_id": nxt.get("run_id"), "round": rounds_used + 1,
                        "failing_gates": failing}
            elif action == "block":
                _finish_vms(success=False)  # retain the stage VMs for inspection
                if not _install_fail[0]:
                    from ..templates.gate import install_failure_of as _tpl_install_failure

                    _install_fail[0] = _tpl_install_failure(
                        ((_template_record or {}).get("evidence") or {}).get("template_tests"))
                _blocked_error, _blocked_reason = blocked_gate_messages(
                    qg_id, failing, app_serves_record,
                    ((_template_record or {}).get("evidence") or {}).get("template_tests"),
                    _install_fail[0], blockers=_blockers)
                # Human escape hatch: preserve the produced diff so an operator can WAIVE the failing
                # gate(s) and open the PR without a re-run. Governance is kept — gates the human does
                # NOT waive still block, and the PR still carries its own merge-gate Decision.
                pending = ([{"path": p, "content": content} for p, content in accumulated.items()]
                           if use_microvm else
                           [{"path": fc.path, "content": fc.content} for fc in sandbox.diff()])
                if "no_committed_secrets" in failing:
                    # A diff with a secret in it is not kept anywhere a person or a waiver could
                    # ship it from (the gate is unwaivable): the run keeps the gate's findings.
                    pending = []
                with _transaction(engine) as c:
                    _release(budget, c, project_id, reservation_id, f"quality gate failed: {qg_id}", run_id=run_id)
                    from .build_files import BuildFilesUnavailable as _FilesUnavailable
                    from .build_files import put as _put_build_files

                    # THE DIFF IS A BUILD FILE (build_files): written first, in its own savepoint, so
                    # a key provider that does not answer can never roll back the block, its failing
                    # gates or the budget release below — the build is blocked either way, and says
                    # why the diff is missing. `put` returns the files when they are plaintext (off),
                    # which the whole-ctx rewrite below then carries; sealed, it carries none.
                    _plain_files: dict = {}
                    _diff_note: dict = {}
                    try:
                        with c.begin_nested():
                            _plain_files = _put_build_files(c, run_id, {"pending_diff": pending},
                                                            project_id=project_id) or {}
                    except _FilesUnavailable as _exc:
                        _diff_note = {"pending_diff_unsaved": _exc.code}
                        emit_event(c, project_id, "code_task.diff_not_saved", "boss", "code_task_run", run_id,
                                   {"reason": _exc.code, "why": "the run data key did not answer; the build "
                                    "is blocked without a preserved diff, so a waiver must re-run it"})
                    ctx = {**{k: v for k, v in fctx.items() if k not in ("saved_workspace", "pending_diff",
                                                                         "inherited_design")},
                           **_plain_files, **_diff_note,
                           "failing_gates": failing,
                           "quality_gate_id": qg_id, "pr_summary": r2.get("summary", "")[:600],
                           **({"sandbox_task_id": guest_vm_ids[-1]} if guest_vm_ids else {}),
                           **({"install_failure": _install_fail[0]} if _install_fail[0] else {})}
                    # A TEMPLATE GATE CANNOT BE WAIVED (factory_view.UNWAIVABLE_GATES), so a build
                    # it stopped is not waiting on anybody's waiver: blocked and done, saying why
                    # and what to do. Parked at awaiting_gate_override, the workflow above it
                    # waited for a waiver nobody could give.
                    from ..templates.gate import hold_outcome as _tpl_hold_outcome

                    _held = _tpl_hold_outcome(
                        failing, _install_fail[0], app_serves=app_serves_record,
                        template_tests=((_template_record or {}).get("evidence") or {}).get("template_tests"),
                        secret_scan=((_template_record or {}).get("evidence") or {}).get("secret_scan"),
                        tests={"failed_check": _failed_check[0]} if _failed_check[0] else None)
                    if _held is not None:
                        ctx["template_hold"] = _held
                    c.execute(sql(
                        "UPDATE code_task_runs SET status='blocked', phase=:ph, "
                        "error=:e, finalize_ctx=CAST(:fc AS JSONB), updated_at=now() WHERE id=:id"),
                        {"e": _held["error"] if _held else _blocked_error,
                         "ph": "done" if _held else "awaiting_gate_override",
                         "fc": pg_json(ctx), "id": run_id})
                    on_status_written(c, run_id)
                _rescue_pr(_blocked_reason)
                return {"status": "blocked", "done": True, "awaiting_gate_override": _held is None,
                        "quality_gate_id": qg_id, "failing_gates": failing}

        # THE QUALITY BAR'S FOLLOW-UPS are never dropped: what the bar let through (a gate that
        # did not block, a flaky test) joins the deferred findings, so the PR body, the Pass 2
        # hand-off and the follow-up build carry one list.
        _bar_followups = _quality_bar.followup_findings(
            _quality_bar.followups_of(gates), evidence, flaky=_flaky_tests)
        if _bar_followups:
            _have = {" ".join(str(f.get("text") or "").split()).lower()
                     for f in deferred_findings}
            deferred_findings = list(deferred_findings) + [
                f for f in _bar_followups
                if " ".join(str(f.get("text") or "").split()).lower() not in _have]
        # THE ONE LIST every reader of this build's follow-ups reads (the PR body, the merge
        # card): the final deferred findings, whichever fix round last changed them.
        evidence["deferred_findings"] = list(deferred_findings or [])
        # WHO TAKES THE FOLLOW-UPS (quality_bar.QUEUED_KEY), decided with the same rules the
        # spawn below applies, so the merge card and the PR say what will really happen: a
        # follow-up build ("queued, BOSS is fixing it"), the workflow's More tests pass, the
        # build already on this branch, or listed for later. Corrected after the PR opens if the
        # follow-up build then does not start (_correct_followup_card).
        _takes = None
        if (deferred_findings and not fctx.get("is_followup") and not _recheck
                and (getattr(settings, "code_review_followup_tasks", True)
                     or isinstance(evidence.get("checks_failing"), dict))):
            _takes = "queued"
            try:
                from .code_task_service import lineage_branch_owner
                from .workflow_capability_runner import pass_two_pending

                with _transaction(engine) as c:
                    if (fctx.get("workflow_run_id") and not isinstance(
                            evidence.get("checks_failing"), dict)
                            and pass_two_pending(c, str(fctx.get("workflow_run_id")))):
                        _takes = "pass_two"
                    elif lineage_branch_owner(c, project_id, str(fctx.get("root_run_id")
                                                                 or run_id), exclude=(run_id,)):
                        _takes = "owner"
            except Exception:  # noqa: BLE001 — unknown: the spawn decides; the card is corrected
                _log_caught(logger)
        evidence[_quality_bar.QUEUED_KEY] = _takes or False
        if hasattr(gates, "bar"):
            _quality_bar.stamp(evidence, gates, flaky=_flaky_tests)
            try:  # the final list, on the run and its gate row (a fix round may have changed it)
                _final = json.dumps({_quality_bar.KEY: evidence[_quality_bar.KEY],
                                     "gates_followup": evidence["gates_followup"],
                                     "deferred_findings": evidence.get("deferred_findings") or []})
                with _transaction(engine) as c:
                    c.execute(sql("UPDATE code_task_runs SET state = COALESCE(state,'{}'::jsonb) "
                                  "|| CAST(:s AS JSONB) WHERE id = :id"), {"s": _final, "id": run_id})
                    c.execute(sql("UPDATE quality_gates SET evidence = COALESCE(evidence,'{}'::jsonb) "
                                  "|| CAST(:s AS JSONB) WHERE code_task_run_id = :id"),
                              {"s": _final, "id": run_id})
            except Exception:  # noqa: BLE001 — bookkeeping: the PR still carries the list
                _log_caught(logger)

        # GATE PASSED — open the PR via the existing software-factory path.
        # (A re-check reaches the PR terminal with no files: its verdict and card, no commit.)
        if not _recheck and _push_held("pull_request"):
            # Unreachable by design (a failing template gate never ships), kept as the last
            # door: a template build whose gates did not pass opens no PR, whatever led here.
            with _transaction(engine) as c:
                _release(budget, c, project_id, reservation_id, "template gates did not pass",
                         run_id=run_id)
                from ..templates.gate import hold_outcome as _tpl_hold_outcome

                _held = _tpl_hold_outcome([g for g in TEMPLATE_GATES
                                           if (_tpl_gates or {}).get(g) is not True],
                                          _install_fail[0],
                                          secret_scan=((_template_record or {}).get("evidence")
                                                       or {}).get("secret_scan"),
                                          template_tests=((_template_record or {}).get("evidence")
                                                          or {}).get("template_tests"),
                                          tests=({"failed_check": _failed_check[0]}
                                                 if _failed_check[0] else None))
                c.execute(sql("UPDATE code_task_runs SET status='blocked', phase='done', error=:e, "
                              "updated_at=now() WHERE id=:id"),
                          {"e": (_held or {}).get("error") or template_push_hold(_tpl_applies, _tpl_gates),
                           "id": run_id})
                on_status_written(c, run_id)
            return {"status": "blocked", "done": True, "failing_gates": [
                g for g in TEMPLATE_GATES if (_tpl_gates or {}).get(g) is not True]}
        # A FIX ROUND DOES NOT ASK FOR THE MERGE WITH A PERSON'S COMMENT UNANSWERED (BOSSAPP-948):
        # every required line comment gets Fixed (with the commit) or Disputed (with a reason).
        # One more turn of the implementer's own session, asking only for the missing answers.
        try:
            with _transaction(engine) as c:
                _frow = c.execute(sql("SELECT finalize_ctx FROM code_task_runs WHERE id=:id"),
                                  {"id": run_id}).mappings().first()
            from . import local_review as _local_review

            _missing = _local_review.unanswered_required((_frow or {}).get("finalize_ctx") or {})
            if _missing and impl_session_id:
                _req = [rc_ for rc_ in _open_operator_comments(engine, run_id, project_id)
                        if str(getattr(rc_, "ref", "") or "").startswith("lcc_")]
                _ord = review_comments.implementer_order(_req)
                _want = {str(e.get("id")) for e in _missing}
                _lines = [f"{i}. {rc_.location()} — {rc_.body}" for i, rc_ in enumerate(_ord, 1)
                          if getattr(rc_, "ref", None) in _want]
                if _lines:
                    a_ans, m_ans = _route("implement")
                    _before_ans_tree = _gate_integrity.compute_tree_fingerprint(
                        None if use_microvm else root,
                        changes=_snapshot_changes_for_gate(),
                    )
                    r_ans = a_ans.run_role(
                        "These line comments from a PERSON still have no answer. Answer each one "
                        "now (fix it first if it is not fixed yet):\n" + "\n".join(_lines) + "\n"
                        + review_comments.response_clause(), root, model=m_ans,
                        resume_session_id=impl_session_id)
                    cost += int(r_ans.get("cost_usd_micros") or 0)
                    _after_ans_tree = _gate_integrity.compute_tree_fingerprint(
                        None if use_microvm else root,
                        changes=_snapshot_changes_for_gate(),
                    )
                    if (
                        _after_ans_tree.get("tree_sha") != _before_ans_tree.get("tree_sha")
                        or _after_ans_tree.get("changes_digest") != _before_ans_tree.get("changes_digest")
                    ):
                        # BOSSAPP-1029: the late comment-answer turn modified files after the last
                        # gate run — invalidate the prior pass so the pre-PR integrity barrier
                        # re-verifies the exact tree before landing.
                        _gate_tracker.invalidate("post-gate comment answer turn modified files")
                    _record_comment_responses(engine, run_id, project_id, _ord,
                                              r_ans.get("summary") or "", round_i=99,
                                              changed_files=[])
        except Exception:  # noqa: BLE001 — Merge stays held by the open comments (ci_gate)
            _log_caught(logger)
        # GATE INTEGRITY BARRIER (BOSSAPP-1029): verify that the exact tree about to land on
        # the branch is byte-for-byte identical to the tree verified by the last authoritative
        # test run. Any repair/edit after the last test run invalidates the prior pass and forces
        # a re-run on the exact landing tree; if re-verification fails, refuse to ship a passing PR.
        _landing_files_check = (
            [FileChange(path=p, content=content) for p, content in accumulated.items()]
            if use_microvm else sandbox.diff()
        )
        _landing_deleted_check = _deleted_now()
        _landing_pairs_check = with_deletions(_landing_files_check, _landing_deleted_check)
        if not _recheck and test_cmd and not evidence.get("checks_failing"):
            _integrity = _gate_tracker.check_integrity(
                root=None if use_microvm else root,
                changes=_landing_pairs_check,
            )
            if not _integrity["ok"]:
                with _transaction(engine) as c:
                    emit_event(
                        c, project_id, "code_task.gate_verification_invalidated", "boss",
                        "code_task_run", run_id,
                        {
                            "reason": _integrity["reason"],
                            "verified_tree_sha": _integrity.get("verified_tree_sha"),
                            "current_tree_sha": _integrity.get("current_tree_sha"),
                            "verified_changes_digest": _integrity.get("verified_changes_digest"),
                            "current_changes_digest": _integrity.get("current_changes_digest"),
                        },
                    )
                if not use_microvm:
                    _reverify = _run_verify(record=True)
                    tests_passed = bool(_reverify.ok)
                    # THE SAME VERDICT AS THE GATE (video 2, run 7): the re-verify of a tree
                    # changed after the gate is judged like the gate's own run — a config-only
                    # change's suite is not its gate, and failures the base commit has too are
                    # not the change's. Only a failure the change caused stops the build.
                    _reverify_ok = reverify_ships(
                        passed=tests_passed, output=last_verify_output, remediation=_remediation,
                        config_only_lane=_config_only,
                        # CONFIG-ONLY FROM THE TREE THAT LANDS, never the diff before the gate:
                        # a later edit to a code file makes the change not config-only.
                        landing_paths=[p for p, _c in _landing_pairs_check
                                       if not _is_test_path(p)],
                        root=root,
                        classify=lambda out: classify_against_base(
                            project_id=project_id, root=root, base_branch=base_branch,
                            test_cmd=test_cmd, fail_output=str(out or ""),
                            cwd_rel=last_verify_cwd or ".", engine=engine))
                    official_tests_passed = tests_passed
                    official_test_exit = _reverify.exit_code
                    official_verify_output = last_verify_output
                    evidence["tests_passed"] = tests_passed
                    evidence["test_exit_code"] = official_test_exit
                    evidence["last_verify_output"] = official_verify_output
                    if "written_tests_pass" in gates:
                        gates["written_tests_pass"] = tests_passed
                    if "nothing_broke" in gates:
                        # The same door as every other re-judgement (a config-only change's
                        # crashed suite fails, one that ran no tests does not apply).
                        _set_nothing_broke(tests_passed)
                    if not _reverify_ok:
                        evidence["gate_integrity_invalidated"] = True
                        evidence["gate_integrity_reason"] = (
                            f"Re-verification after post-gate edit failed: {_integrity['reason']}"
                        )
                        with _transaction(engine) as c:
                            qg_id, qg_status = _record_quality_gate(
                                c, run_id=run_id, project_id=project_id, task_id=task_id,
                                job_id=job_id, evidence=evidence, gates=gates,
                            )
                            _release(
                                budget, c, project_id, reservation_id,
                                f"gate integrity re-verification failed: {qg_id}",
                                run_id=run_id,
                            )
                            c.execute(
                                sql(
                                    "UPDATE code_task_runs SET status='blocked', phase='done', "
                                    "error=:e, updated_at=now() WHERE id=:id"
                                ),
                                {
                                    "e": evidence["gate_integrity_reason"],
                                    "id": run_id,
                                },
                            )
                            on_status_written(c, run_id)
                        return {
                            "status": "blocked",
                            "done": True,
                            "quality_gate_id": qg_id,
                            "failing_gates": [k for k, v in gates.items() if not v],
                            "gate_integrity_invalidated": True,
                        }
        if _gate_tracker.verified_tree_sha:
            evidence["verified_tree_sha"] = _gate_tracker.verified_tree_sha
        if _gate_tracker.verified_changes_digest:
            evidence["verified_changes_digest"] = _gate_tracker.verified_changes_digest
        if _gate_tracker.verified_head_sha:
            evidence["verified_head_sha"] = _gate_tracker.verified_head_sha

        _finish_vms(success=True)
        _declare_preview_app()
        _commit_approved_prd()
        # ONE APPROVAL PER BUILD, not per slice. A decomposed build breaks a product into ordered
        # slices that all commit to the SAME lineage branch (via _commit_stage). Opening a PR +
        # human approval on every slice is what a customer never wants — 6 tasks, 6 PRs, 6 gates
        # for one website. So only the FINAL slice opens a PR (the whole accumulated site, one
        # approval); earlier slices complete silently on the shared branch and advance the chain.
        # Recompute for the happy path (gate-failure branch may not have run).
        from . import pull_request_owed as _pr_owed

        _sliced = _pr_owed.nonfinal_slice(fctx)
        _nonfinal_slice = _sliced is not None
        _didx, _dtot = _sliced if _sliced else (None, None)
        # THE ONE DECISION, and its reason written ON THE RUN in words: a completed build with
        # no PR never ends silent (crun_5b11643d, 2026-11-18: completed, no PR, no card, no why).
        _no_pr = _pr_owed.owed(spec, fctx, branch=work_branch)
        if _no_pr is not None:
            # Eval/bake-off runs (open_pr=false) measure the gate not the delivery; a non-final
            # decomposition slice defers its PR to the final slice. Either way: record the verified
            # outcome, keep the work on the shared branch, and let the chain advance.
            # Same reason as the PR path, and the same rule: its OWN transaction,
            # committed before the terminal write takes a lock on the same row.
            _close_phase()
            with _transaction(engine) as c:
                # BOSS-280: settle real LLM spend before releasing. A prior plain release
                # (no run_id) left the reservation inactive so the settle path failed soft
                # and bake-off / non-final-slice spend vanished from the ledger.
                _release(
                    budget, c, project_id, reservation_id,
                    ("gate passed; non-final decomposition slice — PR deferred to final slice"
                     if _nonfinal_slice else "gate passed; PR suppressed (open_pr=false)"),
                    run_id=run_id,
                )
                if not _fenced_status("completed", "phase='done', " + _pr_owed.record_clause(),
                                      {"no_pr": _pr_owed.record_value(_no_pr)}):
                    emit_event(c, project_id, "code_task.terminal_write_refused", "boss",
                               "code_task_run", run_id, {"attempted": "completed_no_pr"})
                emit_event(c, project_id, "code_task.completed_no_pr", "boss",
                           "code_task_run", run_id,
                           {"quality_gate_id": qg_id,
                            "reason": _no_pr["reason"], "words": _no_pr["words"],
                            "slice": f"{_didx}/{_dtot}" if _nonfinal_slice else None})
            plane_sync.on_event(engine, settings, run_id, "code_task.completed_no_pr")  # P2
            return {"status": "completed", "done": True, "quality_gate_id": qg_id,
                    "pr_suppressed": True, "decomposition_nonfinal": _nonfinal_slice}

        with _transaction(engine) as c:
            _phase(c, "opening_pr")
            try:
                if not budget.assert_active_reservation(c, project_id, reservation_id):
                    renewed = budget.reserve(
                        c, project_id, category="code_task",
                        amount_usd_micros=_build_budget.reservation_estimate(
                            c, settings, project_id),
                        reason=f"re-reserve to open PR (original expired): {title[:48]}",
                        expires_in_minutes=30, job_id=job_id, risk_tier=spec.get("risk_tier"))
                    if renewed.get("status") == "reserved":
                        reservation_id = renewed["reservation_id"]
                        emit_event(c, project_id, "code_task.reservation_renewed", "boss",
                                   "code_task_run", run_id,
                                   {"reason": "original reservation expired before the PR step; "
                                              "the spend already occurred, so the PR proceeds",
                                    "reservation_id": reservation_id})
            except Exception as exc:  # never let bookkeeping sink finished work
                _log_caught(logger)
                emit_event(c, project_id, "code_task.reservation_renew_failed", "boss",
                           "code_task_run", run_id, {"error": f"{type(exc).__name__}: {exc}"[:200]})
            from .checks_failing import KEY as _CF_KEY, pr_section as _cf_section
            from . import pr_follow_up as _pr_fu, review_packet as _rp_title

            _checks = evidence.get(_CF_KEY) if isinstance(evidence.get(_CF_KEY), dict) else None
            c.execute(sql(
                "UPDATE code_task_runs SET finalize_ctx = "
                "COALESCE(finalize_ctx,'{}'::jsonb) "
                "|| jsonb_build_object('past_last_stage_boundary', true), updated_at=now() "
                "WHERE id=:id"), {"id": run_id})
            _change_title = (_rp_title.work_root_title(c, run_id, fctx)
                             or _pr_fu.work_name(title) or title)
            _pr_trailers = agent_acts.pr_trailers(c, run_id)

        _abort_if_cancelled("before opening the PR", spends=False)
        if use_microvm:
            _replan_microvm()
        _halt_if_needs_person()  # never a PR of code no gate could run
        _pr_files = ([FileChange(path=p, content=content)
                      for p, content in accumulated.items()]
                     if use_microvm else sandbox.diff())
        _pr_deleted = _deleted_now()
        if _recheck:
            if _pr_files:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.recheck_discarded_changes", "boss",
                               "code_task_run", run_id,
                               {"paths": [f.path for f in _pr_files][:40]})
            _pr_files = []
            _pr_deleted = []
        _pr_summary = _cf_section(_checks) + _generated_pr_summary(
            engine, settings, run_id, project_id, title=title, evidence=evidence,
            gates=gates, paths=[f.path for f in _pr_files], qg_id=qg_id,
            host_kind=("local" if getattr(sf.github, "kind", "") == "local" else "github"),
            head_sha=str(evidence.get("verified_head_sha") or ""))
        # THE MUST-HAVE TABLE (acceptance_gate.pr_section) right after the failing checks.
        _acc_section = _acceptance_gate.pr_section(evidence.get(_acceptance_gate.KEY))
        if _acc_section:
            _cf_lead = _cf_section(_checks)
            _pr_summary = _cf_lead + _acc_section + _pr_summary[len(_cf_lead):]
        # WHAT BOSS UNDID IN THE PARTNER'S FILE (input_fidelity.enforce_minimal), on the PR.
        _undone = _input_fidelity.pr_section(_validation if isinstance(_validation, dict)
                                             else None)
        if _undone:
            _pr_summary = _pr_summary.rstrip() + "\n\n" + _undone
        _expected_digest = (
            None if (_recheck or _checks) else _gate_tracker.verified_changes_digest
        )
        _abort_if_cancelled("before opening the PR", spends=False)
        _guard_write_boundary(
            "propose_pull_request",
            [f.path for f in (_pr_files or [])] + [str(p) for p in (_pr_deleted or [])],
        )
        # REJECTED BEFORE ANY MERGE CARD: decided once, for every attempt below.
        _no_merge_card = _workflow_rejects_it(engine, fctx, _remediation, _validation)
        proposal = sf.propose_pull_request(
            None, project_id, task_id, reservation_id=reservation_id,
            dedupe_key=f"code:task:{run_id}", title=_change_title,
            branch_name=work_branch,
            summary=_pr_summary + _pr_trailers,
            files=_pr_files, deleted_paths=_pr_deleted,
            created_by_job_id=job_id, actual_usd_micros=cost,
            evidence=evidence, quality_gate_id=qg_id, run_id=run_id,
            pr_base=(_release_target["pr_base"] if _release_target else repo_base_branch),
            require_test_evidence=True,
            verified_changes_digest=_expected_digest,
            verified_tree_sha=_gate_tracker.verified_tree_sha,
            gate_integrity_invalidated=(False if (_recheck or _checks) else _gate_tracker.invalidated),
            gate_integrity_reason=_gate_tracker.invalidation_reason,
            **({"parent_branch": parent_branch} if parent_branch else {}),
            **({"checks_failing": _checks} if _checks else {}),
            monitoring_removals=_monitoring_removals(spec),
            db_engine=engine, merge_question=not _no_merge_card)

        status = proposal.get("status")
        for _pr_attempt in (2, 3):
            if status in ("created", "succeeded", "reused"):
                break
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.pr_retry", "boss", "code_task_run", run_id,
                           {"attempt": _pr_attempt, "prior_status": status})
                try:
                    if not budget.assert_active_reservation(c, project_id, reservation_id):
                        renewed = budget.reserve(
                            c, project_id, category="code_task",
                            amount_usd_micros=_build_budget.reservation_estimate(
                                c, settings, project_id),
                            reason=f"re-reserve PR retry {_pr_attempt}: {title[:48]}",
                            expires_in_minutes=30, job_id=job_id, risk_tier=spec.get("risk_tier"))
                        if renewed.get("status") == "reserved":
                            reservation_id = renewed["reservation_id"]
                            emit_event(
                                c, project_id, "code_task.reservation_renewed", "boss",
                                "code_task_run", run_id,
                                {"reason": "retry after reservation release/expiry",
                                 "attempt": _pr_attempt, "reservation_id": reservation_id},
                            )
                except Exception as exc:  # never let bookkeeping sink finished work
                    _log_caught(logger)
                    emit_event(
                        c, project_id, "code_task.reservation_renew_failed", "boss",
                        "code_task_run", run_id,
                        {"attempt": _pr_attempt, "error": f"{type(exc).__name__}: {exc}"[:200]},
                    )
                _pr_trailers = agent_acts.pr_trailers(c, run_id)
            _abort_if_cancelled("before retrying the PR", spends=False)
            try:
                _guard_write_boundary(
                    "propose_pull_request",
                    [f.path for f in (_pr_files or [])] + [str(p) for p in (_pr_deleted or [])],
                )
                proposal = sf.propose_pull_request(
                    None, project_id, task_id, reservation_id=reservation_id,
                    dedupe_key=f"code:task:{run_id}", title=_change_title,
                    branch_name=work_branch,
                    summary=_pr_summary + _pr_trailers,
                    files=_pr_files, deleted_paths=_pr_deleted,
                    created_by_job_id=job_id, actual_usd_micros=cost,
                    evidence=evidence, quality_gate_id=qg_id, run_id=run_id,
                    pr_base=(_release_target["pr_base"] if _release_target else repo_base_branch),
                    require_test_evidence=True,
                    verified_changes_digest=_expected_digest,
                    verified_tree_sha=_gate_tracker.verified_tree_sha,
                    gate_integrity_invalidated=(False if (_recheck or _checks) else _gate_tracker.invalidated),
                    gate_integrity_reason=_gate_tracker.invalidation_reason,
                    **({"parent_branch": parent_branch} if parent_branch else {}),
                    **({"checks_failing": _checks} if _checks else {}),
                    monitoring_removals=_monitoring_removals(spec),
                    db_engine=engine, merge_question=not _no_merge_card)
                status = proposal.get("status")
            except Exception as exc:  # noqa: BLE001
                _log_caught(logger)
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.pr_retry_failed", "boss",
                               "code_task_run", run_id,
                               {"attempt": _pr_attempt, "error": f"{type(exc).__name__}: {exc}"[:200]})
        # AN ALREADY-OPEN PULL REQUEST IS A SUCCESS, NOT A FAILURE.
        #
        # The retry loop above breaks on "reused" — it knows a deduped effect means the work is
        # done — and then this check rejected the very status the loop accepted. Two conditions
        # about the same thing, two lines apart, disagreeing.
        #
        # The cost: a run interrupted AFTER its PR was opened could never complete. On the
        # re-delivery the proposal hits its dedupe key, returns "reused", and the run is blocked
        # with `PR not created after 3 attempts: reused` and a null pull_request_url — while the
        # pull request sits open on GitHub. Measured on crun_1da493dc, whose PR was created at
        # 23:50:46 and whose run ended blocked an hour later.
        #
        # Guarded on actually HAVING a url: a reuse of some earlier effect that produced no pull
        # request is not a shipped change, and must still block.
        _reused_pr = status == "reused" and bool(proposal.get("pull_request_url"))
        if status not in ("created", "succeeded", "blocked", "reused"):
            # THE BUILD IS DONE; ONLY THE DELIVERY FAILED (GitHub/network, after its in-place
            # retries). Its diff, summary and gate verdict are kept on the run, and Retry runs
            # ONLY the push and the pull request (code_task_service.redeliver_code_task) — no new
            # design, tests, implementation or review. It used to block, or crash into a full
            # automatic rebuild, after every gate had passed. A `blocked` answer (it waits on a
            # person's decision) and a `reused` effect keep their own handling below.
            _save_workspace("delivery_failed")
            with _transaction(engine) as c:
                _release(budget, c, project_id, reservation_id,
                         "the build finished its gates; delivering it to GitHub failed",
                         run_id=run_id)
                return hold_delivery(
                    c, run_id, project_id,
                    files=[{"path": f.path, "content": f.content} for f in _pr_files],
                    summary=_pr_summary, quality_gate_id=qg_id, branch=work_branch,
                    detail=str(proposal.get("message") or proposal.get("error") or status))
        if status not in ("created", "succeeded") and not _reused_pr:
            rescued = _rescue_pr(f"the pull-request step failed 3 times ({status})")
            with _transaction(engine) as c:
                c.execute(sql("UPDATE code_task_runs SET status='blocked', phase='done', "
                               "decision_id=:d, error=:e, updated_at=now() WHERE id=:id"),
                          {"d": proposal.get("decision_id"),
                           "e": (f"PR not created after 3 attempts: {status}"
                                 + (f" — partial work shipped as {rescued}" if rescued else "")),
                           "id": run_id})
                on_status_written(c, run_id)
            return {"status": "blocked", "done": True, "quality_gate_id": qg_id, **proposal}

        # The findings go ON the pull request, at the lines they are about.
        evidence["review_comments_posted"] = _post_review_comments_to_pr(
            sf, proposal, evidence, engine, project_id, run_id)

        # WAIT FOR CI before the deploy approval (services/ci_gate.py). Blocking and bounded
        # (BOSS_CI_WAIT_TIMEOUT_SECONDS), each look in its own short transaction. A failure or a
        # timeout is recorded against the pull request, and the merge and deploy approvals
        # refuse until CI passes; a repository with no CI is said so and not waited on.
        if int(getattr(settings, "ci_wait_timeout_seconds", 0) or 0) > 0:
            with _transaction(engine) as c:
                _phase(c, "waiting_for_ci")
            evidence["ci_wait"] = _wait_for_ci(engine, settings, sf, proposal, project_id,
                                               run_id, f"{owner}/{repo}")

        # Bank `opening_pr` before the terminal write erases the clock it was measured
        # by — in its OWN transaction, committed first, never nested inside the one the
        # terminal write runs in.
        _close_phase()
        # THE COMMIT THIS RUN SHIPPED/JUDGED, recorded with it (finalize_ctx.final_head_sha): what a
        # config deploy of this build reads its files at (config_deploy.files_from_build), never the
        # lineage branch's tip, which a later run may have moved; and what a production release of
        # this build must ship (quality_bar.build_commits / _commit_check). Recorded on every
        # finished build, a re-check too (it judges the branch head and pushes nothing).
        _final_head = ""
        try:
            _snap = sf.github.branch_snapshot(str(proposal.get("branch_name") or work_branch))
            _final_head = str(_snap.get("sha") or _snap.get("commit_sha") or "")
        except Exception:  # noqa: BLE001 — unrecorded: a config deploy of this run then refuses
            _log_caught(logger)
        if not _final_head:
            # the proposal's own head, else the checked-out HEAD (quality_bar reads it too)
            _final_head = str((proposal.get("head_sha") if isinstance(proposal, dict) else "") or "")
            if not _final_head:
                try:
                    # Read-only, as the run's uid, pinned to the tree (git_safety.tree_git).
                    from .git_safety import tree_git

                    _got = tree_git(root, "rev-parse", "HEAD", timeout=10)
                    _final_head = (_got.stdout.strip()
                                   if _got is not None and _got.returncode == 0 else "")
                except Exception:  # noqa: BLE001
                    _final_head = ""
        if _final_head and not re.fullmatch(r"[0-9a-fA-F]{7,40}", _final_head):
            _final_head = ""
        _final_head = _final_head.lower()
        if _final_head:
            # ITS OWN TRANSACTION, committed before the terminal write: `_fenced_status` opens
            # another connection on the same row, so holding this UPDATE open across it waits on
            # itself until the statement timeout.
            with _transaction(engine) as c:
                c.execute(sql("UPDATE code_task_runs SET finalize_ctx = COALESCE(finalize_ctx, "
                              "'{}'::jsonb) || jsonb_build_object('final_head_sha', CAST(:h AS text)) "
                              "WHERE id = :id"), {"h": _final_head, "id": run_id})
        with _transaction(engine) as c:
            _ok = _fenced_status(
                "completed",
                "phase='done', pull_request_url=:u, pull_request_number=:n, decision_id=:d",
                {"u": proposal.get("pull_request_url"),
                 "n": proposal.get("pull_request_number"),
                 "d": proposal.get("decision_id")})
            if not _ok:
                # Another execution already finished this run. Do not overwrite its verdict.
                emit_event(c, project_id, "code_task.terminal_write_refused", "boss",
                           "code_task_run", run_id, {"attempted": "completed"})
            emit_event(c, project_id, "code_task.pr_opened", "boss", "code_task_run", run_id,
                       {"pull_request_url": proposal.get("pull_request_url"),
                        "decision_id": proposal.get("decision_id"), "quality_gate_id": qg_id})
        plane_sync.on_event(engine, settings, run_id, "code_task.pr_opened")  # P2: comment the PR link
        # CI FAILED AFTER THE PR OPENED: one bounded repair round in the same lineage
        # (repair_after_ci_failure). After the terminal write, so the attempt chains off a
        # settled run; the merge/deploy approvals stay refused meanwhile (ci_gate).
        ci_repair_run = (None if _recheck else   # a re-check never starts a build (R1)
                         repair_after_ci_failure(engine, settings, jobs, run_id, project_id,
                                                 fctx, evidence.get("ci_wait") or {}))
        # WHAT THIS RUN COST, DELIVERED AND LOST — recorded now, while every fact is fresh.
        #
        # Answering "what went wrong" on an 85-minute build took two hours of reading container
        # logs, job leases, sandbox file mtimes and gate events by hand, and every fact needed
        # was already in the database. Deterministic and read-only, so it is a summary of
        # evidence rather than a second opinion about it, and wrapped because a retrospective
        # that can fail the run it describes is worse than none.
        # ONE SOURCE FOR THE COST: the build's record is the ledger's sum of its calls, the
        # fix round after review and the PR summary included (llm_telemetry.reconcile_run_cost).
        try:
            from .llm_telemetry import reconcile_run_cost

            with _transaction(engine) as c:
                reconcile_run_cost(c, run_id)
        except Exception:  # noqa: BLE001
            _log_caught(logger)
        try:
            from .run_retrospective import record as _record_retrospective
            with _transaction(engine) as c:
                _record_retrospective(c, project_id, run_id)
        except Exception:  # noqa: BLE001
            _log_caught(logger)
            logger.warning("retrospective not recorded for %s", run_id, exc_info=True)

        # AUTO-PREVIEW FOR APPS — in the background, never on this job (auto_preview_after_pr).
        if not fctx.get("is_followup"):
            auto_preview_after_pr(engine, settings, project_id=project_id, run_id=run_id,
                                  accumulated=accumulated)
        # DEFERRED FINDINGS → their own task on the shipped branch. After the PR exists, so a
        # bookkeeping failure can never cost the delivery; guarded so follow-ups don't recurse.
        followup_run_id = None
        # Never a follow-up on a PR the operator already merged or closed by hand — three
        # spawned in a row against one (CX PR #24) before this existed.
        _followup_ok, _followup_skip_reason = True, ""
        _pr_number = proposal.get("pull_request_number")
        if _pr_number:
            try:
                _followup_ok, _followup_skip_reason = should_create_followup_for_pr(
                    sf.github, pull_request_number=_pr_number)
            except Exception:  # noqa: BLE001 — a check that cannot run must not block the PR
                _log_caught(logger)
                _followup_ok, _followup_skip_reason = True, ""
        if not _followup_ok:
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.followup_skipped", "boss",
                           "code_task_run", run_id, {"reason": _followup_skip_reason})
        # THE NEXT ROUND OF A SPLIT FIX LIST (fix_rounds): this round's items are recorded done
        # or not, and the next round starts on this branch with its items and this round's open
        # findings — it owns the branch, so no separate follow-up starts beside it.
        _fq = fctx.get(_fix_rounds.KEY)
        if isinstance(_fq, dict) and _fq.get("items") and not _recheck and _followup_ok:
            _next_round = _fix_rounds.start_next_round(
                engine, settings, jobs, run_id=run_id, project_id=project_id, queue=_fq,
                leftovers=deferred_findings or ())
            if _next_round:
                _followup_ok = False
                _followup_skip_reason = (f"the next fix round ({_next_round}) carries this "
                                         "round's open findings")
        if _recheck:
            # A RE-CHECK NEVER STARTS A BUILD ON ITS OWN (#168 review R1): its findings go to
            # the ledger and ONE card, "Fix these (about $X)", starts the follow-up when a person
            # with the steer permission presses it.
            if _followup_ok and (deferred_findings or _checks):
                try:
                    _change_recheck.raise_fix_card(
                        engine, run_id=run_id, project_id=project_id, task_id=task_id,
                        title=title, spec=spec, base_branch=work_branch,
                        parent_root=str(fctx.get("root_run_id") or run_id),
                        parent_origin=fctx.get("origin"),
                        workflow_run_id=fctx.get("workflow_run_id"),
                        findings=list(deferred_findings or []), checks_failing=_checks)
                except Exception:  # noqa: BLE001 — the verdict is delivered; the card is extra
                    _log_caught(logger)
            _followup_ok, _followup_skip_reason = False, "a re-check never starts a build"
        # ONE OWNER PER PULL REQUEST (code_task_service.lineage_branch_owner). A workflow whose
        # More tests pass has not started yet hands the deferred findings to THAT pass — it
        # extends this same branch and PR next — instead of starting a second run on the branch
        # beside it; and a follow-up never starts while another run of the lineage works there.
        if (deferred_findings and _followup_ok and not _checks
                and not fctx.get("is_followup") and fctx.get("workflow_run_id")):
            _followup_ok, _followup_skip_reason = _findings_to_pass_two(
                engine, project_id, run_id, str(fctx.get("workflow_run_id")),
                deferred_findings)
        if deferred_findings and _followup_ok and _remediation_rejects_input(_remediation,
                                                                         _validation):
            # THE INPUT IS REJECTED, NOT DEFERRED (video 2 chain, 2026-12-02): a remediation whose
            # repository checker still reports blocking findings on the file is the input's to
            # fix — its workflow routes it (the rejection, a person). A follow-up started here
            # "fixed" the suite the bad file broke while the run was being rejected.
            _followup_ok = False
            _followup_skip_reason = ("the repository's checker still rejects the file; its "
                                     "workflow reports that instead of starting a follow-up")
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.followup_skipped", "boss",
                           "code_task_run", run_id,
                           {"reason": _followup_skip_reason, "findings": deferred_findings[:20]})
        elif deferred_findings and _followup_ok and _remediation:
            # A GIVEN FILE GETS A MINIMAL EDIT, NEVER A SECOND ONE BOSS STARTS ITSELF (video 2
            # chain, round 3, live engine): two reviewer nits on the partner's correct file
            # ("remove the header comment", "secret:// is not vault://") started a $0.45
            # follow-up that edited lines no checker finding asked for. A remediation changes
            # only what a finding asks; the reviewer's notes are listed on the PR for a person.
            _followup_ok = False
            _followup_skip_reason = ("a fix of a given file changes only what its checker asks; "
                                     "the review notes are listed for a person")
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.followup_skipped", "boss",
                           "code_task_run", run_id,
                           {"reason": _followup_skip_reason, "findings": deferred_findings[:20]})
        if deferred_findings and _followup_ok and not fctx.get("is_followup"):
            from .code_task_service import lineage_branch_owner

            with _transaction(engine) as c:
                _owner = lineage_branch_owner(c, project_id, str(fctx.get("root_run_id")
                                                                 or run_id),
                                              exclude=(run_id,))
            if _owner:
                _followup_ok = False
                _followup_skip_reason = (f"{_owner['id']} is already working on this branch; "
                                         "one run owns a pull request at a time")
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.followup_skipped", "boss",
                               "code_task_run", run_id,
                               {"reason": _followup_skip_reason, "branch_owner": _owner["id"],
                                "findings": deferred_findings[:20]})
        # A PR that opened with its checks failing always gets its follow-up: it is the fix.
        if (deferred_findings
                and (getattr(settings, "code_review_followup_tasks", True) or _checks)
                and not ((_checks or {}).get("stopped") or {}).get("no_followup")
                and not fctx.get("is_followup")
                and _followup_ok
                and not _already_spawned_followup(engine, run_id)):
            try:
                followup_run_id = _spawn_deferred_findings_task(
                    engine, settings, jobs, project_id=project_id, task_id=task_id,
                    spec=spec, base_branch=work_branch, findings=deferred_findings,
                    parent_run_id=run_id, parent_title=title,
                    parent_root=(fctx.get("root_run_id") or run_id),
                    parent_origin=fctx.get("origin"),
                    checks_failing=_checks,
                    parent_workflow_run_id=fctx.get("workflow_run_id"))
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.deferred_findings_task", "boss",
                               "code_task_run", run_id,
                               {"followup_run_id": followup_run_id,
                                "findings": deferred_findings[:20],
                                **({"checks_failing": True} if _checks else {})})
                    if _checks and followup_run_id:
                        # Where its fix is being built: the build page and the merge card
                        # name the follow-up next to the failing checks.
                        c.execute(sql(
                            "UPDATE code_task_runs SET finalize_ctx = jsonb_set("
                            "finalize_ctx, '{checks_failing,followup_run_id}', "
                            "to_jsonb(CAST(:f AS text))) WHERE id = :id "
                            "AND finalize_ctx ? 'checks_failing'"),
                            {"f": str(followup_run_id), "id": run_id})
            except _WorkflowRunEnded as ended:
                # Its workflow run has ended: nothing starts outside it (start_code_task).
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.followup_skipped", "boss",
                               "code_task_run", run_id,
                               {"reason": str(ended)[:300], "findings": deferred_findings[:20]})
            except Exception as exc:  # noqa: BLE001 — never fail a shipped PR on follow-up bookkeeping
                _log_caught(logger)
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.deferred_findings_task_failed", "boss",
                               "code_task_run", run_id,
                               {"error": f"{type(exc).__name__}: {exc}"[:300],
                                "findings": deferred_findings[:20]})
        # THE PR SAYS WHAT HAPPENED (quality_bar.followup_sentence): its body was written before
        # the spawn, so it names no follow-up build; now that one exists, it is named by its id.
        if followup_run_id and proposal.get("pull_request_number"):
            _name_followup_on_pr(sf.github, int(proposal["pull_request_number"]),
                                 str(followup_run_id))
        # THE CARD SAYS WHAT HAPPENED: it promised a follow-up build ("queued, BOSS is fixing
        # it") and none started (the PR was merged or closed meanwhile, the spawn failed, the
        # ledger already held every row) — it now says the follow-ups are listed for later.
        if (evidence.get(_quality_bar.QUEUED_KEY) == "queued" and not followup_run_id
                and proposal.get("decision_id")):
            _correct_followup_card(engine, str(proposal["decision_id"]))
        # A SECRET ONLY A PERSON CAN SET (checks_failing.wait_for_person): the draft PR is
        # open, and the build now waits for that person — one card saying what to set and
        # where, whose "Retry once set" runs the gates again on this branch and PR.
        if ((_checks or {}).get("stopped") or {}).get("reason") == "person":
            try:
                with _transaction(engine) as c:
                    _secret_card = _checks_failing_wait(
                        c, run_id=run_id, project_id=project_id, task_id=task_id,
                        record=_checks, pull_request_url=proposal.get("pull_request_url"))
                    on_status_written(c, run_id)
                if _secret_card:
                    return {"status": "waiting_on_person", "done": True,
                            "quality_gate_id": qg_id, "decision_id": _secret_card,
                            "checks_failing": _checks, **proposal,
                            "secret_decision_id": _secret_card}
            except Exception:  # noqa: BLE001 — the PR is open; the run stays completed
                _log_caught(logger)
        return {"status": "completed", "done": True, "quality_gate_id": qg_id,
                "deferred_findings": deferred_findings,
                "followup_run_id": followup_run_id,
                **({"ci_repair_run_id": ci_repair_run} if ci_repair_run else {}),
                **({"checks_failing": _checks} if _checks else {}), **proposal}

    except RunFenced as exc:
        # THE LOSER OF A RACE MUST NOT BURY THE WINNER.
        # A fenced executor no longer owns this run — another execution does, and may still be
        # working successfully. Falling through to the generic handler marked the whole run
        # FAILED on crun_ccfc0212 even though its work was checkpointed and a sibling was
        # mid-flight. Exit quietly, touch nothing: every write we could attempt would be
        # rejected anyway, and the owner is responsible for the run's outcome.
        _finish_vms(success=False)
        try:
            with _transaction(engine) as c:
                emit_event(c, project_id, "code_task.fenced_exit", "boss", "code_task_run",
                           run_id, {"detail": str(exc)[:200],
                                    "note": "duplicate execution stood down; owner continues"})
        except Exception:  # noqa: BLE001
            _log_caught(logger)
            pass
        return {"status": "superseded", "done": True, "reason": str(exc)}
    except CodeTaskCancelled as exc:
        return _honour_cancel(exc)
    except _PauseAtCheckpoint as exc:
        # PAUSED BY THE INFRA AGENT at a stage boundary (BOSSAPP-1157): not a failure. The job
        # goes back to the queue with its attempt, the run says paused_by='infra_agent', and
        # the next lease resumes from finalize_ctx.completed_stages once the hold lifts.
        from . import work_hold as _work_hold

        return _work_hold.hand_back_run(engine, jobs, run_id, project_id, fencing_token,
                                        stage=exc.stage)
    except Exception as exc:  # noqa: BLE001 — fail the run gracefully on any agent/model error
        # WHERE IT DIED, NOT ONLY WHAT IT SAID (crash_frames): crun_944194c4 failed with a bare
        # "I/O operation on closed file." and no traceback anywhere. The log gets the whole
        # (redacted) traceback; the run keeps its last frames — file, line, function, no values.
        _log_caught(logger, f"run {run_id} failed")
        try:
            from .crash_frames import record as _crash_record

            with _transaction(engine) as c:
                c.execute(sql("UPDATE code_task_runs SET state = COALESCE(state, '{}'::jsonb) || "
                              "jsonb_build_object('crash_frames', CAST(:f AS jsonb)) WHERE id = :id"),
                          {"f": json.dumps(_crash_record(exc)), "id": run_id})
        except Exception:  # noqa: BLE001 — the record must never mask the failure itself
            _log_caught(logger, "storing crash_frames")
        # A STAGE THAT DIED OF A STOP IS A STOP. Cancel now ends the build's processes at once
        # (owned_process.terminate_owner, from the API's stop watch), so the stage in flight
        # fails with "agent exited -15" — which must read as the cancel it is, not a failure.
        from . import owned_process as _owned
        if _owned.draining() and not _owned.was_cancelled(run_id):
            # A DEPLOY IS NOT A FAILURE (stability spec §4a.5). The API is draining: its
            # processes were ended on purpose. The job goes back to the queue without spending
            # an attempt and the run is marked interrupted_by_deploy, so the next API resumes
            # it instead of the operator finding a failed build they did not cause.
            from .drain import hand_back_interrupted
            handed = hand_back_interrupted(engine, jobs, run_id, project_id, fencing_token)
            if handed is not None:
                return handed
        if _owned.was_cancelled(run_id) or isinstance(exc, _owned.OwnerCancelled):
            return _honour_cancel(CodeTaskCancelled(f"stopped while running: {exc}"[:300]))
        # THE ENVIRONMENT IS NOT THE WORK (environment_blockers, BOSSAPP-1561): no internet, a
        # usage limit, a login that expired, a full disk. The build is never failed for it and
        # no partial PR carries the raw error: its job goes back with no attempt spent and it
        # resumes from its last completed stage the moment the blocker clears. A Claude org
        # spend cap keeps its own path (spend_cap_failover hops the run onto another engine).
        from . import environment_blockers as _env_blockers
        from .harness_failures import failure_of as _harness_verdict
        from .spend_cap_failover import is_claude_monthly_spend_limit as _spend_cap
        _blocker = _env_blockers.classify(exc, engine=build_engine,
                                          verdict=_harness_verdict(exc, run_id))
        _env_refused = None
        if _blocker is not None and not _spend_cap(str(exc)):
            _parked = _env_blockers.park_build(engine, jobs, run_id, project_id, fencing_token,
                                               _blocker, stage=_current_phase_name(engine, run_id))
            if _parked is not None:
                _finish_vms(success=False)
                return _parked
            # Waited too long, or not the environment after all: it fails, saying so.
            _env_refused = _env_blockers.refusal_of_build(run_id)
        _finish_vms(success=False)  # retain stage VMs for root-causing via the console
        # THE ENGINE COULD NOT RUN (harness_failures) — whatever exception carried the run here
        # (a stage may have swallowed the HarnessFailure and died of what followed), the verdict
        # is the harness's: "BOSS could not run <engine>: <message>; fix: <fix>.", needs_human,
        # Retry after the fix. No automatic retry (it meets the same engine), no failover.
        from .harness_failures import failure_of as _harness_failure_of
        harness = _harness_failure_of(exc, run_id)
        # A blank reason makes every retry blind — always record at least the exception type
        # and the substrate the run was on (that's the first question when root-causing).
        reason = (harness.sentence() if harness is not None
                  else (str(exc).strip() or f"{type(exc).__name__} with no message"))
        if _env_refused:
            reason = f"{_env_refused} ({reason})"
        reason = f"{reason} [substrate={execution_substrate}]"
        from .code_task_service import classify_pipeline_exception
        from .spend_cap_failover import apply_spend_cap_failover
        fclass, rcode = classify_pipeline_exception(
            reason, provider_error=getattr(exc, "provider_error", None)
        )
        if re.search(r"\b[a-z0-9_]+_(?:base_url|api_key)\s+is\s+not\s+configured\b", reason, re.I):
            fclass, rcode = "needs_human", "model_not_configured"
            reason = (
                "This model's endpoint or key is not configured for builds. "
                "Connect or update it in Setup › Models. "
                f"[substrate={execution_substrate}]"
            )
        if harness is not None:
            fclass, rcode = "needs_human", "harness_unavailable"
            try:
                with _transaction(engine) as c:
                    emit_event(c, project_id, "code_task.harness_failed", "boss",
                               "code_task_run", run_id,
                               {**harness.as_dict(), "phase": _current_phase_name(engine, run_id),
                                "retryable_after_fix": True})
            except Exception:  # noqa: BLE001 — the record must never mask the failure itself
                _log_caught(logger)
        if isinstance(exc, StackUnsupportedError):
            # A stack refusal is a decision about the design, not a platform fault: it must not
            # read as `infra`, which starts an automatic retry that is refused all over again.
            fclass, rcode = "needs_human", "stack_unsupported"
        # SHIP WHAT EXISTS, EVEN ON A FAILURE — same helper every other exit uses, so the
        # rule lives in exactly one place and cannot drift between paths again.
        # EXCEPT A GATE ONLY A PERSON CAN UNBLOCK: no gate could run on that code, so no PR
        # carries it. The work is kept for the retry once the toolchain is on.
        if isinstance(exc, StackUnsupportedError):
            _partial_pr = None
            _save_workspace(f"exit: {reason}")
        else:
            _partial_pr = _rescue_pr(reason)

        with _transaction(engine) as c:
            _release(budget, c, project_id, reservation_id, f"governed code task error: {reason}", run_id=run_id)
            if guest_vm_ids:
                _persist_sandbox_id(c, run_id, guest_vm_ids[-1])
            if _partial_pr:
                c.execute(sql("UPDATE code_task_runs SET pull_request_url=:u, updated_at=now() "
                              "WHERE id=:id AND pull_request_url IS NULL"),
                          {"u": _partial_pr, "id": run_id})
                reason = f"{reason} — partial work shipped as {_partial_pr}"
            # Claude org monthly spend limit: hop this SAME run onto a configured
            # alternate engine once. No invented pass, no Decision auto-apply.
            # If no alternate is configured, fall through to today's escalate path.
            failover = None if harness is not None else apply_spend_cap_failover(
                c,
                jobs=jobs,
                project_id=project_id,
                run_id=run_id,
                task_id=task_id,
                settings=settings,
                current_engine=build_engine,
                error=reason,
                spec=spec,
                finalize_ctx=fctx,
                state=run.get("state") if isinstance(run, dict) else None,
            )
            if failover:
                return failover
            # Model TPM/credits/budget exhaustion: escalate to a Decision so capacity
            # failures are visible in the inbox rather than silent DLQ churn (W2.5).
            # Not gated on an existing decision_id: a later capacity failure still
            # opens a card when the run already holds a plan-approval decision.
            decision_id = None
            if fclass == "needs_human" and rcode in {
                "model_rate_limit", "budget_exhausted",
            }:
                try:
                    decision_id = create_blocking_decision(
                        c, project_id, task_id,
                        (
                            "Model capacity exhausted (TPM / rate limit / credits / budget). "
                            "Code task stopped — raise limits, wait for quota reset, or "
                            "requeue after capacity is available."
                        ),
                        {
                            "action": "restore_model_capacity_or_raise_budget",
                            "run_id": run_id,
                            "reason_code": rcode,
                            "failure_class": fclass,
                            "failure_reason": reason[:500],
                        },
                        {},
                        "model_capacity_exhausted",
                    )
                    c.execute(
                        sql("UPDATE code_task_runs SET decision_id=:d, updated_at=now() "
                            "WHERE id=:id AND decision_id IS NULL"),
                        {"d": decision_id, "id": run_id},
                    )
                    emit_event(
                        c, project_id, "code_task.model_capacity_escalated", "boss",
                        "code_task_run", run_id,
                        {"decision_id": decision_id, "reason_code": rcode},
                    )
                except Exception:  # noqa: BLE001 — never mask the original failure
                    _log_caught(logger)
                    pass
            elif (
                not (run or {}).get("decision_id")
                and fclass == "needs_human"
                and rcode == "rules_forbidden"
            ):
                # A rules 403 is not retried. Only this path skips a second card
                # when the run already holds a decision.
                try:
                    decision_id = create_blocking_decision(
                        c, project_id, task_id,
                        (
                            "Egress or git refused this build with a rules 403 "
                            "(the allow-list or the installation). A rules 403 is not "
                            "a 5xx or a timeout, so this build is not retried. Allow "
                            "the repository, or point the build at one the rules will clone."
                        ),
                        {
                            "action": "allow_repository_or_change_clone_target",
                            "run_id": run_id,
                            "reason_code": rcode,
                            "failure_class": fclass,
                            "failure_reason": reason[:500],
                        },
                        {},
                        "rules_forbidden",
                    )
                    c.execute(
                        sql("UPDATE code_task_runs SET decision_id=:d, updated_at=now() "
                            "WHERE id=:id AND decision_id IS NULL"),
                        {"d": decision_id, "id": run_id},
                    )
                    emit_event(
                        c, project_id, "code_task.rules_forbidden_escalated", "boss",
                        "code_task_run", run_id,
                        {"decision_id": decision_id, "reason_code": rcode},
                    )
                except Exception:  # noqa: BLE001 — never mask the original failure
                    _log_caught(logger)
                    pass
            result = _fail(c, run_id, project_id, reason,
                           failure_class=fclass, reason_code=rcode)
            if decision_id:
                result = {**result, "decision_id": decision_id}
            # BOSSAPP-541: every failed run deterministically classifies its cause and proposes
            # a pre-check artifact linked to issue reporting (never self-modifying without approval).
            try:
                from . import precheck_proposals as _pp

                prop_rec = _pp.record_failure_proposal(
                    c,
                    settings,
                    project_id=project_id,
                    run_id=run_id,
                    error=reason,
                    run_kind="code_task",
                    engine=build_engine,
                    failure_class=fclass,
                    reason_code=rcode,
                    stage=_current_phase_name(engine, run_id),
                    harness_verdict=harness.as_dict() if harness is not None else None,
                    actor="boss",
                )
                if prop_rec.get("id"):
                    result = {
                        **result,
                        "precheck_proposal_id": prop_rec["id"],
                        "precheck_cause_class": (prop_rec.get("proposal") or {}).get("cause_class"),
                    }
            except Exception:  # noqa: BLE001 — never mask the original run failure
                _log_caught(logger)
        if fclass == "infra":
            # Committed first: the retry reads this run as failed, and the workflow step that
            # waits on it follows the successor (workflow_capability_runner._successor_attempt).
            result = _retry_after_infra_failure(engine, settings, jobs, run_id, project_id,
                                                fctx, result)
        return result
    finally:
        try:
            if identity_run is not None:
                # Run end, FIRST: its tokens, egress credential, "this build only" grant and GitHub
                # installation tokens all end with it — before anything below that could raise
                # (a teardown that fails must never leave the run's credentials alive).
                from .code_task_service import _identity_org

                identity_runs.finish_code_task_run(engine, identity_run[0], org_id=_identity_org(engine, project_id))
        finally:
            # Its stages end with it: a build that finished, failed or now waits on a person stops
            # showing its agents as working (agent_acts; never raises).
            from .agent_acts import settle_code_task

            settle_code_task(engine, run_id)
            # Request/worker threads are pooled — a stale run_id here would mis-attribute
            # the next job's (or run_research's) llm_calls rows.
            clear_llm_context()
            if command_container is not None:
                # A leaked container outlives the run that made it and nothing else reaps it.
                command_container.stop()
            try:
                if sandbox is not None:
                    sandbox.teardown()
            finally:
                if review_sandbox is not None:
                    review_sandbox.teardown()


def _deploy_manifests_in(root: Any) -> list[str]:
    """The boss.deploy.yaml files in the build's checkout; [] when it cannot be read."""
    try:
        from .app_deploy_manifest import manifests_in

        return manifests_in(root)
    except Exception:  # noqa: BLE001 — a record of the tree must never fail a build
        logger.warning("could not list the deploy manifests in %s", root, exc_info=True)
        return []


def repository_stack_verdict(path: Any):
    """The stack verdict of the code a repository already holds, or None when it holds none
    (a new app, where the brief decides). Unsupported or switched-off languages it USES refuse."""
    from pathlib import Path

    from . import stacks

    if not path or not Path(str(path)).is_dir():
        return None
    services = stacks.detect_services(Path(str(path)))
    if not services:
        return None
    unsupported = [s.language for s in services if not s.supported]
    off = [s.language for s in services if s.supported and not stacks.language_ready(s.language)]
    return stacks.verdict(unsupported, off, where="This repository")
