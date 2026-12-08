"""THE `.boss/` FILES ARE CHECKED BEFORE A RUN (BOSSAPP-1593, gap 8).

There was no way to check a gateway repository's `.boss/validators.yaml`, rulesets and contract
tests before starting "Onboard a config file": a validators file that did not parse was only
logged mid-run, a `run` the sandbox refuses failed at the checker step, a ruleset name with no
file silently changed every severity. Now:

  POST /v1/projects/{id}/onboarding/check   (`boss check-onboarding [PATH]`)

reads the files a working copy sends (or the project's default branch) with the SAME readers a
run uses and this install's sandbox allowlist, and the project's config targets, and reports
each problem with its fix. It runs nothing. The guide's own templates pass.
"""
from __future__ import annotations

import importlib.util
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from boss_engine.config import Settings
from boss_engine.services import onboarding_check as oc

REPO = Path(__file__).resolve().parents[3]
HOME = "boss-dogfood"
TOKEN = "boss_pat_test_only_not_a_real_token"
ROUTE = f"/v1/projects/{HOME}/onboarding/check"

# The guide's templates (docs/community/ONBOARD_PARTNER_CONFIGS.md, step 2).
VALIDATORS = """validators:
  - id: partner-lint
    applies_to: ["config/partners/*.yaml"]
    run: "python3 tools/partner_lint.py {file}"
    ruleset: gateway
"""
RULESET = """ruleset: gateway
version: 1
validator: partner-lint
rules:
  no-inlined-secrets: {severity: P0, autofix: never}
  auth-required: {severity: P0, autofix: human}
  rate-limit-required: {severity: P1, autofix: agent, guide: "Add rate_limit."}
"""
CASES = """cases:
  - name: the gateway is healthy
    method: GET
    path: /healthz
    expect_status: 200
  - name: a protected route refuses a request with no token
    method: GET
    path: /v1/accounts
    expect_status: [401, 403]
"""
GOOD = {".boss/validators.yaml": VALIDATORS, ".boss/rulesets/gateway.yaml": RULESET,
        ".boss/contract_tests.yaml": CASES}
TREE = ["tools/partner_lint.py", "config/partners/existing.yaml", *GOOD]
TARGETS = [{"id": "t1", "app_name": "Gw", "environment": "staging",
            "health_url": "https://192.0.2.10:8443/readyz"},
           {"id": "t2", "app_name": "Gw", "environment": "production",
            "health_url": "https://192.0.2.20:8443/readyz"}]


def _check(files=GOOD, *, paths=TREE, targets=TARGETS, allowed=None):
    settings = Settings(**({"BOSS_SANDBOX_VALIDATION_ALLOWED_COMMANDS": allowed} if allowed
                           else {}))
    return oc.check(files, settings=settings, paths=paths, targets=targets)


def _levels(report, level):
    return [p["message"] for p in report["problems"] if p["level"] == level]


def test_the_guides_templates_pass():
    report = _check()
    assert report["ok"] is True, report["problems"]
    assert report["validators"] == ["partner-lint"]
    assert report["rulesets"][0]["p0"] == ["auth-required", "no-inlined-secrets"]
    assert report["contract_cases"] == 2
    assert not _levels(report, "error") and not _levels(report, "warning")


def _guide_yaml_blocks():
    import re
    guide = (REPO / "docs/community/ONBOARD_PARTNER_CONFIGS.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```yaml\n(.*?)```", guide, re.S)
    first = {b.split(":", 1)[0]: b for b in reversed(blocks)}
    return guide, first


def test_the_guide_on_disk_passes_and_names_the_check():
    """The templates as the guide prints them (not a copy) pass, and the guide names the check
    a reader runs before a run: the CLI, its --default-branch form and the endpoint."""
    guide, blocks = _guide_yaml_blocks()
    files = {".boss/validators.yaml": blocks["validators"],
             ".boss/rulesets/gateway.yaml": blocks["ruleset"],
             ".boss/contract_tests.yaml": blocks["cases"]}
    report = _check(files, paths=["tools/partner_lint.py", "config/partners/x.yaml", *files])
    assert report["ok"] is True, report["problems"]
    assert not _levels(report, "error") and not _levels(report, "warning")
    for words in ("boss check-onboarding", "--default-branch",
                  "POST /v1/projects/{id}/onboarding/check", "onboard_config_file",
                  "api_gateway_onboarding__retired", "BOSS_CONFIG_TARGET_DIRS",
                  "/var/lib/boss/config-targets/", "BOSS_GITHUB_PRIVATE_SERVERS",
                  "BOSS_SANDBOX_VALIDATION_ALLOWED_COMMANDS", "BOSS_CONFIG_RELOAD_URLS"):
        assert words in guide, words


def _flags(parser):
    """Every option string an argparse parser (and its subparsers) accepts."""
    import argparse
    out = set()
    for action in parser._actions:
        out.update(action.option_strings)
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                out |= _flags(sub)
    return out


def _script(name):
    spec = importlib.util.spec_from_file_location(
        f"_guide_{name}", REPO / "scripts/install" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_flag_the_guide_uses_exists_in_the_cli():
    """The guide's `boss check-onboarding` and `boss targets` flags are the CLIs' own."""
    guide, _ = _guide_yaml_blocks()
    check = _flags(_script("boss_check_onboarding").parser())
    targets = _flags(_script("boss_targets").parser())
    for flag in ("--project", "--default-branch", "--json"):
        assert flag in guide and flag in check, flag
    for flag in ("--project", "--app", "--env", "--dir", "--health-url", "--reload-url",
                 "--host", "--json"):
        assert flag in targets, flag
    for flag in ("--app", "--env", "--dir", "--health-url", "--reload-url", "--host"):
        assert flag in guide, flag
    assert "boss targets hosts" in guide and "hosts" in _script("boss_targets").parser() \
        ._subparsers._group_actions[0].choices


def test_a_validators_file_that_does_not_parse_is_an_error_with_its_line():
    report = _check({**GOOD, ".boss/validators.yaml": "validators:\n  - id: x\n    run: [a\n"})
    assert report["ok"] is False
    (said,) = _levels(report, "error")
    assert "does not parse (line" in said


@pytest.mark.parametrize("run,words", [
    ("mylinter {file}", "Executable is not allowlisted: mylinter"),
    ("python3 tools/partner_lint.py {file} | tee out", "shell syntax"),
    ("bash -c 'lint {file}'", "Executable is not allowlisted: bash"),
])
def test_a_run_the_sandbox_refuses_is_an_error(run, words):
    report = _check({**GOOD, ".boss/validators.yaml": VALIDATORS.replace(
        "python3 tools/partner_lint.py {file}", run)})
    assert any(words in m for m in _levels(report, "error")), report["problems"]


def test_a_program_the_operator_allowed_passes():
    report = _check({**GOOD, ".boss/validators.yaml": VALIDATORS.replace(
        "python3 tools/partner_lint.py {file}", "mylinter {file}")},
        allowed="python3,mylinter")
    assert report["ok"] is True, report["problems"]


def test_a_missing_script_a_missing_ruleset_and_a_broken_ruleset_are_errors():
    missing_script = _check(paths=["config/partners/x.yaml", *GOOD])
    assert any("tools/partner_lint.py, which is not in the repository" in m
               for m in _levels(missing_script, "error"))
    no_ruleset = _check({k: v for k, v in GOOD.items() if "rulesets" not in k})
    assert any("rulesets/gateway.yaml is not there" in m for m in _levels(no_ruleset, "error"))
    broken = _check({**GOOD, ".boss/rulesets/gateway.yaml": "ruleset: gateway\nrules:\n  a: {severity: P7}\n"})
    assert any("severity must be one of" in m for m in _levels(broken, "error"))


def test_contract_tests_with_a_url_or_a_bad_case_are_errors():
    with_url = _check({**GOOD, ".boss/contract_tests.yaml":
                       "cases:\n  - name: x\n    url: https://elsewhere.example/\n"})
    assert any("give a `path`" in m for m in _levels(with_url, "error"))
    bad_status = _check({**GOOD, ".boss/contract_tests.yaml":
                         "cases:\n  - name: x\n    path: /a\n    expect_status: ok\n"})
    assert any("is not an HTTP status" in m for m in _levels(bad_status, "error"))


def test_missing_files_and_targets_are_warnings_and_a_loopback_target_is_an_error():
    bare = _check({}, paths=None, targets=[])
    assert bare["ok"] is True
    warned = " ".join(_levels(bare, "warning"))
    assert "no checker" in warned and "no contract tests" in warned
    assert "no staging config target" in warned and "no production config target" in warned
    loop = _check(targets=[{**TARGETS[0], "health_url": "http://localhost:8443/readyz"},
                           TARGETS[1]])
    assert loop["ok"] is False
    assert any("loopback" in m and "host.docker.internal" in m for m in _levels(loop, "error"))


def test_only_boss_files_are_accepted():
    with pytest.raises(oc.OnboardingCheckError) as refused:
        oc.check_project(None, Settings(), HOME, files={"src/app.py": "x"})
    assert refused.value.status == 422


# ── the route ─────────────────────────────────────────────────────────────────────────────────

def test_the_route_checks_the_files_a_working_copy_sends(client, monkeypatch):
    monkeypatch.setattr(oc, "config_targets", lambda c, p: TARGETS)
    answer = client.post(ROUTE, json={"files": GOOD, "paths": TREE})
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["ok"] is True and body["source"] == "your files"
    bad = client.post(ROUTE, json={"files": {**GOOD, ".boss/validators.yaml": "validators: ["}})
    assert bad.status_code == 200 and bad.json()["ok"] is False


def test_the_route_reads_the_default_branch_when_no_files_are_sent(client, monkeypatch):
    monkeypatch.setattr(oc, "config_targets", lambda c, p: TARGETS)
    monkeypatch.setattr(oc, "read_project", lambda c, s, p: (GOOD, TREE, "the default branch (main)"))
    body = client.post(ROUTE, json={}).json()
    assert body["ok"] is True and body["source"] == "the default branch (main)"

    def no_repo(c, s, p):
        raise oc.OnboardingCheckError(422, "This project has no repository yet.")

    monkeypatch.setattr(oc, "read_project", no_repo)
    refused = client.post(ROUTE, json={})
    assert refused.status_code == 422 and "no repository" in refused.json()["message"]


def test_the_route_refuses_another_file_and_an_extra_field(client):
    assert client.post(ROUTE, json={"files": {"src/x.py": "x"}}).status_code == 422
    assert client.post(ROUTE, json={"files": GOOD, "run": True}).status_code == 422


# ── the CLI ───────────────────────────────────────────────────────────────────────────────────

def _cli():
    spec = importlib.util.spec_from_file_location(
        "boss_check_onboarding", REPO / "scripts/install/boss_check_onboarding.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def stand_in(monkeypatch):
    seen: list[dict] = []
    answer = {"report": {"ok": True, "source": "your files", "problems": [], "validators": ["v"],
                         "rulesets": [], "contract_cases": 1, "targets": []}}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            seen.append({"path": self.path, "auth": self.headers.get("Authorization"),
                         "body": json.loads(self.rfile.read(length) or b"{}")})
            data = json.dumps(answer["report"]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("BOSS_RUNS_API", f"http://127.0.0.1:{server.server_port}")
    yield seen, answer
    server.shutdown()


def test_the_cli_sends_a_working_copys_boss_files_and_its_file_list(stand_in, tmp_path, capsys):
    seen, _ = stand_in
    for rel, text in GOOD.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools/partner_lint.py").write_text("print('{}')\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/secret.env").write_text("NOT_SENT=1\n")
    code = _cli().main([str(tmp_path), "--project", "prj_1"], stdin=io.StringIO(TOKEN + "\n"))
    assert code == 0
    (call,) = seen
    assert call["path"] == "/v1/projects/prj_1/onboarding/check"
    assert call["auth"] == f"Bearer {TOKEN}"
    assert set(call["body"]["files"]) == set(GOOD)          # only the .boss/ files' text
    assert "tools/partner_lint.py" in call["body"]["paths"]
    assert "NOT_SENT" not in json.dumps(call["body"])
    out = capsys.readouterr().out
    assert "Ready" in out and TOKEN not in out


def test_the_cli_says_each_problem_with_its_fix_and_exits_1(stand_in, tmp_path, capsys):
    seen, answer = stand_in
    answer["report"] = {"ok": False, "source": "the default branch (main)", "validators": [],
                        "rulesets": [], "contract_cases": 0, "targets": [],
                        "problems": [{"level": "error", "file": ".boss/validators.yaml",
                                      "message": ".boss/validators.yaml does not parse (line 2, column 3)",
                                      "fix": "Fix the file."}]}
    code = _cli().main(["--default-branch", "--project", "prj_1"], stdin=io.StringIO(TOKEN + "\n"))
    assert code == 1
    assert seen[0]["body"] == {}                              # the default branch: no files
    out = capsys.readouterr().out
    assert "does not parse (line 2, column 3)" in out and "Fix: Fix the file." in out
    assert "Not ready" in out


def test_the_cli_needs_a_project_and_boss_files(tmp_path, capsys):
    assert _cli().main([str(tmp_path)], stdin=io.StringIO(TOKEN + "\n")) == 2
    assert _cli().main([str(tmp_path), "--project", "p"], stdin=io.StringIO(TOKEN + "\n")) == 1
    assert "no .boss/validators.yaml" in capsys.readouterr().err


# ── security review of PR #484 ─────────────────────────────────────────────────────────────────

def test_the_cli_refuses_a_missing_path_and_a_symlinked_boss_folder(tmp_path, capsys):
    assert _cli().main([str(tmp_path / "nowhere"), "--project", "p"],
                       stdin=io.StringIO(TOKEN + "\n")) == 2
    assert "is not a folder" in capsys.readouterr().err
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "rulesets").mkdir(parents=True)
    (elsewhere / "validators.yaml").write_text(VALIDATORS)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".boss").symlink_to(elsewhere)
    assert _cli().main([str(repo), "--project", "p"], stdin=io.StringIO(TOKEN + "\n")) == 1
    assert "is a symlink" in capsys.readouterr().err


def test_the_route_caps_each_path(client):
    assert client.post(ROUTE, json={"files": GOOD, "paths": ["x" * 1025]}).status_code == 422
