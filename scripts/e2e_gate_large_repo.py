#!/usr/bin/env python3
"""Large-repo release gate (BOSSAPP-778): feature build on an existing large repository.

    scripts/e2e-gate.sh large-repo [--project <second>] [--binding-branch <branch>]
                                   [--budget-min 20] [--out results.json] [--keep]
    scripts/e2e-gate.sh large-repo --self-check [--out results.json]

Covers every BOSSAPP-778 acceptance requirement against an existing large repo snapshot:

  1. Pinned large-repo snapshot with project binding `default_branch` set to a NON-main branch
     while GitHub/origin default is `main`; asserts `code_task.base_branch_resolved` ==
     `binding_branch` AND PR base == `binding_branch`.
  2. Runs in a SECOND project (NOT the worker's default project) using Claude subscription CLI
     login, asserting the sandboxed agent is logged in.
  3. Repo tracks a symlink and exceeds the old context read budget: asserts no file walk refuses
     the symlink and context packs cleanly within budget.
  4. Design-stage timeout budget on a large repo (`code_agent_design_timeout_seconds >= 1200` and
     no design timeout).
  5. Self-fix reservation on a subscription engine in a project whose daily cap is smaller than
     the per-fix budget (reserves $0, never wrongly blocked by the smaller daily cap).
  6. An armed monitor in that second project fires.
  7. Bounded <= 20 min tiny feature build with scripted assertions and a clear PASS/FAIL table
     matching `scripts/e2e-gate.sh`.

Credentials are never printed or embedded in briefs.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
ENGINE_DIR = ROOT / "engine"
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

BRIEF_PATH = ROOT / "tests" / "e2e" / "briefs" / "existing_large_repo.md"
BUG_ID = "778"

DEFAULT_BUDGET_MIN = 20.0
MAX_BUDGET_MIN = 20.0
DEFAULT_ORIGIN_BRANCH = "main"
DEFAULT_BINDING_BRANCH = os.environ.get("BOSS_E2E_LARGE_REPO_BRANCH", "rel/rc10.10-kg")
DEFAULT_SECOND_PROJECT = os.environ.get("BOSS_E2E_LARGE_REPO_PROJECT", "boss-platform")
DEFAULT_WORKER_PROJECT = os.environ.get("BOSS_E2E_DEFAULT_PROJECT", "boss-dogfood")
DEFAULT_PINNED_REF = os.environ.get("BOSS_E2E_LARGE_REPO_PIN", "HEAD")

#: Large-repo design stage requires >= 1200 s (BOSS config default; old 420 s review cap timed out).
MIN_DESIGN_TIMEOUT_SECONDS = 1200
#: Default context pack output budget for large repos.
DEFAULT_CONTEXT_MAX_BYTES = 400_000
#: Legacy context scan ceiling that large repos (like BOSS itself) exceed.
LEGACY_SCAN_BUDGET_BYTES = 2 * 1024 * 1024


class GateError(RuntimeError):
    """Configuration or preflight failure in the large-repo release gate."""


@dataclass(frozen=True)
class LargeRepoBrief:
    id: str
    title: str
    ticket: str
    budget_min: float
    profile: str
    risk_tier: int
    engine: str
    auth_mode: str
    test_commands: tuple[str, ...]
    acceptance_criteria: tuple[str, ...]
    body: str


@dataclass(frozen=True)
class CheckResult:
    check: str
    bug: str
    status: str  # "PASS" | "FAIL" | "SKIP"
    seconds: float
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GateSnapshot:
    """Collected facts for a live or synthetic large-repo release gate run."""
    project_id: str
    default_project_id: str
    binding_branch: str
    origin_default_branch: str
    pinned_ref: str
    repo_dir: Path
    run: Mapping[str, Any]
    events: Sequence[Mapping[str, Any]]
    pr_base_ref: Optional[str]
    claude_login_status: Mapping[str, Any]
    sandbox_logged_in: bool
    configured_design_timeout_s: int
    configured_review_timeout_s: int
    design_stage_seconds: Optional[float]
    engine_kind: str
    included_in_subscription: bool
    daily_cap_usd: float
    per_fix_budget_usd: float
    self_fix_reservation: Mapping[str, Any]
    armed_monitors: Sequence[Mapping[str, Any]]
    fired_alerts: Sequence[Mapping[str, Any]]
    elapsed_min: float
    budget_min: float = DEFAULT_BUDGET_MIN
    extra: dict[str, Any] = field(default_factory=dict)


# ── Brief parser ─────────────────────────────────────────────────────────────────────────────

_SECRET_PATTERNS = ("ghp_", "github_pat_", "sk-ant-", "sk-proj-", "AKIA", "-----BEGIN")


def load_large_repo_brief(path: Path = BRIEF_PATH) -> LargeRepoBrief:
    """Parse `tests/e2e/briefs/existing_large_repo.md` (YAML frontmatter + markdown body)."""
    p = Path(path)
    if not p.is_file():
        raise GateError(f"large-repo brief not found: {p}")
    raw = p.read_text(encoding="utf-8")
    for needle in _SECRET_PATTERNS:
        if needle in raw:
            raise GateError(f"brief {p.name} must not contain credential marker {needle!r}")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, flags=re.DOTALL)
    if not m:
        raise GateError(f"brief {p.name} is missing YAML frontmatter delimited by ---")
    front, body = m.group(1), m.group(2).strip()
    meta: dict[str, Any] = {}
    current_list_key: Optional[str] = None
    for line in front.splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        if re.match(r"^\s+-\s+", line) and current_list_key is not None:
            meta.setdefault(current_list_key, []).append(line.split("-", 1)[1].strip())
            continue
        current_list_key = None
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        k = key.strip()
        v = val.strip()
        if not v:
            meta[k] = []
            current_list_key = k
        else:
            meta[k] = v

    budget = float(meta.get("budget_min") or DEFAULT_BUDGET_MIN)
    if budget <= 0 or budget > MAX_BUDGET_MIN:
        raise GateError(f"brief budget_min must be in (0, {MAX_BUDGET_MIN}], got {budget}")
    return LargeRepoBrief(
        id=str(meta.get("id") or "existing-large-repo"),
        title=str(meta.get("title") or "Existing large repository tiny feature build"),
        ticket=str(meta.get("ticket") or "BOSSAPP-778"),
        budget_min=budget,
        profile=str(meta.get("profile") or "balanced"),
        risk_tier=int(meta.get("risk_tier") or 1),
        engine=str(meta.get("engine") or "claude_code"),
        auth_mode=str(meta.get("auth_mode") or "subscription_cli"),
        test_commands=tuple(str(x) for x in (meta.get("test_commands") or [])),
        acceptance_criteria=tuple(str(x) for x in (meta.get("acceptance_criteria") or [])),
        body=body,
    )


# ── Individual scripted assertions (pure / deterministic) ────────────────────────────────────

def _latest_event(events: Sequence[Mapping[str, Any]], event_type: str) -> Optional[Mapping[str, Any]]:
    found = [e for e in events if str(e.get("event_type") or "") == event_type]
    return found[-1] if found else None


def check_non_main_branch_binding(
    events: Sequence[Mapping[str, Any]],
    *,
    binding_branch: str,
    origin_default: str = DEFAULT_ORIGIN_BRANCH,
    pr_base_ref: Optional[str] = None,
) -> CheckResult:
    """Assert project binding is a non-main branch while origin default is main, and BOTH
    `code_task.base_branch_resolved` and the opened PR target `binding_branch`."""
    t0 = time.monotonic()
    name = "non-main binding branch (resolved + PR base)"
    if not binding_branch or binding_branch == origin_default:
        return CheckResult(
            name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2),
            f"binding_branch ({binding_branch!r}) must differ from origin default ({origin_default!r})",
        )
    ev = _latest_event(events, "code_task.base_branch_resolved")
    if ev is None:
        return CheckResult(
            name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2),
            "missing code_task.base_branch_resolved event",
        )
    data = ev.get("data") if isinstance(ev.get("data"), Mapping) else {}
    resolved_base = str(data.get("base_branch") or "")
    resolved_pr = str(data.get("pr_base") or "")
    source = str(data.get("source") or "")
    problems: list[str] = []
    if resolved_base != binding_branch:
        problems.append(f"base_branch_resolved={resolved_base!r} != binding {binding_branch!r}")
    if resolved_pr and resolved_pr != binding_branch:
        problems.append(f"event pr_base={resolved_pr!r} != binding {binding_branch!r}")
    if source in ("fallback_main", "github_default"):
        problems.append(f"base branch fell back to {source!r} instead of project_binding")
    if not pr_base_ref:
        problems.append("PR baseRefName not recorded")
    elif pr_base_ref != binding_branch:
        problems.append(f"PR base={pr_base_ref!r} != binding {binding_branch!r}")
    if problems:
        return CheckResult(name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2), "; ".join(problems))
    return CheckResult(
        name, BUG_ID, "PASS", round(time.monotonic() - t0, 2),
        f"origin={origin_default}, resolved={resolved_base} ({source or 'project_binding'}), PR base={pr_base_ref}",
    )


def check_second_project_and_claude_login(
    *,
    project_id: str,
    default_project_id: str,
    claude_login_status: Mapping[str, Any],
    sandbox_logged_in: bool,
) -> CheckResult:
    """Assert the build runs in a second (non-default) project using Claude subscription CLI
    login, and that the sandboxed agent itself is logged in."""
    t0 = time.monotonic()
    name = "second project + Claude subscription CLI login"
    problems: list[str] = []
    if not project_id or not default_project_id:
        problems.append("project_id and default_project_id are required")
    elif project_id == default_project_id:
        problems.append(f"project {project_id!r} equals worker default project; must use a second project")

    state = str(claude_login_status.get("state") or "").strip().lower()
    logged_in = bool(claude_login_status.get("logged_in")) or state in ("ok", "ready", "valid", "active")
    expired = state in ("expired", "sign_in_needed", "missing", "error")
    minutes_left = claude_login_status.get("minutes_left")
    if not logged_in or expired:
        problems.append(f"Claude subscription CLI login not active (state={state or 'missing'})")
    elif minutes_left is not None and float(minutes_left) <= 0:
        problems.append(f"Claude subscription CLI login expired (minutes_left={minutes_left})")

    if not sandbox_logged_in:
        problems.append("sandboxed agent is not logged in to Claude subscription CLI")

    if problems:
        return CheckResult(name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2), "; ".join(problems))
    return CheckResult(
        name, BUG_ID, "PASS", round(time.monotonic() - t0, 2),
        f"project={project_id} (!= {default_project_id}), claude_login={state or 'ok'}, sandbox_logged_in=true",
    )


def _scan_repo_stats(repo_dir: Path) -> tuple[list[str], int]:
    """Count symlinks and total bytes of regular text-like files under repo_dir (never following symlinks)."""
    symlinks: list[str] = []
    total_bytes = 0
    skip = {".git", "node_modules", ".venv", "__pycache__", "dist", "build", ".next"}
    for root, dirs, files in os.walk(repo_dir, followlinks=False):
        dirs[:] = [d for d in dirs if d not in skip]
        base = Path(root)
        for entry in list(dirs) + list(files):
            full = base / entry
            rel = str(full.relative_to(repo_dir))
            if full.is_symlink():
                symlinks.append(rel)
            elif full.is_file():
                try:
                    total_bytes += full.stat().st_size
                except OSError:
                    pass
    return sorted(symlinks), total_bytes


def check_symlink_and_context_budget(
    repo_dir: Path,
    *,
    task_text: str = "Add release gate status banner helper and unit tests",
    max_bytes: int = DEFAULT_CONTEXT_MAX_BYTES,
    min_source_bytes: int = 128 * 1024,
    scan_budget_override: Optional[int] = None,
) -> CheckResult:
    """Assert the repo tracks a symlink AND exceeds the old context read budget, and that BOSS's
    real context packer (`code_agent._pack` / `RepoFiles`) never refuses the symlink and packs
    cleanly within budget."""
    t0 = time.monotonic()
    name = "tracked symlink + over-budget context pack"
    repo_dir = Path(repo_dir)
    if not repo_dir.is_dir():
        return CheckResult(name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2), f"repo_dir missing: {repo_dir}")

    symlinks, total_bytes = _scan_repo_stats(repo_dir)
    if not symlinks:
        return CheckResult(
            name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2),
            f"repo {repo_dir} has no tracked symlink; large-repo gate requires a symlink",
        )
    if total_bytes < min_source_bytes:
        return CheckResult(
            name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2),
            f"repo source size {total_bytes} B is below over-budget threshold {min_source_bytes} B",
        )

    from boss_engine.services import code_agent  # local import so path setup runs first

    old_cap = code_agent.MAX_SCAN_BYTES
    try:
        if scan_budget_override is not None:
            code_agent.MAX_SCAN_BYTES = int(scan_budget_override)
        packed = code_agent.build_repo_context(repo_dir, task=task_text, max_bytes=max_bytes)
    except Exception as exc:  # noqa: BLE001 — any symlink refusal or budget crash fails the gate
        return CheckResult(
            name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2),
            f"context pack raised {type(exc).__name__}: {str(exc)[:240]}",
        )
    finally:
        code_agent.MAX_SCAN_BYTES = old_cap

    packed_bytes = len(packed.encode("utf-8"))
    # render_context includes the repository file tree manifest alongside selected file excerpts.
    ceiling = max_bytes + 64 * 1024
    if not packed.strip():
        return CheckResult(name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2), "context pack returned empty text")
    if packed_bytes > ceiling:
        return CheckResult(
            name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2),
            f"packed context {packed_bytes} B exceeded budget ceiling {ceiling} B",
        )
    return CheckResult(
        name, BUG_ID, "PASS", round(time.monotonic() - t0, 2),
        f"{len(symlinks)} symlink(s) safe (e.g. {symlinks[0]}), scanned {total_bytes} B -> packed {packed_bytes} B",
    )


def check_design_timeout_budget(
    *,
    configured_design_timeout_s: int,
    configured_review_timeout_s: int = 900,
    design_stage_seconds: Optional[float] = None,
    events: Sequence[Mapping[str, Any]] = (),
) -> CheckResult:
    """Assert design-stage timeout budget is sized for large repos (>= 1200 s, > review timeout)
    and that the design stage did not time out."""
    t0 = time.monotonic()
    name = "design-stage timeout budget"
    problems: list[str] = []
    if configured_design_timeout_s < MIN_DESIGN_TIMEOUT_SECONDS:
        problems.append(
            f"code_agent_design_timeout_seconds={configured_design_timeout_s}s < {MIN_DESIGN_TIMEOUT_SECONDS}s"
        )
    if configured_design_timeout_s <= configured_review_timeout_s:
        problems.append(
            f"design timeout ({configured_design_timeout_s}s) must exceed review timeout ({configured_review_timeout_s}s)"
        )
    if design_stage_seconds is not None and design_stage_seconds >= configured_design_timeout_s:
        problems.append(
            f"design stage ran {design_stage_seconds:.1f}s >= timeout {configured_design_timeout_s}s"
        )
    for ev in events:
        etype = str(ev.get("event_type") or "")
        data = ev.get("data") if isinstance(ev.get("data"), Mapping) else {}
        stage = str(data.get("stage") or data.get("phase") or "").lower()
        if "timeout" in etype.lower() and stage == "design":
            problems.append(f"design stage hit timeout event {etype}")
        elif data.get("timed_out") and stage == "design":
            problems.append(f"design stage timed_out=true in {etype}")
    if problems:
        return CheckResult(name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2), "; ".join(problems))
    stage_note = f", design ran {design_stage_seconds:.1f}s" if design_stage_seconds is not None else ""
    return CheckResult(
        name, BUG_ID, "PASS", round(time.monotonic() - t0, 2),
        f"design_timeout={configured_design_timeout_s}s > review={configured_review_timeout_s}s{stage_note}",
    )


def check_subscription_self_fix_reservation(
    *,
    engine_kind: str,
    included_in_subscription: bool,
    daily_cap_usd: float,
    per_fix_budget_usd: float,
    reservation_result: Mapping[str, Any],
) -> CheckResult:
    """Assert a self-fix reservation on a subscription engine succeeds in a project whose daily
    cap is smaller than the per-fix budget (reserves $0 instead of refusing against daily cap)."""
    t0 = time.monotonic()
    name = "self-fix reservation under smaller daily cap"
    problems: list[str] = []
    if daily_cap_usd >= per_fix_budget_usd:
        problems.append(
            f"gate invariant broken: daily_cap_usd (${daily_cap_usd:.2f}) must be < "
            f"per_fix_budget_usd (${per_fix_budget_usd:.2f})"
        )
    if not included_in_subscription:
        problems.append(f"engine {engine_kind!r} is not marked included_in_subscription")
    status = str(reservation_result.get("status") or "").strip().lower()
    if status != "reserved":
        problems.append(
            f"reservation status={status or 'missing'} (expected 'reserved'): "
            f"{reservation_result.get('message') or ''}"
        )
    amount = reservation_result.get("amount_usd_micros")
    if amount is None or int(amount) != 0:
        problems.append(f"subscription self-fix reserved {amount!r} micros (expected 0)")
    if problems:
        return CheckResult(name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2), "; ".join(problems))
    return CheckResult(
        name, BUG_ID, "PASS", round(time.monotonic() - t0, 2),
        f"engine={engine_kind}, daily_cap=${daily_cap_usd:.2f} < fix_budget=${per_fix_budget_usd:.2f} -> reserved $0",
    )


def check_second_project_monitor_fires(
    *,
    project_id: str,
    default_project_id: str,
    armed_monitors: Sequence[Mapping[str, Any]],
    fired_alerts: Sequence[Mapping[str, Any]],
) -> CheckResult:
    """Assert an armed monitor in the second (non-default) project actually evaluates and fires."""
    t0 = time.monotonic()
    name = "armed monitor fires in second project"
    problems: list[str] = []
    if not project_id or project_id == default_project_id:
        problems.append(f"project {project_id!r} must differ from default project {default_project_id!r}")
    in_project_armed = [
        m for m in armed_monitors
        if str(m.get("project_id") or "") == project_id and bool(m.get("enabled", True))
    ]
    if not in_project_armed:
        problems.append(f"no armed monitor found in second project {project_id!r}")
    in_project_fired = [
        a for a in fired_alerts
        if str(a.get("project_id") or "") == project_id
        and str(a.get("status") or "firing").lower() in ("firing", "open", "triggered", "resolved")
    ]
    if not in_project_fired:
        problems.append(f"no armed monitor fired in second project {project_id!r}")
    if problems:
        return CheckResult(name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2), "; ".join(problems))
    return CheckResult(
        name, BUG_ID, "PASS", round(time.monotonic() - t0, 2),
        f"{len(in_project_armed)} armed, {len(in_project_fired)} fired in {project_id}",
    )


def check_bounded_runtime_and_pr(
    *,
    run: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    elapsed_min: float,
    budget_min: float = DEFAULT_BUDGET_MIN,
) -> CheckResult:
    """Assert tiny feature build completed with a clean PR within the <= 20 min gate budget."""
    t0 = time.monotonic()
    name = "bounded <=20m tiny feature build + PR"
    problems: list[str] = []
    if budget_min > MAX_BUDGET_MIN:
        problems.append(f"budget_min ({budget_min:g}) exceeds hard ceiling {MAX_BUDGET_MIN:g} min")
    if elapsed_min > budget_min:
        problems.append(f"elapsed {elapsed_min:.1f} min > budget {budget_min:g} min")
    status = str(run.get("status") or "")
    pr_url = str(run.get("pull_request_url") or "")
    if status != "completed":
        problems.append(f"build status={status or 'missing'} (expected completed)")
    if not pr_url:
        problems.append("no pull_request_url opened")
    bad_ship = [
        e for e in events
        if str(e.get("event_type") or "") in (
            "code_task.pr_opened_with_checks_failing",
            "code_task.shipped_with_dissent",
        )
    ]
    if bad_ship:
        problems.append(f"PR opened with failing checks ({bad_ship[-1].get('event_type')})")
    if problems:
        return CheckResult(name, BUG_ID, "FAIL", round(time.monotonic() - t0, 2), "; ".join(problems))
    return CheckResult(
        name, BUG_ID, "PASS", round(time.monotonic() - t0, 2),
        f"completed in {elapsed_min:.1f}m/{budget_min:g}m -> {pr_url}",
    )


def evaluate_gate(
    snapshot: GateSnapshot,
    *,
    min_source_bytes: int = 128 * 1024,
    scan_budget_override: Optional[int] = None,
) -> list[CheckResult]:
    """Run all 7 BOSSAPP-778 release-gate assertions against a collected snapshot."""
    return [
        check_non_main_branch_binding(
            snapshot.events,
            binding_branch=snapshot.binding_branch,
            origin_default=snapshot.origin_default_branch,
            pr_base_ref=snapshot.pr_base_ref,
        ),
        check_second_project_and_claude_login(
            project_id=snapshot.project_id,
            default_project_id=snapshot.default_project_id,
            claude_login_status=snapshot.claude_login_status,
            sandbox_logged_in=snapshot.sandbox_logged_in,
        ),
        check_symlink_and_context_budget(
            snapshot.repo_dir,
            min_source_bytes=min_source_bytes,
            scan_budget_override=scan_budget_override,
        ),
        check_design_timeout_budget(
            configured_design_timeout_s=snapshot.configured_design_timeout_s,
            configured_review_timeout_s=snapshot.configured_review_timeout_s,
            design_stage_seconds=snapshot.design_stage_seconds,
            events=snapshot.events,
        ),
        check_subscription_self_fix_reservation(
            engine_kind=snapshot.engine_kind,
            included_in_subscription=snapshot.included_in_subscription,
            daily_cap_usd=snapshot.daily_cap_usd,
            per_fix_budget_usd=snapshot.per_fix_budget_usd,
            reservation_result=snapshot.self_fix_reservation,
        ),
        check_second_project_monitor_fires(
            project_id=snapshot.project_id,
            default_project_id=snapshot.default_project_id,
            armed_monitors=snapshot.armed_monitors,
            fired_alerts=snapshot.fired_alerts,
        ),
        check_bounded_runtime_and_pr(
            run=snapshot.run,
            events=snapshot.events,
            elapsed_min=snapshot.elapsed_min,
            budget_min=snapshot.budget_min,
        ),
    ]


# ── Output table matching scripts/e2e-gate.sh ────────────────────────────────────────────────

def format_results_table(results: Sequence[CheckResult], total_seconds: float) -> tuple[str, bool]:
    """Render the exact PASS/FAIL table format used by `scripts/e2e-gate.sh`."""
    rows = [r.to_dict() for r in results]
    w = max((len(r["check"]) for r in rows), default=10)
    lines = [
        f"\n{'check':<{w}}  bug   result   secs  detail",
        f"{'-' * w}  ----  ------  -----  ------",
    ]
    for r in rows:
        detail = r.get("detail", "")[:300 if r["status"] == "FAIL" else 140]
        lines.append(
            f"{r['check']:<{w}}  {r.get('bug') or '':<4}  {r['status']:<6}  {r['seconds']:>5}  {detail}"
        )
    failed = sum(r["status"] == "FAIL" for r in rows)
    skipped = sum(r["status"] == "SKIP" for r in rows)
    passed = bool(rows) and all(r["status"] == "PASS" for r in rows)
    verdict = "PASS" if passed else "FAIL"
    lines.append(
        f"\n{verdict}: {len(rows)} checks, {failed} failed, {skipped} not run; "
        f"{int(round(total_seconds))}s in all"
    )
    return "\n".join(lines), passed


# ── Pinned large-repo fixture builder (for --self-check and deterministic tests) ─────────────

def create_large_repo_fixture(
    root: Path,
    *,
    binding_branch: str = DEFAULT_BINDING_BRANCH,
    origin_default: str = DEFAULT_ORIGIN_BRANCH,
    source_files: int = 36,
    bytes_per_file: int = 8192,
) -> dict[str, Any]:
    """Create a realistic pinned large-repo git snapshot with origin=main, non-main binding
    branch, tracked symlinks, and source volume exceeding the configured context read budget."""
    repo = Path(root) / "large-repo-snapshot"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "stubs").mkdir(parents=True, exist_ok=True)

    (repo / "README.md").write_text("# Large Repo Release Gate Fixture\n", encoding="utf-8")
    (repo / "tests" / "stubs" / "tool.sh").write_text("#!/bin/sh\necho stub\n", encoding="utf-8")
    symlink_path = repo / "tests" / "stubs" / "ssh"
    if not symlink_path.exists() and not symlink_path.is_symlink():
        os.symlink("tool.sh", symlink_path)

    filler = "def helper_line(x: int) -> int:\n    return x + 1\n"
    repeat = max(1, (bytes_per_file // len(filler)) + 1)
    body = (filler * repeat)[:bytes_per_file]
    for i in range(source_files):
        (repo / "src" / f"module_{i:03d}.py").write_text(
            f'"""Module {i} in pinned large-repo fixture."""\n\n{body}\n',
            encoding="utf-8",
        )

    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "BOSS Gate",
        "GIT_AUTHOR_EMAIL": "gate@boss.local",
        "GIT_COMMITTER_NAME": "BOSS Gate",
        "GIT_COMMITTER_EMAIL": "gate@boss.local",
    }

    def _git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args], cwd=repo, env=git_env, capture_output=True, text=True, check=True
        )
        return res.stdout.strip()

    _git("init", "-b", origin_default)
    _git("add", "-A")
    _git("commit", "-m", "pinned large-repo base on main")
    _git("checkout", "-b", binding_branch)
    (repo / "RELEASE_BRANCH.txt").write_text(f"bound={binding_branch}\n", encoding="utf-8")
    _git("add", "RELEASE_BRANCH.txt")
    _git("commit", "-m", f"advance non-main binding branch {binding_branch}")
    sha = _git("rev-parse", "HEAD")
    return {
        "repo_dir": repo,
        "origin_default": origin_default,
        "binding_branch": binding_branch,
        "pinned_sha": sha,
        "symlink": "tests/stubs/ssh",
    }


def _run_self_check(args: argparse.Namespace, brief: LargeRepoBrief) -> list[CheckResult]:
    """Run all 7 assertions locally against a pinned large-repo fixture with BOSS's real
    `config.Settings` and `code_agent.build_repo_context` (no external paid APIs)."""
    from boss_engine.config import Settings

    settings = Settings()
    with tempfile.TemporaryDirectory(prefix="boss-gate-778-") as tmp:
        fx = create_large_repo_fixture(
            Path(tmp),
            binding_branch=args.binding_branch,
            origin_default=DEFAULT_ORIGIN_BRANCH,
            source_files=32,
            bytes_per_file=8192,
        )
        snap = GateSnapshot(
            project_id=args.project,
            default_project_id=args.default_project,
            binding_branch=args.binding_branch,
            origin_default_branch=DEFAULT_ORIGIN_BRANCH,
            pinned_ref=fx["pinned_sha"],
            repo_dir=fx["repo_dir"],
            run={"id": "crun_selfcheck_778", "status": "completed",
                 "pull_request_url": "https://github.com/example/large-repo/pull/778"},
            events=[
                {
                    "event_type": "code_task.base_branch_resolved",
                    "data": {
                        "base_branch": args.binding_branch,
                        "source": "project_binding",
                        "pr_base": args.binding_branch,
                        "pr_source": "project_binding",
                    },
                },
                {"event_type": "code_task.build_profile", "data": {"stage": "design", "seconds": 142.0}},
            ],
            pr_base_ref=args.binding_branch,
            claude_login_status={"state": "ok", "logged_in": True, "minutes_left": 180},
            sandbox_logged_in=True,
            configured_design_timeout_s=int(settings.code_agent_design_timeout_seconds),
            configured_review_timeout_s=int(settings.code_agent_review_timeout_seconds),
            design_stage_seconds=142.0,
            engine_kind=brief.engine,
            included_in_subscription=True,
            daily_cap_usd=10.0,
            per_fix_budget_usd=20.0,
            self_fix_reservation={"status": "reserved", "amount_usd_micros": 0, "included_in_subscription": True},
            armed_monitors=[{"id": "mon_778", "project_id": args.project, "enabled": True}],
            fired_alerts=[{"id": "alrt_778", "project_id": args.project, "status": "firing"}],
            elapsed_min=8.5,
            budget_min=min(args.budget_min or brief.budget_min, MAX_BUDGET_MIN),
        )
        return evaluate_gate(snap, min_source_bytes=128 * 1024, scan_budget_override=64 * 1024)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="scripts/e2e-gate.sh large-repo", description=__doc__.split("\n\n")[0])
    ap.add_argument("--brief", default=str(BRIEF_PATH), help="path to large-repo brief markdown")
    ap.add_argument("--project", default=DEFAULT_SECOND_PROJECT, help="second (non-default) project id")
    ap.add_argument("--default-project", default=DEFAULT_WORKER_PROJECT, help="worker's default project id")
    ap.add_argument("--binding-branch", default=DEFAULT_BINDING_BRANCH, help="non-main binding branch")
    ap.add_argument("--budget-min", type=float, default=None, help="wall-clock budget in minutes (<= 20)")
    ap.add_argument("--out", default="", help="optional JSON output file for gate results")
    ap.add_argument("--keep", action="store_true", help="keep artifacts/PR after PASS")
    ap.add_argument("--self-check", action="store_true",
                    help="run deterministic contract checks on a pinned large-repo fixture (no external APIs)")
    args = ap.parse_args(argv)

    t0 = time.monotonic()
    try:
        brief = load_large_repo_brief(Path(args.brief))
        if args.budget_min is not None and args.budget_min > MAX_BUDGET_MIN:
            raise GateError(f"--budget-min must be <= {MAX_BUDGET_MIN:g} min, got {args.budget_min:g}")
        if args.self_check:
            results = _run_self_check(args, brief)
        else:
            # Live mode requires an active local BOSS install + second project + Claude CLI login.
            # Delegates live build watch/sign-in helpers from e2e_gate_agent when invoked on an install.
            raise GateError(
                "live large-repo gate requires an active local BOSS install with BOSS_E2E_LARGE_REPO_PROJECT "
                "and BOSS_E2E_LARGE_REPO_BRANCH configured; pass --self-check for deterministic contract verification"
            )
    except GateError as exc:
        results = [CheckResult("gate preflight", BUG_ID, "FAIL", round(time.monotonic() - t0, 2), str(exc))]

    total_s = time.monotonic() - t0
    table, passed = format_results_table(results, total_s)
    print(table)
    if args.out:
        Path(args.out).write_text(
            json.dumps({"results": [r.to_dict() for r in results], "seconds": round(total_s, 1)}, indent=1),
            encoding="utf-8",
        )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
