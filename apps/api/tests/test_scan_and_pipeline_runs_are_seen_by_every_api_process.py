"""Security-scan runs and CI/CD pipeline runs are seen by every API process (BOSSAPP-1642).

Both were stores in one process's memory: a scan run, or a pipeline run recorded with a dedupe
key, was unknown to another API worker (its list empty, its get a 404, its gate "not found"),
and a dedupe key replayed on another worker made a second record. They are tables now. Real
separate processes (api_process_child) write; this process reads, gates and replays.

Real Postgres; scanners simulated; no network.
"""
from __future__ import annotations

import uuid

from apps.api.tests.test_background_jobs_run_once_across_api_processes import api_workers, ask
from boss_engine.services import cicd_pipelines, security_scan


def scan_in_sibling(engine, project_id: str) -> str:
    return security_scan.run_scan(project_id=project_id, simulated=True, scanners=["semgrep"])["id"]


def record_in_sibling(engine, project_id: str, key: str) -> str:
    return cicd_pipelines.record_run(project_id=project_id, vendor="github_actions",
                                     status="passed", dedupe_key=key)["id"]


def test_a_scan_run_in_a_sibling_is_listed_read_and_gated_here(engine):
    project = f"proj_scan{uuid.uuid4().hex[:6]}"
    with api_workers(1) as (sibling,):
        run_id = ask(sibling, "call", f"{__name__}:scan_in_sibling", project)
    assert [r["id"] for r in security_scan.list_runs(project)] == [run_id]
    assert security_scan.get_run(run_id)["project_id"] == project
    gate = security_scan.evaluate_gate(run_id, fail_on=["low"], expected_project_id=project)
    assert gate["run_id"] == run_id
    assert security_scan.get_run(run_id)["gate"] == gate["gate"], "the new gate is kept on the row"


def test_a_pipeline_run_recorded_in_a_sibling_is_listed_and_deduped_here(engine):
    project = f"proj_ci{uuid.uuid4().hex[:6]}"
    with api_workers(2) as (a, b):
        first = ask(a, "call", f"{__name__}:record_in_sibling", project, "k1")
        again = ask(b, "call", f"{__name__}:record_in_sibling", project, "k1")
    assert again == first, "one record per dedupe key, whichever process replays it"
    listed = cicd_pipelines.list_runs(project_id=project)
    assert [r["id"] for r in listed["items"]] == [first]
    assert cicd_pipelines.record_run(project_id=project, vendor="gha", dedupe_key="k1")["id"] == first
