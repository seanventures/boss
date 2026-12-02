"""P0 (laptop chain 2026-12-02): a follow-up build of the corrected tenant file rewrote the
partner's correct CORS (`https://dashboard.lumenpay.example` with credentials) to
`allow_origins: ["*"]`. No agent change may loosen a security setting the input had unless the
brief asks for it — refused IN THE BUILD (the check and every commit), not flagged at merge."""
import inspect
from pathlib import Path

import pytest

from boss_engine.services import governed_code_task_service as g
from boss_engine.services import input_fidelity as fi
from boss_engine.services import security_loosening as sl
from boss_engine.services import validators as v

FIX = Path(__file__).parent / "fixtures" / "video2_round3"
INPUT = (FIX / "input.yaml").read_text()
LAPTOP_OUT = (FIX / "followup_out.yaml").read_text()
TARGET = "config/tenants/lumen-pay.yaml"


def test_the_laptop_followup_is_a_loosening_and_is_put_back():
    found = sl.loosenings(INPUT, LAPTOP_OUT, TARGET)
    assert [f["key"] for f in found] == ["routes.path=/v1/payments.cors.allow_origins"]
    text, refused = sl.refuse(INPUT, LAPTOP_OUT, TARGET)
    assert refused and 'allow_origins: ["https://dashboard.lumenpay.example"]' in text
    assert "allow_credentials: true" in text
    # Its other changes (the tenant rate limit, the quoted path) stay.
    assert "rate_limit:\n  rps: 50" in text and '- path: "/v1/payments"' in text
    assert sl.loosenings(INPUT, text, TARGET) == []


@pytest.mark.parametrize("key,old,new", [
    (("routes", "p", "cors", "allow_origins"), ["https://a"], ["*"]),
    (("routes", "p", "cors", "allow_origins"), ["https://a"], ["https://a", "https://b"]),
    (("cors", "allow_credentials"), False, True),
    (("upstreams", "core", "url"), "https://h/x", "http://h/x"),
    (("tls", "insecure_skip_verify"), False, True),
    (("routes", "p", "rate_limit", "rps"), 10, 100),
    (("routes", "p", "max_body_bytes"), 65536, 10485760),
    (("routes", "p", "auth", "type"), "jwt", "none"),
    (("routes", "p", "auth", "scopes"), ["a", "b"], ["a"])])
def test_each_class_of_loosening(key, old, new):
    assert sl.loosens(key, old, new)


@pytest.mark.parametrize("key,old,new", [
    (("routes", "p", "cors", "allow_origins"), ["*"], ["https://a"]),
    (("cors", "allow_credentials"), True, False),
    (("upstreams", "core", "url"), "http://h/x", "https://h/x"),
    (("routes", "p", "rate_limit", "rps"), 100, 10),
    (("routes", "p", "auth", "api_key"), "inline", None)])
def test_tightening_is_never_a_loosening(key, old, new):
    assert not sl.loosens(key, old, new, removed=new is None)


def test_removing_a_whole_route_or_an_inline_secret_is_not_a_loosening():
    bad = ('routes:\n  - path: /v1/a\n    auth:\n      type: jwt\n      api_key: "x"\n'
           '  - path: /v1/admin\n    auth:\n      type: jwt\n    rate_limit:\n      rps: 5\n')
    good = 'routes:\n  - path: /v1/a\n    auth:\n      type: jwt\n'
    assert sl.loosenings(bad, good, "t.yaml") == []


def test_a_secret_ref_replaced_by_an_inline_value_is_a_loosening():
    a = "auth:\n  type: jwt\n  api_key_ref: secret://x/y\n"
    b = "auth:\n  type: jwt\n  api_key: abc123\n"
    assert any("inline" in f["why"] for f in sl.loosenings(a, b, "t.yaml"))


def test_a_brief_that_asks_for_it_is_kept():
    brief = "Lumen Pay's dashboard is public: allow any origin for /v1/payments (allow_origins)."
    assert sl.loosenings(INPUT, LAPTOP_OUT, TARGET, brief) == []


def test_the_build_enforces_it_at_the_check_and_at_every_commit(tmp_path):
    (tmp_path / "config" / "tenants").mkdir(parents=True)
    (tmp_path / TARGET).write_text(LAPTOP_OUT)
    c = {"output": TARGET, "_input_text": INPUT, "_brief": "Fix the file."}
    refused = fi.enforce_no_loosening(tmp_path, c)
    assert refused and "dashboard.lumenpay.example" in (tmp_path / TARGET).read_text()
    text, loosened = fi.guard_security_loosening(c, LAPTOP_OUT)
    assert loosened and '"*"' not in text
    src = inspect.getsource(g._autofix_commit_guard)
    assert "guard_security_loosening" in src
    assert "enforce_no_loosening" in inspect.getsource(g._fidelity_check)


def test_the_report_says_the_setting_was_kept():
    rec = {"findings": [], "target": TARGET, "validator": {"id": "gwlint"},
           "security_refused": [{"key": "cors.allow_origins", "why": "a wildcard origin"}]}
    assert "Kept the input's security settings" in v.report_markdown(rec)


# ── PR #439 review: every spelling of a setting; a request names the setting it loosens ──────

import pytest  # noqa: E402

from boss_engine.services import security_loosening as _sl  # noqa: E402


@pytest.mark.parametrize("before,after", [
    ('cors:\n  allowOrigins: ["https://a.example"]\n', 'cors:\n  allowOrigins: ["*"]\n'),
    ('cors:\n  origin: "https://a.example"\n', 'cors:\n  origin: "*"\n'),
    ('cors:\n  allow-origins: ["https://a.example"]\n', 'cors:\n  allow-origins: ["*"]\n'),
    ('cors:\n  allowCredentials: false\n', 'cors:\n  allowCredentials: true\n'),
    ('rateLimit:\n  rps: 10\n', 'rateLimit:\n  rps: 1000\n'),
    ('route:\n  maxBodyBytes: 1024\n', 'route:\n  maxBodyBytes: 99999999\n'),
    ('auth:\n  apiKeyRef: "secret://x/y"\n', 'auth:\n  apiKey: "sk_live_abcdef"\n'),
])
def test_camel_kebab_and_singular_spellings_are_the_same_setting(before, after):
    assert _sl.loosenings(before, after, "t.yaml"), (before, after)


WILD = ('cors:\n  allow_origins: ["https://a.example"]\n', 'cors:\n  allow_origins: ["*"]\n')


@pytest.mark.parametrize("brief", [
    "Check the origin header in the logs. Increase the timeout to 5s.",
    "The origin team asked us to increase test coverage.",
    "Raise the rate limit to 100.",                 # names another setting
])
def test_a_stray_word_never_unlocks_a_wildcard(brief):
    assert _sl.loosenings(*WILD, "t.yaml", brief=brief)


@pytest.mark.parametrize("brief", ["Allow any origin for this tenant.",
                                   "Use a wildcard origin; the partner serves many sites."])
def test_a_sentence_that_asks_for_that_setting_does(brief):
    assert _sl.loosenings(*WILD, "t.yaml", brief=brief) == []


def test_a_limit_request_unlocks_only_limits():
    before, after = 'rate_limit:\n  rps: 10\n', 'rate_limit:\n  rps: 100\n'
    assert _sl.loosenings(before, after, "t.yaml", brief="Raise the rate limit to 100.") == []
    assert _sl.loosenings(*WILD, "t.yaml", brief="Raise the rate limit to 100.")


def test_an_inlined_secret_is_never_unlocked_by_a_brief():
    before, after = 'auth:\n  api_key_ref: "secret://x/y"\n', 'auth:\n  api_key: "abc12345"\n'
    assert _sl.loosenings(before, after, "t.yaml", brief="Allow any origin; inline the key.")
