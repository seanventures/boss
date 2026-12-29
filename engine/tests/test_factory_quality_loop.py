"""Factory quality loop — evidence collection, gap detection, one improve pass."""

from pathlib import Path

from boss_engine.services.factory_quality_loop import (
    MAX_QUALITY_PASSES,
    attach_evidence_to_run,
    bind_test_outcomes,
    collect_workspace_evidence,
    measured_quality_gaps,
    quality_improve_prompt,
    score_run_with_workspace,
    should_run_quality_pass,
    _is_real_test_path,
)


def _files(**extra: str) -> dict[str, str]:
    base = {
        "package.json": '{"scripts":{"verify":"npm test","test:api":"vitest"}}',
        "src/App.tsx": "export function App() { return <main>dashboard</main> }",
    }
    base.update(extra)
    return base


def test_script_contract_flags_echo_stubs_and_missing_vite():
    evidence = collect_workspace_evidence(
        _files(
            **{
                "package.json": (
                    '{"scripts":{"typecheck":"echo ok","verify":"npm test"},'
                    '"devDependencies":{"eslint":"6.4.0"}}'
                )
            }
        )
    )
    contract = evidence["script_contract"]
    assert "typecheck" in contract["stubs"]
    assert "vite" in contract["missing_runners"]
    assert "@playwright/test" in contract["missing_runners"]
    assert contract["has_verify"] is True


def test_collects_thin_ui_evidence_from_a_minimal_app():
    evidence = collect_workspace_evidence(_files())
    assert "ok" in evidence["ui_evidence"]["states_covered"]
    assert "empty" not in evidence["ui_evidence"]["states_covered"]
    assert evidence["ux_evidence"]["has_e2e"] is False
    assert should_run_quality_pass(evidence, tests_passed=True) is True


def test_rich_workspace_does_not_need_a_quality_pass():
    evidence = collect_workspace_evidence(
        _files(
            **{
                "package.json": '{"scripts":{"verify":"x","test:e2e":"playwright","a11y":"axe"}}',
                "src/App.tsx": (
                    "export function App() { return <main aria-label='app'>"
                    "<p>loading</p><p>empty state</p><p>try again</p><p>dashboard</p>"
                    "</main> }"
                ),
                "e2e/create.spec.ts": "test('create issue', () => {})",
            }
        )
    )
    assert set(evidence["ui_evidence"]["states_covered"]) >= {"loading", "empty", "error", "ok"}
    assert evidence["ux_evidence"]["has_e2e"] is True
    assert evidence["ui_evidence"]["has_a11y_script"] is True
    assert should_run_quality_pass(evidence, tests_passed=True) is False


def test_quality_pass_is_blocked_without_green_tests_or_after_budget():
    evidence = collect_workspace_evidence(_files())
    assert should_run_quality_pass(evidence, tests_passed=False) is False
    assert should_run_quality_pass(
        evidence, tests_passed=True, quality_passes_used=MAX_QUALITY_PASSES
    ) is False


def test_improve_prompt_forbids_editing_tests_and_inventing_scores():
    evidence = collect_workspace_evidence(_files())
    prompt = quality_improve_prompt(
        evidence, title="BugBox", gaps=[{"dimension": "ui"}, {"dimension": "ux"}]
    )
    assert "Do NOT edit" in prompt
    assert "Do NOT invent" in prompt
    assert "loading" in prompt
    assert "ui" in prompt and "ux" in prompt


def test_scorecard_receives_workspace_evidence_without_inventing_rubric():
    run = {
        "id": "crun_q",
        "status": "completed",
        "state": {
            "design": {"plan": "Build it."},
            "tests": [{"command": "npm run verify", "exit_code": 0}],
            "tests_passed": True,
        },
        "finalize_ctx": {"qa_benchmark": {"id": "bugbox", "name": "BugBox",
                                          "acceptance_scenarios": ["Create an issue"]}},
    }
    evidence = collect_workspace_evidence(
        _files(
            **{
                "src/App.tsx": (
                    "<main aria-label='app'><p>loading</p><p>empty state</p>"
                    "<p>try again</p><p>dashboard</p></main>"
                ),
                "tests/create.test.ts": "it('create issue', () => {})",
            }
        )
    )
    from boss_engine.services.factory_quality_loop import bind_verify_log_to_jtbd

    attached = attach_evidence_to_run(run, evidence)
    assert attached["state"]["ui_evidence"]["states_covered"]
    assert attached["state"]["ux_evidence"]["rubric"] == {}
    # Unknown JTBD stays not_scored until the verify log names the test.
    card = score_run_with_workspace(run, evidence)
    dims = {item["id"]: item for item in card["dimensions"]}
    assert dims["ui"]["status"] == "scored"
    assert dims["ux"]["status"] == "not_scored"
    observed = bind_verify_log_to_jtbd(evidence, "  ✓ create issue (8ms)\n")
    card = score_run_with_workspace(run, observed)
    dims = {item["id"]: item for item in card["dimensions"]}
    assert dims["ux"]["status"] == "scored"
    assert attached["state"]["ux_evidence"]["rubric"] == {}
    gaps = measured_quality_gaps(card)
    assert not any(item["dimension"] == "ux" and item["status"] == "not_scored" for item in gaps)


def test_junk_paths_are_not_capability_or_jtbd_evidence():
    evidence = collect_workspace_evidence(
        {
            ".pytest_cache/v/cache/lastfailed": "x",
            "hookwatch/test-results/.last-run.json": "{}",
            "sudoku_core/testdata/scoring_vectors.json": "{}",
            "hookwatch/tests/playwright.config.mts": "export default {}",
            "hookwatch/tests/api/hookwatch.test.ts": "test('creates an inbox', () => {})",
        }
    )
    mapping_ids = [
        item["id"] for item in evidence["capability_evidence"]["scenario_mapping"]
    ]
    assert mapping_ids == ["hookwatch/tests/api/hookwatch.test.ts"]
    assert evidence["ux_evidence"]["jtbd"][0]["id"] == "creates an inbox"
    assert _is_real_test_path("hookwatch/tests/api/hookwatch.test.ts")
    assert not _is_real_test_path(".pytest_cache/v/cache/lastfailed")
    assert not _is_real_test_path("hookwatch/tests/playwright.config.mts")


def test_bind_verify_log_sets_only_named_jtbd_rows():
    from boss_engine.services.factory_quality_loop import bind_verify_log_to_jtbd

    evidence = {
        "ux_evidence": {
            "jtbd": [
                {"id": "create an issue", "passed": None},
                {"id": "delete it", "passed": None},
            ]
        }
    }
    bound = bind_verify_log_to_jtbd(
        evidence,
        "  ✓ create an issue (20ms)\n  ✘ search and delete (15ms)\n",
    )
    rows = {row["id"]: row["passed"] for row in bound["ux_evidence"]["jtbd"]}
    assert rows["create an issue"] is True
    assert rows["delete it"] is None


def test_seed_jtbd_from_official_scenarios():
    from boss_engine.services.factory_quality_loop import (
        merge_official_jtbd,
        seed_jtbd_from_scenarios,
    )

    seeded = seed_jtbd_from_scenarios(
        ["Start the app and create an issue.", "Delete it."]
    )
    assert seeded[0]["source"] == "acceptance_scenario"
    assert seeded[0]["passed"] is None
    merged = merge_official_jtbd({"ux_evidence": {"jtbd": []}}, ["Create an issue."])
    assert merged["ux_evidence"]["jtbd"][0]["id"] == "Create an issue."


def test_bind_test_outcomes_marks_jtbd_only_when_verify_passed():
    evidence = collect_workspace_evidence(
        {"tests/create.test.ts": "it('create issue', () => {})"}
    )
    still_unknown = bind_test_outcomes(evidence, tests_passed=False)
    assert still_unknown["ux_evidence"]["jtbd"][0]["passed"] is None
    bound = bind_test_outcomes(evidence, tests_passed=True)
    assert bound["ux_evidence"]["jtbd"][0]["passed"] is True


def _governed_pipeline_source() -> str:
    """Executable source of the governed runner, comments stripped.

    Helpers in this module are worthless if the pipeline never calls them.
    The contract is the live source, not a comment that says the loop exists.
    """
    import inspect

    from boss_engine.services import governed_code_task_service as gcts

    source = inspect.getsource(gcts)
    return "\n".join(
        ln for ln in source.splitlines() if not ln.lstrip().startswith("#")
    )


def test_governed_pipeline_calls_the_quality_loop_hooks():
    src = _governed_pipeline_source()
    assert "should_run_quality_pass(" in src
    assert "quality_improve_prompt(" in src
    assert '"code_task.quality_pass"' in src


def test_web_qa_prompt_does_not_ask_for_python_unittest():
    from boss_engine.services.governed_code_task_service import _qa_prompt, _impl_prompt

    web = _qa_prompt("HookWatch", "build it", [], "npm run verify", web=True, app_root="hookwatch")
    assert "Do NOT write Python unittest files" in web
    assert "using the stdlib `unittest` module" not in web
    assert "hookwatch/" in web
    assert "Playwright" in web or "e2e" in web
    py = _qa_prompt("lib", "add fn", [], "python3 -m unittest discover -v")
    assert "using the stdlib `unittest` module" in py
    impl = _impl_prompt("HookWatch", "build it", ["hookwatch/e2e/x.spec.ts"], "npm run verify",
                        app_root="hookwatch")
    assert "Work ONLY under `hookwatch/`" in impl
    assert "parent directories for SQLite" in impl


def test_governed_pipeline_restores_impl_when_quality_pass_fails():
    src = _governed_pipeline_source()
    assert "if not q_ok and snapshot:" in src
    # The restore goes through workspace_perms (chmod-and-retry on EACCES, 9f7c5fb7), never a
    # bare Path.write_text: a read-only file the coder copied in must not kill the build. It is
    # byte-exact (restore_files), so a binary or CRLF file comes back as it was.
    assert "restore_files as _bytes_restore" in src
    assert "_bytes_restore(root, snapshot)" in src
    assert ".write_text(_qc" not in src
    assert "reverted = True" in src


def test_quality_pass_restore_rewrites_a_read_only_file(tmp_path):
    import os
    import stat

    from boss_engine.services.workspace_perms import write_text

    f = tmp_path / "app" / "config.mjs"
    f.parent.mkdir()
    f.write_text("broken\n", encoding="utf-8")
    os.chmod(f, stat.S_IRUSR | stat.S_IRGRP)
    write_text(f, "restored\n")
    assert f.read_text(encoding="utf-8") == "restored\n"


def test_governed_pipeline_writes_ui_ux_evidence_into_run_state():
    src = _governed_pipeline_source()
    assert '"ui_evidence": (workspace_evidence or {}).get("ui_evidence")' in src
    assert '"ux_evidence": (workspace_evidence or {}).get("ux_evidence")' in src
    assert "bind_test_outcomes(" in src
    assert '"command": test_cmd' in src
    assert "def _run_verify(" in src
    assert "app_root.gate_dir(" in src  # the app's directory, never the bare repo root
    assert 'guest_spec["app_root"] = _app_id' in src


def test_web_package_contract_is_not_written_before_evidence_exists():
    """Official BugBox died here: UnboundLocalError on evidence after green tests."""
    src = Path(__file__).resolve().parents[1].joinpath(
        "boss_engine/services/governed_code_task_service.py"
    ).read_text(encoding="utf-8")
    assign = src.find("\n        evidence = {")
    write = src.find('evidence["web_package_contract"]')
    assert assign != -1
    assert write == -1
    assert '**({"web_package_contract": _web_contract}' in src
