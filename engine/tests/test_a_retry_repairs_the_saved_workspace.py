"""A retry repairs the failed attempt's code; it never rebuilds the whole app.

A template build whose gates fail pushes nothing (the template hold), so its sandbox was thrown
away and every retry re-ran write_tests and implement from nothing — HelpDesk build 7: ~2 hours
and ~$30 a retry, for 7 failing e2e tests. Now every failing exit after implement saves the
changed files on the run (locally, never pushed), and a retry in the lineage seeds its sandbox
from them, skips the authoring stages and starts at the repair, told what failed.
"""
from __future__ import annotations

import ast
import inspect
import textwrap

from boss_engine.services import governed_code_task_service as gov

SOURCE = textwrap.dedent(inspect.getsource(gov._run_governed_code_task))  # noqa: SLF001


def _closure(name: str) -> str:
    start = SOURCE.index(f"    def {name}(")
    end = SOURCE.find("\n    def ", start + 10)
    return SOURCE[start:end if end > 0 else start + 3000]


# --- what is kept ---------------------------------------------------------------------------------

def test_dependencies_git_and_build_output_are_not_the_work():
    for kept in ("helpdesk-ai/src/App.tsx", "helpdesk-ai/e2e/login.spec.ts", ".gitignore",
                 "helpdesk-ai/package-lock.json"):
        assert gov.workspace_keepable(kept), kept
    for dropped in ("node_modules/x/index.js", "app/node_modules/a.js", ".git/config",
                    "helpdesk-ai/dist/index.js", "web/.next/x", "helpdesk-ai/test-results/.last-run.json",
                    "playwright-report/index.html", "pkg/__pycache__/m.pyc", ""):
        assert not gov.workspace_keepable(dropped), dropped


def test_the_saved_workspace_wins_and_a_preserved_gate_diff_is_the_fallback():
    saved = {"finalize_ctx": {
        "saved_workspace": {"files": [{"path": "a.ts", "content": "new"},
                                      {"path": "node_modules/x.js", "content": "dep"}]},
        "pending_diff": [{"path": "a.ts", "content": "old"}]}}
    assert gov.saved_workspace_files(saved) == [{"path": "a.ts", "content": "new"}]
    blocked = {"finalize_ctx": {"pending_diff": [{"path": "b.ts", "content": "x"}]}}
    assert gov.saved_workspace_files(blocked) == [{"path": "b.ts", "content": "x"}]
    assert gov.saved_workspace_files({"finalize_ctx": {"pending_diff": []}}) == []
    assert gov.saved_workspace_files(None) == []


def test_seeding_writes_the_files_and_never_outside_the_sandbox(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    n = gov.seed_workspace(root, [
        {"path": "helpdesk-ai/src/App.tsx", "content": "export {}"},
        {"path": "../escaped.txt", "content": "no"},
        {"path": "/etc/passwd-copy", "content": "no"},
    ])
    assert n == 1
    assert (root / "helpdesk-ai/src/App.tsx").read_text() == "export {}"
    assert not (tmp_path / "escaped.txt").exists()


# --- saved on failure, never pushed ---------------------------------------------------------------

def test_every_exit_saves_the_workspace_before_anything_else():
    rescue = _closure("_rescue_pr")
    assert rescue.index("_save_workspace(") < rescue.index('_push_held("partial_pr")'), \
        "a held template build must still keep its work locally"
    assert '_save_workspace("cancelled")' in _closure("_honour_cancel")


def test_the_repair_hand_off_saves_before_starting_the_child():
    at = SOURCE.index('_save_workspace("repair_handoff")')
    assert at < SOURCE.index("nxt = retry_code_task(", at)


def test_saving_is_local_only_and_keeps_no_secret():
    save = _closure("_save_workspace")
    tree = ast.parse(textwrap.dedent(save))
    calls = {n.func.attr for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert not calls & {"upsert_file", "ensure_branch", "propose_pull_request",
                        "create_pull_request"}, "saving the workspace must never push"
    assert '"saved_workspace"' in save and "_put_build_files(" in save   # build_files.put (BOSSAPP-1522)
    # A failed secret gate keeps the tree with each flagged value redacted, never the secret
    # (and never nothing: test_a_retry_builds_onto_the_kept_work).
    assert '.get("no_committed_secrets") is False' in save and "without_secrets(" in save
    assert "if not _impl_ran[0]" in save, "nothing is saved before implement ran"


# --- a retry seeds, skips the authoring stages, and starts at the repair -------------------------

def test_a_seeded_retry_skips_design_write_tests_and_the_first_implement():
    seed = SOURCE[SOURCE.index('_seed_from = str(fctx.get("seed_workspace_from")'):]
    seed = seed[:seed.index("# BUILD SERVICES")]
    assert "seed_workspace(root, _seed_files)" in seed
    assert "layered_workspace_files(_load, _load(_seed_from))" in seed
    assert "code_task.workspace_seed_missing" in seed, "a missing workspace says so"
    # Seeded after the verify manifest is pinned, never before.
    assert SOURCE.index("_pinned_manifest = verification_target.pin_verify_manifest(root)") \
        < SOURCE.index("seed_workspace(root, _seed_files)")
    assert "do_design = risk_tier >= 2 and not is_web_app and not _seeded" in SOURCE
    skip = SOURCE[SOURCE.index("if do_separate_tests and _seeded:"):]
    assert "do_separate_tests = False" in skip[:400]
    # The seeded tests exist before the pre-existing snapshot is taken, so the existing-tests
    # floor keeps the implementer off the QA suite.
    assert SOURCE.index("seed_workspace(root, _seed_files)") < SOURCE.index(
        "preexisting_tests = sorted(")
    # A retry's first implement pass is the repair (cross-run), fed the iteration feedback.
    assert "_cross_run_repair = _is_repair and attempt == 0" in SOURCE
    assert 'instructions.split("=== ITERATION FEEDBACK", 1)[-1]' in SOURCE
    assert "impl_prompt = _repair_prompt(base_impl_prompt, _ev, max(1, attempt))" in SOURCE


def test_seeding_pushes_nothing():
    """The hold stands: the seed writes files into the sandbox, and only `_push_held`-guarded
    sites ever reach the remote (test_template_gates_block_the_pr checks every one)."""
    seed = inspect.getsource(gov.seed_workspace)
    assert "github" not in seed and "upsert" not in seed


def test_a_retry_after_an_attempt_that_saved_nothing_seeds_from_the_nearest_ancestor_that_did():
    """crun_7f9367c9 rebuilt HelpDesk from scratch: its parent had been refused before it ran
    (no workspace), although the attempt before THAT kept 75 files."""
    import inspect

    from boss_engine.services import code_task_service as cts

    src = inspect.getsource(cts.retry_code_task)
    assert "seed_from" in src
    walk = src[src.index("seed_from = 0, run_id") if "seed_from = 0, run_id" in src else src.index("seed_from = run_id"):src.index("history = list(")]
    assert "parent_run_id" in walk and "layered_workspace_files(_ld, node)" in walk
    assert "n * 2 >= fullest" in walk  # a husk (5 of 75 files) is skipped
    assert '{"seed_workspace_from": seed_from}' in src


def test_seeded_files_are_group_writable_and_workaround_copies_are_dropped(tmp_path):
    """HelpDesk retries seeded BOSS-owned 0644 files the sandbox uid could not edit; the agent
    copied the app to helpdesk-ai-locked/ etc., and each retry carried the copies forward."""
    import stat

    from boss_engine.services.governed_code_task_service import seed_workspace

    n = seed_workspace(tmp_path, [
        {"path": "helpdesk-ai/src/app.ts", "content": "ok"},
        {"path": "helpdesk-ai-locked/src/app.ts", "content": "copy"},
        {"path": "helpdesk-ai__orig_readonly/src/app.ts", "content": "copy"},
        {"path": "helpdesk-ai__prev_readonly_snapshot/src/app.ts", "content": "copy"},
        {"path": "helpdesk-ai-locked-orig/src/app.ts", "content": "copy"},
        {"path": "helpdesk-ai_backup/src/app.ts", "content": "copy"},
    ])
    assert n == 1
    f = tmp_path / "helpdesk-ai" / "src" / "app.ts"
    # the sandbox uid has no supplementary groups: it needs the OTHER bits
    assert stat.S_IMODE(f.stat().st_mode) & 0o002
    assert stat.S_IMODE(f.parent.stat().st_mode) & 0o002
    assert not (tmp_path / "helpdesk-ai-locked").exists()


def test_an_attempts_whole_workspace_is_its_seed_plus_its_own_changes():
    """crun_fe2dbbc8 saved only its 11 changed files (seeded from crun_cb6e15f4's 75)."""
    from boss_engine.services.governed_code_task_service import layered_workspace_files

    runs = {
        "old": {"id": "old", "finalize_ctx": {"saved_workspace": {"files": [
            {"path": "app/a.ts", "content": "1"}, {"path": "app/b.ts", "content": "1"}]}}},
        "new": {"id": "new", "finalize_ctx": {"seed_workspace_from": "old", "saved_workspace": {
            "files": [{"path": "app/b.ts", "content": "2"}, {"path": "app/c.ts", "content": "2"}]}}},
    }
    files = {f["path"]: f["content"] for f in layered_workspace_files(runs.get, runs["new"])}
    assert files == {"app/a.ts": "1", "app/b.ts": "2", "app/c.ts": "2"}


def test_a_retry_continues_from_the_attempt_that_got_furthest():
    """crun_053f2098 seeded from a just-cancelled sibling instead of crun_fe2dbbc8 (tests
    green, one gate left). The pick ranks tests passed, then fewest failing gates, then age."""
    import inspect

    from boss_engine.services import code_task_service as cts

    src = inspect.getsource(cts.retry_code_task)
    assert 'st.get("tests_passed") is True' in src and 'fctx_n.get("failing_gates")' in src
    assert "max(whole, key=lambda w: w[2])" in src


def test_a_seeded_repair_counts_its_seeded_files_as_changed():
    """crun_cc365333 planned its tests at the repo root: its change list was empty."""
    import inspect

    from boss_engine.services import governed_code_task_service as g

    src = inspect.getsource(g)
    helper = src[src.index("def _changed_paths"):][:900]
    assert "paths.update(_seeded_paths)" in helper
    assert '_seeded_paths[:] = [str(f["path"]) for f in _seed_files if _seeded]' in src
