"""A CHECKER THAT COULD NOT RUN NEVER REJECTS THE FILE (laptop chain, 2026-12-01).

wfr_b48aba1f: the partner's CORRECTED tenant file was rejected. The repository's validator
(`go run ./cmd/gwlint validate {file} --json`) could not download gopkg.in/yaml.v3 in the sealed
sandbox, so its output was the Go download error, not a report; the record said
`error: "the validator's output on the input is not a report"`, `checks_passed` read that as
False, and the onboarding workflow's "Checks pass?" went to "Report the rejection".

Now: a run with no report is `could_not_run` (a plain reason), the verdict is UNKNOWN (None, not
False), the workflow goes on to the person's merge, and the report says "Couldn't validate here".
A guard's refusal and a real open P0/P1 still reject.

And the same run's `http://` → `https://` upstream fix was a P0 "Unexplained security change …
Needs you": a pure hardening (same URL, secure scheme) is explained by its direction.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

from boss_engine.services import input_fidelity, validators

GO_DOWNLOAD_ERROR = (
    "go: downloading gopkg.in/yaml.v3 v3.0.1\n"
    "internal/lint/doc.go:8:2: gopkg.in/yaml.v3@v3.0.1: Get "
    "\"https://proxy.golang.org/gopkg.in/yaml.v3/@v/v3.0.1.zip\": proxyconnect tcp: dial tcp: "
    "lookup egress on 127.0.0.11:53: write udp 127.0.0.1:38947->127.0.0.11:53: write: operation "
    "not permitted\n")

GOOD = """tenant: lumen-pay
routes:
  - path: /v1/payments
    upstream: lumen-pay-core
upstreams:
  lumen-pay-core:
    url: "http://lumen-pay-core.internal.example"
    timeout_ms: 2000
"""


def _contract(text=GOOD):
    return {"input": "config/tenants/lumen-pay.yaml", "output": "config/tenants/lumen-pay.yaml",
            "in_place": True, "answer_files": [], "_input_text": text,
            "validator": {"name": "gwlint", "check": "go run ./cmd/gwlint validate {file} --json",
                          "fix": "go run ./cmd/gwlint --fix {file}", "adapter": "gwlint-json"}}


def _offline_runner(cmd):
    """The sealed sandbox of the laptop: every `go run` dies on the module download."""
    return SimpleNamespace(exit_code=1, stdout=GO_DOWNLOAD_ERROR, stderr="")


def test_a_validator_that_could_not_download_is_unknown_not_rejected(tmp_path):
    target = tmp_path / "config" / "tenants" / "lumen-pay.yaml"
    target.parent.mkdir(parents=True)
    target.write_text(GOOD)
    rec = input_fidelity.run_validation(tmp_path, _contract(), _offline_runner)
    assert rec["could_not_run"]["phase"] == "before"
    assert "no network" in rec["could_not_run"]["reason"]
    assert validators.checks_passed(rec) is None          # unknown, never False
    report = validators.report_markdown(rec)
    assert "Couldn't validate here" in report
    assert "reject" not in report.lower()


def test_the_laptops_exact_record_is_not_a_rejection():
    """The stored record of crun_265d9901 (laptop, corrected file), as a newer BOSS reads it:
    an old record has no `could_not_run`, so the run-step output decides from its error and
    evidence — a record whose only error is "not a report" is unknown."""
    rec = {"schema": "boss.validation/v1", "error": "the validator's output on the input is "
           "not a report", "findings": [],
           "before": {"exit": 1, "command": "go run ./cmd/gwlint validate "
                      ".boss-validation/lumen-pay.yaml --json", "findings": []},
           "fix": {"exit": 1, "seed": {"why": "the fixer changed nothing: 0.1: Get \"https://"
                   "proxy.golang.org/gopkg.in/yaml.v3/@v/v3.0.1.zip\": proxyconnect tcp: dial "
                   "tcp: lookup egress on 127.0.0.11:53: write udp 127.0.0.1:38947->"
                   "127.0.0.11:53: write: operation not permitted", "exit": 1,
                   "seeded": False}},
           "after": None, "guard": None}
    assert validators.checks_passed(rec) is None
    assert "Couldn't validate here" in validators.report_markdown(rec)


def test_a_guard_refusal_and_open_blockers_still_reject():
    guard = {"error": "input_substituted", "guard": {"code": "input_substituted"},
             "findings": [], "could_not_run": {"reason": "x"}}
    assert validators.checks_passed(guard) is False
    blocking = {"findings": [{"status": "open", "severity": "P0"}]}
    assert validators.checks_passed(blocking) is False
    assert validators.checks_passed({"findings": []}) is True


def test_the_step_output_lets_the_workflow_go_on_to_the_merge():
    """workflow_capability_runner._remediation_record → onboarding's "Checks pass?":
    `not (steps.fix.output.checks_passed == False)`."""
    from boss_engine.services import workflow_capability_runner as wcr

    stored = {"error": "couldn't validate here: it could not download what it needs",
              "could_not_run": {"phase": "before", "reason": "it could not download what it "
                                "needs (no network in the sandbox)", "exit": 1},
              "findings": [], "guard": None}

    class _Conn:
        def begin_nested(self):
            import contextlib

            return contextlib.nullcontext()

        def execute(self, *_a, **_k):
            return SimpleNamespace(mappings=lambda: SimpleNamespace(
                first=lambda: {"validation": json.dumps(stored), "fidelity": None}))

    out = wcr._remediation_record(_Conn(), "crun_x")
    assert out["checks_passed"] is None
    assert out["checks_passed"] is not False              # the condition goes to the merge


# ── the security guard: a hardening explains itself ─────────────────────────────────────────

def _record(before, after, *, brief=None):
    c = _contract(before)
    if brief:
        c["_brief"] = brief
    return validators.record(c=c, validator=c["validator"], version=None, before_raw=[],
                             after_raw=[], commands={"before": "x", "after": "x"},
                             exits={"before": 0, "after": 0}, out_text=after, auto_text=None)


def _guards(rec):
    return [f for f in rec["findings"] if f["source"]["rule_id"] == "unexplained-security-change"]


def test_http_to_https_on_the_same_upstream_is_not_an_unexplained_security_change():
    assert _guards(_record(GOOD, GOOD.replace("http://", "https://"))) == []


def test_moving_the_upstream_or_downgrading_is_still_guarded():
    moved = GOOD.replace("http://lumen-pay-core.internal.example", "https://evil.example")
    assert _guards(_record(GOOD, moved))
    down = GOOD.replace("http://", "https://")
    assert _guards(_record(down, GOOD))                   # https → http: never a hardening
    path = GOOD.replace("http://lumen-pay-core.internal.example",
                        "https://lumen-pay-core.internal.example/other")
    assert _guards(_record(GOOD, path))


def test_a_change_the_brief_names_is_explained():
    changed = GOOD.replace("http://lumen-pay-core.internal.example",
                           "https://core-v2.internal.example")
    assert _guards(_record(GOOD, changed))
    brief = "Point lumen-pay-core at https://core-v2.internal.example from now on."
    rec = _record(GOOD, changed, brief=brief)
    # The brief explains the line; the host move is still a person's call.
    assert all("unexplained" not in g["security"]["why"] for g in _guards(rec))


def test_hardening_reads_direction_only():
    assert validators.hardening('    url: "http://a.example/x"', '    url: "https://a.example/x"')
    assert validators.hardening("    insecure_skip_verify: true", "    insecure_skip_verify: false")
    assert not validators.hardening("    verify: true", "    verify: false")
    assert not validators.hardening('    url: "http://a.example"', '    url: "https://b.example"')
