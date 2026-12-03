"""A SUITE THIS CHANGE BROKE SAYS WHAT BROKE (video 2, laptop run 4, change #33).

The bad-file change's header read "Tests failed" while its PR listed only the 23 failures that
fail on the base commit too. Its base compare (state.baseline) holds the rest: two CAUSED
failures — `TestGwlint_ShippedTenantConfigs_ZeroViolations` and its `/lumen-pay.yaml` subtest,
the repository's own check failing on the 2 P0 findings the build left open for a person (V-05,
V-07). So "Tests failed" is true and stays (it is not "not caused"); what was missing is WHY, on
every surface that reads test_evidence.tests_state and on the PR:

  * tests_state names the cause — the open findings when the repository's own check fails on
    the remediated file, else the caused tests — and how many more fail on the base too;
  * change_review's checks carry it (`tests_why`, `tests_short` for the header pill);
  * the PR's baseline section lists the caused failures, not only the pre-existing ones.
"""
from __future__ import annotations

from boss_engine.services import baseline_verify, change_review
from boss_engine.services.test_evidence import caused_short
from boss_engine.services.test_evidence import tests_state as verdict_of

GWLINT = "northgate/cmd/gwlint::TestGwlint_ShippedTenantConfigs_ZeroViolations"
BASELINE = {
    "caused": [
        {"klass": "caused", "reason": "passed on the base commit with the same runner",
         "test_id": GWLINT, "evidence": "--- FAIL: TestGwlint_ShippedTenantConfigs_ZeroViolations"},
        {"klass": "caused", "reason": "passed on the base commit with the same runner",
         "test_id": GWLINT + "/lumen-pay.yaml",
         "evidence": "expected .../config/tenants/lumen-pay.yaml to have zero lint violations"},
    ],
    "pre_existing": [{"klass": "pre_existing", "reason": "fails on base too",
                      "test_id": f"northgate/internal/proxy::TestX{i}", "evidence": ""}
                     for i in range(23)],
    "environment": [],
}
VALIDATION = {"target": "config/tenants/lumen-pay.yaml",
              "findings": [{"id": "V-01", "status": "fixed"}, {"id": "V-05", "status": "open"},
                           {"id": "V-07", "status": "open"}]}


def test_the_bad_file_change_says_its_suite_fails_on_the_findings_left_for_a_person():
    state, why = verdict_of({"tests_passed": "false", "old_tests": {}, "baseline": BASELINE,
                              "validation": VALIDATION})
    assert state == "failed"
    assert why == ("the repository's own check fails on the 2 open findings left for a person "
                   "(V-05, V-07); 23 more fail on the base commit too")
    assert caused_short(why) == "2 findings left for a person"


def test_a_caused_failure_with_no_findings_names_the_test():
    state, why = verdict_of({"tests_passed": False, "baseline": BASELINE})
    assert state == "failed" and why.startswith(
        "caused by this change: TestGwlint_ShippedTenantConfigs_ZeroViolations")
    # Nothing caused on record: the verdict alone, as before.
    assert verdict_of({"tests_passed": False}) == ("failed", None)


def test_the_change_checks_carry_it_to_the_header():
    row = {"tests": "false", "old_tests": {}, "baseline": BASELINE, "validation": VALIDATION}
    got = change_review._tests_fields(row)
    assert got["tests_state"] == "failed" and got["tests_short"] == "2 findings left for a person"
    import inspect

    src = inspect.getsource(change_review)
    assert src.count("state->'baseline' AS baseline") == 2, "both change kinds read the baseline"


def test_the_pr_lists_the_failures_this_change_caused():
    section = baseline_verify.pr_section(baseline_verify.BaselineRecord.from_dict(BASELINE))
    assert section.index("## Caused by this change") < section.index("## Not caused by this change")
    assert f"`{GWLINT}/lumen-pay.yaml`" in section
    only = baseline_verify.pr_section(baseline_verify.BaselineRecord.from_dict(
        {**BASELINE, "pre_existing": []}))
    assert "## Caused by this change" in only and "Not caused" not in only
