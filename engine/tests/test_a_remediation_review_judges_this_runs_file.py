"""A REMEDIATION'S REVIEW JUDGES THE DELIVERED FILE AGAINST THIS RUN'S ORIGINAL (video 2,
practice run 8).

The partner's corrected tenant file got three MAJOR review findings, all correct partner fixes:
`api_key_ref` replacing an inline key, the dashboard origin named in the input, a removed admin
route. The reviewer had judged it against the repository's `examples/lumen-pay.bad.yaml`. These
hold:

  * every stage's brief names THIS run's original (its first commit) and says no other file of
    the same name is the input, and that a violation's absence is a fix;
  * the three findings, and the comment-line note, are not this fix's defects: they never block,
    and a review left with no blocking finding no longer refutes the change;
  * a real defect on a line the fix changed still blocks.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from boss_engine.services import input_fidelity, remediation_review
from boss_engine.services.governed_code_task_service import (
    _review_gate_from_findings, _scope_remediation_review)

REPO = Path(__file__).resolve().parents[2]
DEMO = REPO / "examples" / "api-gateway-onboarding"
TARGET = "config/tenants/lumen-pay.yaml"
ORIGINAL = (DEMO / "partner" / "lumen-pay.corrected.yaml").read_text()
# What BOSS delivered: the partner's corrected file plus the tenant-level rate limit (V-01).
DELIVERED = ORIGINAL.replace('pii_fields: ["customer_email", "card_last4"]\n',
                             'pii_fields: ["customer_email", "card_last4"]\nrate_limit:\n'
                             '  rps: 50\n  burst: 50\n', 1)


def _line(text: str, needle: str) -> int:
    return next(i for i, ln in enumerate(text.splitlines(), start=1) if needle in ln)


RUN8 = (
    "REVIEWED: config/tenants/lumen-pay.yaml\n"
    f"FINDING: MAJOR {TARGET}:{_line(DELIVERED, 'api_key_ref')} — `api_key_ref` replaces an "
    "inline-secret finding reserved for a person. The gateway ignores this unsupported key.\n"
    f"FINDING: MAJOR {TARGET}:{_line(DELIVERED, 'allow_origins')} — The exact dashboard origin "
    "was not named in the input or brief. Keep the supplied wildcard origin and set "
    "`allow_credentials: false`.\n"
    "FINDING: MAJOR — The `/v1/admin/accounts` route is missing. Removing a sensitive route is "
    "a product decision reserved for a person.\n"
    f"FINDING: MINOR {TARGET}:1 — The added review-status comment is outside the minimal edit.\n"
    "VERDICT: REFUTED\n")


def test_the_three_run_8_findings_are_not_this_fixs_defects():
    out, demoted = remediation_review.scope_summary(RUN8, target=TARGET, original=ORIGINAL,
                                                    delivered=DELIVERED)
    assert len(demoted) == 4
    whys = [d["why"] for d in demoted]
    assert whys[0] == whys[1] == "the partner's own line, unchanged by the fix"
    assert "`/v1/admin/accounts`" in whys[2] and "never had" in whys[2]
    passed, blocking, deferred = _review_gate_from_findings(out, "refuted", "major")
    assert passed and not blocking
    assert all("not this fix" in f["text"] for f in deferred)
    assert "VERDICT: SURVIVED" in out and "REFUTED" not in out


def test_a_defect_on_a_line_the_fix_changed_still_blocks():
    review = (f"FINDING: MAJOR {TARGET}:{_line(DELIVERED, 'rps: 50')} — the tenant-level rate "
              "limit exceeds the gateway's bound.\nVERDICT: REFUTED\n")
    out, demoted = remediation_review.scope_summary(review, target=TARGET, original=ORIGINAL,
                                                    delivered=DELIVERED)
    assert not demoted and out == review
    passed, blocking, _ = _review_gate_from_findings(out, "refuted", "major")
    assert not passed and blocking


def test_removing_a_violation_the_original_had_is_judged_on_the_original():
    """On the BAD file's run the admin route IS in the original: a finding about its removal
    is this fix's business (the ruleset reserves it for a person), so it is never demoted."""
    bad = (DEMO / "partner" / "lumen-pay.bad.yaml").read_text()
    review = ("FINDING: MAJOR — The `/v1/admin/accounts` route was removed; the rules reserve "
              "that for a person.\nVERDICT: REFUTED\n")
    _, demoted = remediation_review.scope_summary(review, target=TARGET, original=bad,
                                                  delivered=ORIGINAL)
    assert not demoted


def test_the_build_applies_it_to_the_reviewers_result(tmp_path):
    (tmp_path / "config" / "tenants").mkdir(parents=True)
    (tmp_path / TARGET).write_text(DELIVERED)
    rem = {"output": TARGET, "input": TARGET, "_input_text": ORIGINAL}
    result, demoted = _scope_remediation_review({"summary": RUN8}, rem, tmp_path)
    assert len(demoted) == 4 and result["not_this_fix"] == demoted
    # Any other build: untouched.
    assert _scope_remediation_review({"summary": RUN8}, None, tmp_path) == ({"summary": RUN8}, [])


def test_every_stage_is_told_which_file_is_the_original(tmp_path):
    root = tmp_path / "repo"
    shutil.copytree(DEMO / "tenant-repo", root)
    (root / "examples").mkdir()
    shutil.copy(DEMO / "partner" / "lumen-pay.bad.yaml", root / "examples" / "lumen-pay.bad.yaml")
    shutil.copy(DEMO / "partner" / "lumen-pay.corrected.yaml",
                root / "examples" / "lumen-pay.good.yaml")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    c = input_fidelity.contract(
        {"remediate": {"input": TARGET, "start_from": True, "content": ORIGINAL}},
        "Fix the file this run started from.", root)
    assert c is not None
    assert c["other_inputs"] == ["examples/lumen-pay.bad.yaml"]
    assert c["answer_files"] == ["examples/lumen-pay.good.yaml"]
    c["input_ref"] = "abc1234"
    words = input_fidelity.brief(c)
    assert f"`git show abc1234:{TARGET}`" in words
    assert "`examples/lumen-pay.bad.yaml`" in words and "NO OTHER FILE IS THIS RUN'S INPUT" in words
    assert "is a fix, never a regression" in words
