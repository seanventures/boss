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


def _record(out_text: str, after=None) -> dict:
    return validators.record(
        c={"input": TARGET, "output": TARGET, "_input_text": INPUT},
        validator={"name": "gwlint", "rules_doc": "rules/api-guidelines.yaml"},
        version="507519c", before_raw=BEFORE, after_raw=after or [],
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
    assert src.index("_shape_remediation_tree(") < src.index("executed_commands(")
    assert "enforce_minimal(" in inspect.getsource(gov._shape_remediation_tree)


RATE = "rate_limit:\n  rps: 50\n  burst: 50\n"
PII = 'pii_fields: ["customer_email", "card_last4"]\n'


def _yaml_checker(target):
    """A checker that, like Go's YAML, rejects a duplicate key."""
    def run(root, c, run_, ruleset=None):
        text = target.read_text()
        if text.count("pii_fields:") > 1:
            return {**_record(text), "error": "parse error: mapping key \"pii_fields\" already defined"}
        return _record(text)
    return run


def test_a_moved_line_is_one_change_kept_or_put_back_whole(tmp_path, monkeypatch):
    """Review of #444: the agent moved `pii_fields` next to its new `rate_limit`. Its insert
    shares the explained hunk; the delete alone was put back, and the key appeared twice."""
    moved = INPUT.replace(PII, "").replace("tier: standard\n", "tier: standard\n" + RATE + PII)
    target = tmp_path / TARGET
    target.parent.mkdir(parents=True)
    target.write_text(moved)
    rec = _record(moved)
    monkeypatch.setattr(input_fidelity, "run_validation", _yaml_checker(target))
    c = {"input": TARGET, "output": TARGET, "_input_text": INPUT}
    out = input_fidelity.enforce_minimal(tmp_path, c, rec, None)
    now = target.read_text()
    assert now.count("pii_fields:") == 1, "never the key twice"
    assert not out.get("error")
    # The move is whole: kept with the explained insert (the file is the agent's) — or, when
    # nothing explains it, put back whole (the partner's order).
    assert now in (moved, INPUT)
    assert now == moved and not out.get("minimal_reverted")


def test_an_unexplained_move_alone_is_put_back_whole(tmp_path, monkeypatch):
    # The fix (a tenant rate_limit) at the end, away from the move; the move alone, unexplained.
    moved = INPUT.replace(PII, "").replace("tier: standard\n", "tier: standard\n" + PII)
    with_rate = moved + RATE
    target = tmp_path / TARGET
    target.parent.mkdir(parents=True)
    target.write_text(with_rate)
    rec = _record(with_rate)
    monkeypatch.setattr(input_fidelity, "run_validation", _yaml_checker(target))
    out = input_fidelity.enforce_minimal(tmp_path, {"input": TARGET, "output": TARGET,
                                                    "_input_text": INPUT}, rec, None)
    now = target.read_text()
    assert now.count("pii_fields:") == 1 and not out.get("error")
    assert now.index("data_classification:") < now.index("pii_fields:"), \
        "the move went back whole"
    assert now.endswith(RATE), "the finding's fix is kept"
    assert len(out["minimal_reverted"]) == 2


def test_a_revert_that_validates_worse_is_dropped(tmp_path, monkeypatch):
    target = tmp_path / TARGET
    target.parent.mkdir(parents=True)
    target.write_text(BUILT)
    rec = _record(BUILT)

    def checker(root, c, run_, ruleset=None):
        text = target.read_text()
        # A checker that (here) flags the partner's own credentials setting once it is back.
        after = ([{"rule_id": "cors-credentials", "line": 29, "native_severity": "error",
                   "title": "credentials with a partner origin"}]
                 if "allow_credentials: true" in text else [])
        return _record(text, after=after)

    monkeypatch.setattr(input_fidelity, "run_validation", checker)
    out = input_fidelity.enforce_minimal(tmp_path, {"input": TARGET, "output": TARGET,
                                                    "_input_text": INPUT}, rec, None)
    assert target.read_text() == BUILT, "the agent's file stands"
    assert out["minimal_skipped"]["why"].startswith("the reverted file has more open findings")
    assert "minimal_reverted" not in out
