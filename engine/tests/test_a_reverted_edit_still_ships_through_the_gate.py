"""A REVERTED EDIT STILL SHIPS THROUGH THE GATE (video 2, laptop run 7, crun_c988a283).

BOSS's minimal-diff revert (input_fidelity.enforce_minimal) undid the agent's re-quote of
`/v1/payments` AFTER the gate's tests had recorded their verified tree. The integrity barrier saw
the tree change ("verified tree 18d3f98 != current 9fb1c38"), re-ran the suite — whose failures
were all on the base commit too — and ended the build `blocked`: no commit, no pull request.

This drives the REAL pipeline (the `pipeline` harness of test_the_pipeline_runs_end_to_end: the
bench database, a local GitHub on loopback, the scripted engine, the worker's own entry point)
with the demo tenant repository and its real checker (tools/tenantlint.py), a remediation that
starts from Lumen Pay's corrected file, and the scripted agent's unrequested re-quote
(`unrequested_edit`). It ends with a commit and a pull request that lists the undone line, a
merge card that is ready, and the run panel's plain words. No model, $0.
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from .test_the_pipeline_runs_end_to_end import OWNER, pipeline  # noqa: F401 - fixture by name

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO = REPO_ROOT / "examples" / "api-gateway-onboarding"
TARGET = "config/tenants/lumen-pay.yaml"

pytestmark = pytest.mark.skipif(not os.environ.get("BOSS_TEST_DATABASE_URL"),
                                reason="needs the bench database (BOSS_TEST_DATABASE_URL)")


def _tenant_repo() -> dict[str, str]:
    files = {str(p.relative_to(DEMO / "tenant-repo")): p.read_text(encoding="utf-8")
             for p in (DEMO / "tenant-repo").rglob("*") if p.is_file()}
    # A suite for the gate to run (the demo repo has none), with ONE TEST THAT FAILS ON MAIN
    # TOO — as northgate's 25 did on the laptop: the re-verify of a moved tree then failed and
    # the build ended blocked.
    files["tests/test_tenants.py"] = (
        "import pathlib, unittest\n\n\nclass Tenants(unittest.TestCase):\n"
        "    def test_every_tenant_names_itself(self):\n"
        "        for f in pathlib.Path('config/tenants').glob('*.yaml'):\n"
        "            self.assertIn('tenant:', f.read_text())\n\n"
        "    def test_the_sandbox_reaches_the_gateway(self):\n"
        "        self.fail('no gateway in this sandbox (fails on main too)')\n")
    return files


def test_the_revert_runs_before_the_gate_and_the_build_opens_its_pull_request(
        pipeline):  # noqa: F811
    from boss_engine.services import code_task_service, review_packet

    pipeline._engine_env("unrequested_edit")
    repo = f"pipe-revert-{uuid.uuid4().hex[:6]}"
    pipeline.repos[repo] = pipeline.hub.seed(OWNER, repo, _tenant_repo())
    corrected = (DEMO / "partner" / "lumen-pay.corrected.yaml").read_text()
    with pipeline.engine.begin() as c:
        run_id = code_task_service.start_code_task(
            c, project_id=pipeline.project, task_id=None,
            title="Lumen Pay tenant onboarding (corrected)",
            instructions=("Fix the file this run started from so the repository's own checkers "
                          "pass. Keep it a minimal edit of that file."),
            acceptance_criteria=[], test_commands=["python3 -m pytest -q -p no:cacheprovider tests"],
            owner=OWNER, repo=repo, base_branch="main", finalize_ctx={},
            jobs=pipeline.jobs(repo), model_config={"default": "scripted"}, open_pr=True,
            allow_duplicate=True, profile="balanced", risk_tier=1,
            remediate={"input": TARGET, "output": TARGET, "content": corrected,
                       "start_from": True})
    error = pipeline.run(run_id, repo)
    got = pipeline.result(run_id)
    run = got["run"]
    assert error is None, error
    # THE ORDER: BOSS's own edit happened before the gate verified; nothing moved after it.
    assert "code_task.unexplained_changes_reverted" in got["events"], got["events"]
    assert "code_task.gate_verification_invalidated" not in got["events"], got["events"]
    assert run["status"] == "completed", (run["status"], run["error"])
    assert run["pull_request_url"], "a pull request"
    # A COMMIT ON THE BRANCH holding the partner's file as sent (the re-quote undone).
    heads = pipeline.branch_heads(repo)
    assert any(b.startswith("boss/") for b in heads), heads
    import subprocess

    branch = next(b for b in heads if b.startswith("boss/"))
    shipped = subprocess.run(["git", "--git-dir", str(pipeline.repos[repo]), "show",
                              f"{branch}:{TARGET}"], capture_output=True, text=True,
                             check=True).stdout
    assert "  - path: /v1/payments\n" in shipped and '"/v1/payments"' not in shipped
    # THE PULL REQUEST LISTS THE UNDONE LINE; the merge card is ready.
    validation = (run.get("state") or {}).get("validation") or {}
    assert validation.get("minimal_reverted"), "the build's record says what was undone"
    prs = [p for p in pipeline.hub.world.prs if str(p.get("number")) ==
           str(run["pull_request_number"]) and repo in str(p.get("repo") or p.get("url") or "")]
    body = str((prs[-1] if prs else {}).get("body") or "")
    assert "## Unrequested edits undone" in body, body[-1500:]
    assert ("BOSS undid 1 unrequested edit to the partner's file (a quote change on "
            "/v1/payments)") in body
    assert "kept the partner's `- path: /v1/payments`" in body
    cards = [c_ for c_ in pipeline.cards(run["pull_request_url"])
             if c_["action"] == "review_pull_request"]
    assert cards and cards[-1]["status"] == "pending", cards
    with pipeline.engine.begin() as c:
        rec = c.execute(pipeline.text("SELECT recommendation FROM decisions WHERE id = :d"),
                        {"d": cards[-1]["id"]}).scalar()
    packet = (rec or {}).get(review_packet.KEY) or {}
    assert packet, "the merge card carries its review packet"
    assert review_packet.verdict(packet)["state"] == "ready", review_packet.verdict(packet)
    # THE PANEL'S WORDS: plain, no hunk id, no file.
    with pipeline.engine.begin() as c:
        said = c.execute(pipeline.text(
            "SELECT data->>'sentence' FROM events WHERE entity_id = :i "
            "AND event_type = 'code_task.unexplained_changes_reverted'"), {"i": run_id}).scalar()
    assert said == ("BOSS undid 1 unrequested edit to the partner's file "
                    "(a quote change on /v1/payments)")
