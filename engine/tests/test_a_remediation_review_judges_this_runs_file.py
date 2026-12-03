"""A REMEDIATION'S REVIEW JUDGES THE DELIVERED FILE AGAINST THIS RUN'S ORIGINAL (video 2,
practice run 8).

The partner's corrected tenant file got three MAJOR review findings, all correct partner fixes:
`api_key_ref` replacing an inline key, the dashboard origin named in the input, a removed admin
route. The reviewer had judged it against the repository's `examples/lumen-pay.bad.yaml`. These
hold:

  * every stage's brief names THIS run's original (its first commit) and says no other file of
    the same name is the input, and that a violation's absence is a fix;
  * a finding that names what neither file has (the bad fixture's admin route) is set aside;
  * a finding on the partner's own line is NEVER set aside (PR #446 review): it keeps blocking
    and says it is in the partner's file, for a person — an inline key, `auth: none` on an admin
    route and wildcard CORS with credentials must not reach production;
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


def test_only_the_wrong_fixtures_finding_is_set_aside():
    out, changed = remediation_review.scope_summary(RUN8, target=TARGET, original=ORIGINAL,
                                                    delivered=DELIVERED)
    by_line = {c["line"]: c for c in changed}
    # The admin route is in neither file: judged against another file, set aside.
    admin = next(c for c in changed if c["line"] is None)
    assert admin["demoted"] and "`/v1/admin/accounts`" in admin["why"]
    # The partner's own lines stay MAJOR and say whose they are.
    for needle in ("api_key_ref", "allow_origins"):
        got = by_line[_line(DELIVERED, needle)]
        assert got["partner_line"] and got["blocks"] and got["severity"] == "major"
    assert by_line[1]["partner_line"] and not by_line[1]["blocks"]   # a MINOR comment note
    passed, blocking, _ = _review_gate_from_findings(out, "refuted", "major")
    assert not passed and len(blocking) == 2
    assert all(remediation_review.PARTNERS_LINE in f["text"] for f in blocking)
    assert "VERDICT: REFUTED" in out


#: The reviewer's proof (PR #446 review): a dangerous partner file, a fix that only added the
#: tenant rate limit, three findings on the partner's own lines.
DANGEROUS = (
    "tenant: lumen-pay\nowner: \"Lumen Pay\"\nroutes:\n"
    "  - path: /v1/payments\n    auth:\n      type: jwt\n      api_key: \"sk_live_0000\"\n"
    "    cors:\n      allow_origins: [\"*\"]\n      allow_credentials: true\n"
    "  - path: /v1/admin\n    auth:\n      type: none\n")
DANGEROUS_FIXED = DANGEROUS.replace("routes:\n", "rate_limit:\n  rps: 50\n  burst: 50\nroutes:\n", 1)


def _f(sev: str, needle: str, words: str) -> str:
    return f"FINDING: {sev} {TARGET}:{_line(DANGEROUS_FIXED, needle)} — {words}\n"


def test_a_dangerous_partner_file_is_never_waved_through():
    review = (_f("MAJOR", "sk_live", "An inline `api_key` secret ships to production.")
              + _f("BLOCKER", "type: none", "`/v1/admin` has `auth: none`: an open admin route.")
              + _f("MINOR", 'allow_origins: ["*"]', "Wildcard CORS origin with "
                   "`allow_credentials: true`.")
              + "VERDICT: REFUTED\n")
    out, changed = remediation_review.scope_summary(review, target=TARGET, original=DANGEROUS,
                                                    delivered=DANGEROUS_FIXED)
    assert len(changed) == 3 and not any(c.get("demoted") for c in changed)
    assert all(c["partner_line"] and c["blocks"] for c in changed)
    assert NOT_THIS_FIX_WORDS not in out and "VERDICT: REFUTED" in out
    passed, blocking, _ = _review_gate_from_findings(out, "refuted", "major")
    # The CORS finding the reviewer graded MINOR is a security finding: it blocks too.
    assert not passed and len(blocking) == 3
    assert all("not introduced by the fix" in f["text"] for f in blocking)
    # Scoping twice changes nothing more.
    assert remediation_review.scope_summary(out, target=TARGET, original=DANGEROUS,
                                            delivered=DANGEROUS_FIXED)[1] == []


NOT_THIS_FIX_WORDS = remediation_review.NOT_THIS_FIX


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
    result, changed = _scope_remediation_review({"summary": RUN8}, rem, tmp_path)
    assert len(changed) == 4 and result["not_this_fix"] == changed
    assert sum(1 for c in changed if c.get("demoted")) == 1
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


def test_a_finding_on_a_file_outside_the_change_is_not_this_change():
    review = ("FINDING: BLOCKER examples/lumen-pay.bad.yaml:17 — An inline `api_key` secret.\n"
              f"FINDING: MAJOR {TARGET}:{_line(DANGEROUS_FIXED, 'sk_live')} — Inline secret.\n"
              "FINDING: MAJOR partner/lumen-pay.yaml:3 — The input's owner is wrong.\n"
              "VERDICT: REFUTED\n")
    out, changed = remediation_review.scope_summary(
        review, target=TARGET, original=DANGEROUS, delivered=DANGEROUS_FIXED,
        inputs=("partner/lumen-pay.yaml",))
    outside = next(c for c in changed if c["path"] == "examples/lumen-pay.bad.yaml")
    assert outside["demoted"] and "a file outside this change" in outside["why"]
    # The delivered file and the partner's input keep the current rules: still blocking.
    passed, blocking, _ = _review_gate_from_findings(out, "refuted", "major")
    assert not passed and {f["path"] for f in blocking} == {TARGET, "partner/lumen-pay.yaml"}
