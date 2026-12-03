"""A FIX OF A GIVEN FILE IS MINIMAL BY CONSTRUCTION (video 2, laptop run 6, crun_2caf37b3).

gwlint asked for one thing on Lumen Pay's corrected tenant file: a tenant `rate_limit`. The
build also flipped `allow_credentials: true → false` on the partner's origin and quoted
`/v1/payments`; the merge card was "Blocked: an unexplained change in the original file". Every
hunk of the partner's file that no finding explains is now put back before review and the merge
card, said on the record and in the PR. The fixtures are the run's real files.
"""
from __future__ import annotations

from pathlib import Path

from boss_engine.services import input_fidelity, review_packet, validators

HERE = Path(__file__).parent / "fixtures" / "video2_run6"
INPUT = (HERE / "lumen-pay.input.yaml").read_text()
BUILT = (HERE / "lumen-pay.built.yaml").read_text()
TARGET = "config/tenants/lumen-pay.yaml"
#: gwlint's one finding on the input (`tenant-rate-limit-required`, the tenant block).
BEFORE = [{"rule_id": "tenant-rate-limit-required", "line": 2, "native_severity": "error",
           "title": "Every tenant must declare a tenant-level rate limit within bounds",
           "fix": "rate_limit:\n  rps: 50\n  burst: 50"}]
RULESET = {"rules": {"tenant-rate-limit-required": {"severity": "P1", "autofix": "agent"}}}
#: The mechanical fixer's output on the input (`gwlint --fix` quotes the route path).
AUTO = INPUT.replace("  - path: /v1/payments\n", '  - path: "/v1/payments"\n')


def _record(out_text: str) -> dict:
    return validators.record(
        c={"input": TARGET, "output": TARGET, "_input_text": INPUT},
        validator={"name": "gwlint", "rules_doc": "rules/api-guidelines.yaml"},
        version="507519c", before_raw=BEFORE, after_raw=[],
        commands={"before": "gwlint validate in", "fix": "gwlint --fix", "after": "gwlint validate out"},
        exits={"before": 1, "fix": 0, "after": 0}, out_text=out_text, auto_text=AUTO,
        ruleset=RULESET)


def test_the_runs_real_diff_keeps_the_rate_limit_and_puts_back_cors_and_the_quote(
        tmp_path, monkeypatch):
    target = tmp_path / TARGET
    target.parent.mkdir(parents=True)
    target.write_text(BUILT)
    rec = _record(BUILT)
    assert {x["hunk_id"] for x in rec["fixes"] if not x.get("finding")} == {"h-02", "h-03"}
    assert input_fidelity.unexplained_hunks(rec) == ["h-02", "h-03"]
    # The validator runs again on the reverted file (here: the same record builder).
    monkeypatch.setattr(input_fidelity, "run_validation",
                        lambda root, c, run, ruleset=None: _record(target.read_text()))
    c = {"input": TARGET, "output": TARGET, "_input_text": INPUT}
    out = input_fidelity.enforce_minimal(tmp_path, c, rec, None)
    now = target.read_text()
    assert "rate_limit:\n  rps: 50\n  burst: 50\n" in now, "the finding's fix is kept"
    assert "      allow_credentials: true\n" in now, "the partner's CORS setting is put back"
    assert "  - path: /v1/payments\n" in now, "the re-quote is put back"
    assert now == INPUT.replace('pii_fields: ["customer_email", "card_last4"]\n',
                                'pii_fields: ["customer_email", "card_last4"]\n'
                                "rate_limit:\n  rps: 50\n  burst: 50\n")
    # Said: what was put back and why — on the record and in the PR's validation report.
    reverted = {x["hunk"]: x for x in out["minimal_reverted"]}
    assert set(reverted) == {"h-02", "h-03"}
    assert "allow_credentials: false" in reverted["h-03"]["after"]
    assert reverted["h-03"]["why"] == "no finding or validator rule asked for it"
    report = validators.report_markdown(out)
    assert "Put back (no finding asked for these)" in report and "allow_credentials" in report
    # The card is ready: nothing unexplained is left for the merge guard.
    assert input_fidelity.unexplained_hunks(out) == []
    findings, row, vs = review_packet.from_validation(out)
    assert vs["unexplained_hunks"] == []
    said = review_packet.verdict({"findings": findings, "validators": [row], "vs_input": vs})
    assert said["state"] == "ready", said
    # The same diff before the revert was the run's blocked card.
    bf, brow, bvs = review_packet.from_validation(rec)
    assert review_packet.verdict({"findings": bf, "validators": [brow],
                                  "vs_input": bvs})["state"] == "blocked"


def test_nothing_is_put_back_when_every_change_is_a_findings(tmp_path):
    minimal = INPUT.replace('pii_fields: ["customer_email", "card_last4"]\n',
                            'pii_fields: ["customer_email", "card_last4"]\n'
                            "rate_limit:\n  rps: 50\n  burst: 50\n")
    (tmp_path / TARGET).parent.mkdir(parents=True)
    (tmp_path / TARGET).write_text(minimal)
    rec = _record(minimal)
    c = {"input": TARGET, "output": TARGET, "_input_text": INPUT}
    assert input_fidelity.enforce_minimal(tmp_path, c, rec, None) is rec
    assert (tmp_path / TARGET).read_text() == minimal


def test_the_agent_is_told_and_every_attempt_is_held_to_it():
    import inspect

    from boss_engine.services import governed_code_task_service as gov

    said = input_fidelity.brief({"input": TARGET, "output": TARGET})
    assert "CHANGE ONLY THE LINES THE FINDINGS NAME" in said
    src = inspect.getsource(gov._fidelity_check)
    assert src.index("enforce_minimal(") < src.index("executed_commands(")
