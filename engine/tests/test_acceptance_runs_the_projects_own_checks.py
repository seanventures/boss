"""BOSSAPP-1229 (AA-N) follow-ups: the Acceptance Agent runs the project's own checks as
evidence, plans from a bounded brief, and tells "couldn't check here" apart from a gap.

  A. Both live engines missed "the shipped tenant configs fail the linter" (Northgate RC-9): they
     read code and linted the examples. Now BOSS runs every check the project DECLARES
     (.boss/validators.yaml in the tree, the project's acceptance `checks`, a lint/validate
     entry point of its manifests) on every file it ships, records each run, and a failure is a
     MAJOR finding BOSS writes itself — on every engine, whatever the model says.
  B. Claude Code's plan read the whole tree (43 turns, $0.58 of lean's $0.60). The plan is now
     made from a repository brief BOSS reads, on the engine's plain completion when it has one,
     else a read-only session of at most PLAN_TURNS turns and PLAN_SHARE of the budget. The
     sealed sandbox has the standard read-only tools, the project's locked dependencies are
     installed before the seal (scripts off), and an item resting only on a command that failed
     for want of a tool reads "couldn't check here" — never MISSING.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from boss_engine.services.acceptance import checks as acc_checks
from boss_engine.services.acceptance import contract as acc_contract
from boss_engine.services.acceptance import ledger as acc_ledger
from boss_engine.services.acceptance import policy as acc_policy
from boss_engine.services.acceptance import project_checks as pc
from boss_engine.services.acceptance import session as acc_session
from boss_engine.services.acceptance import verdict as acc_verdict

from .test_bossapp_1222_acceptance_step_and_policy import (  # noqa: F401 — fixtures
    _LocalTreeSandbox, _Settings, eng, proj)

REPO = Path(__file__).resolve().parents[2]
DEMO = REPO / "examples" / "api-gateway-onboarding"


def _git_tree(root: Path) -> Path:
    for argv in (["git", "init", "-q"], ["git", "config", "user.email", "t@example.com"],
                 ["git", "config", "user.name", "T"], ["git", "add", "."],
                 ["git", "commit", "-q", "-m", "delivered"]):
        subprocess.run(argv, cwd=root, check=True)
    return root


def _tenant_tree(tmp: Path, *, declare: bool = True) -> Path:
    """The onboarding demo's tenant repo, SHIPPING a tenant file its own checker rejects."""
    root = tmp / "tenant"
    shutil.copytree(DEMO / "tenant-repo", root)
    shutil.copy(DEMO / "partner" / "lumen-pay.bad.yaml", root / "config" / "tenants" /
                "lumen-pay.yaml")
    if not declare:
        (root / ".boss" / "validators.yaml").unlink()
    return _git_tree(root)


def _sbx(root: Path) -> _LocalTreeSandbox:
    return _LocalTreeSandbox(root)


ITEMS = [{"n": 1, "id": "AC-1", "text": "Tenant configs are validated against the rules"}]


def _quiet_ask(prompts: list):
    """An engine that names NO finding at all — the check's failure must still be one."""
    def ask(prompt: str) -> dict:
        prompts.append(prompt)
        if "PLAN one line per item" in prompt:
            return {"summary": "AC-1: INSPECT tools/tenantlint.py", "cost_usd_micros": 1000}
        return {"summary": "AC-1: PARTIAL — tools/tenantlint.py:1 checks files\n"
                           "ACCEPTANCE: NOT MET", "cost_usd_micros": 1000}
    return ask


# ── A. the project's own checks ──────────────────────────────────────────────────────────────

@pytest.mark.skipif(not shutil.which("git"), reason="git is required")
def test_a_declared_validator_runs_on_every_shipped_file_and_its_failure_is_a_finding(tmp_path):
    root = _tenant_tree(tmp_path)
    prompts: list = []
    sbx = _sbx(root)
    res = acc_session.run_session(sbx, items=ITEMS, ask=_quiet_ask(prompts), title="Onboarding")
    runs = {r.check.file: r for r in res.checks.runs}
    # Every shipped file the validator applies to — not only a changed or an example one.
    assert set(runs) == {"config/tenants/lumen-pay.yaml", "config/tenants/orbit-maps.yaml"}
    assert runs["config/tenants/orbit-maps.yaml"].passed
    bad = runs["config/tenants/lumen-pay.yaml"]
    assert not bad.passed and bad.exit == 1 and bad.env_failure is None
    # Recorded like any command, and marked as the project's check.
    cmd = sbx.record.get(bad.command_id)
    assert cmd is not None and cmd.check == "tenantlint" and "lumen-pay.yaml" in cmd.cmd
    # BOSS's own finding, though the engine named none.
    assert len(res.check_findings) == 1
    line = res.check_findings[0]
    assert line.startswith("FINDING: MAJOR config/tenants/lumen-pay.yaml:1 — Shipped file "
                           "config/tenants/lumen-pay.yaml fails the project's own check "
                           "tenantlint")
    assert "problems:" in line
    # The plan and the judge both read the checks; the plan reads the brief, not the tree.
    assert "THE PROJECT'S OWN CHECKS" in prompts[0] and "THE PROJECT'S OWN CHECKS" in prompts[1]
    assert f"[{bad.command_id}] tenantlint on config/tenants/lumen-pay.yaml: FAILED" in prompts[1]
    assert "FILES (" in prompts[0] and "--- .boss/validators.yaml ---" in prompts[0]


@pytest.mark.skipif(not shutil.which("git"), reason="git is required")
def test_checks_the_project_settings_declare_run_when_the_tree_declares_none(tmp_path):
    root = _tenant_tree(tmp_path, declare=False)
    pol = acc_policy.AcceptancePolicy.from_mapping({"checks": [
        {"id": "tenantlint", "run": "python3 tools/tenantlint.py {file} --json",
         "applies_to": ["config/tenants/*.yaml"]},
        {"id": "broken", "run": "python3 x.py {file}"}]}, profile="lean")
    assert [c["id"] for c in pol.checks] == ["tenantlint"]      # no applies_to: dropped
    res = acc_session.run_session(_sbx(root), items=ITEMS, ask=None, checks=pol.checks)
    assert {r.check.source for r in res.checks.runs} == {"project settings"}
    assert len(res.check_findings) == 1


# ── A2. a failure that was already there on the base commit is not this change's ────────────

class _BaseSbx(_LocalTreeSandbox):
    """The local test sandbox, with the base commit beside it (session.prepare_base)."""

    def exec(self, command: str, *, timeout: int = 30, cwd: str = ".", replay: bool = False,
             on_base: bool = False):
        if not on_base:
            return super().exec(command, timeout=timeout, cwd=cwd, replay=replay)
        proc = subprocess.run(command.split(), cwd=str(self.base_root), capture_output=True,
                              text=True, timeout=timeout)
        return self.record.add(acc_session.Command(
            id=self.record.next_id(), cmd=command, kind="exec", argv=command.split(),
            cwd="(base commit)", exit=proc.returncode, stdout=proc.stdout[:4000],
            stderr=proc.stderr[:4000], plain=False, not_plain="ran on the base commit"))


def _history(tmp: Path, base_file, head_file) -> _BaseSbx:
    """main = the tenant repo with `base_file` as lumen-pay.yaml (None: absent); HEAD = a work
    branch that ships `head_file` (or, when equal, only touches the README)."""
    root = tmp / "tenant"
    shutil.copytree(DEMO / "tenant-repo", root)
    lp = root / "config" / "tenants" / "lumen-pay.yaml"
    if base_file is not None:
        lp.write_text(base_file)
    _git_tree(root)
    subprocess.run(["git", "branch", "-M", "main"], cwd=root, check=True)
    subprocess.run(["git", "checkout", "-q", "-b", "work"], cwd=root, check=True)
    if head_file == base_file:
        (root / "README.md").write_text("an unrelated change\n")
    else:
        lp.write_text(head_file)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "the change"], cwd=root, check=True)
    sbx = _BaseSbx(root)
    sbx.base_root, sbx.base_sha, note = acc_session.prepare_base(root, "main")
    assert sbx.base_root is not None and not note
    acc_session.protect_base(sbx.base_root, root)
    return sbx


BAD = (DEMO / "partner" / "lumen-pay.bad.yaml").read_text()
GOOD = (DEMO / "partner" / "lumen-pay.corrected.yaml").read_text()


@pytest.mark.skipif(not shutil.which("git"), reason="git is required")
def test_a_check_that_already_fails_on_the_base_is_pre_existing_not_a_finding(tmp_path):
    sbx = _history(tmp_path, BAD, BAD)
    # The base tree is the merge base, read-only to anyone but BOSS.
    assert (sbx.base_root / "config/tenants/lumen-pay.yaml").read_text() == BAD
    assert all(not (p.stat().st_mode & 0o022) for p in [sbx.base_root, *sbx.base_root.rglob("*")]
               if not p.is_symlink() and ".git" not in p.parts)
    res = acc_session.run_session(sbx, items=ITEMS, ask=None)
    bad = {r.check.file: r for r in res.checks.runs}["config/tenants/lumen-pay.yaml"]
    assert not bad.passed and bad.pre_existing and bad.base_command_id
    assert res.check_findings == []          # no MAJOR, so no follow-up build
    assert "ALREADY BROKEN before this change" in res.checks.prompt_block()
    assert sbx.record.get(bad.base_command_id).plain is False    # never evidence


@pytest.mark.skipif(not shutil.which("git"), reason="git is required")
@pytest.mark.parametrize("base_file", [None, GOOD, BAD.replace("http://", "https://")],
                         ids=["new-file-RC-9", "base-valid", "base-had-fewer-problems"])
def test_a_failure_the_change_brought_stays_major(tmp_path, base_file):
    """Northgate RC-9 (the change SHIPS a tenant file gwlint rejects) is MAJOR whatever the
    base: the file is new, the base's copy passed, or the change added a problem."""
    sbx = _history(tmp_path, base_file, BAD)
    res = acc_session.run_session(sbx, items=ITEMS, ask=None)
    bad = {r.check.file: r for r in res.checks.runs}["config/tenants/lumen-pay.yaml"]
    assert not bad.passed and not bad.pre_existing
    assert len(res.check_findings) == 1 and res.check_findings[0].startswith(
        "FINDING: MAJOR config/tenants/lumen-pay.yaml:1")


@pytest.mark.skipif(not shutil.which("git"), reason="git is required")
def test_the_sealed_sandbox_runs_a_base_comparison_in_the_base_tree_and_never_as_evidence(
        tmp_path):
    from boss_engine.services.sandbox import CommandResult

    root = _tenant_tree(tmp_path)
    base = tmp_path / "tenant.base"
    base.mkdir()
    seen: list = []

    class _Runner:
        def run(self, command, *, timeout, cwd=None):
            seen.append(cwd)
            return CommandResult(command=command, argv=command.split(), exit_code=1,
                                 duration_ms=1, timed_out=False, stdout="x", stderr="")

    sbx = acc_session.AcceptanceSandbox(root=root, head_sha="h", runner=_Runner(),
                                        base_root=base, base_sha="b")
    cmd = sbx.exec_on_base("python3 tools/tenantlint.py config/tenants/orbit-maps.yaml")
    assert seen == [str(base)] and cmd.plain is False and "base commit" in cmd.not_plain
    assert cmd.cwd == "(base commit)"
    assert acc_session.AcceptanceSandbox(root=root, head_sha="h").exec_on_base("ls") is None


def test_unsure_comparisons_stay_major():
    C = acc_session.Command
    head = C(id="E1", cmd="x", exit=1, stdout="a.yaml:3: bad")
    assert pc.fails_the_same_on_base(head, C(id="E2", cmd="x", exit=1,
                                             stdout="a.yaml:3: bad\nother: bad")) is True
    for base in (None, C(id="E2", cmd="x", exit=2, stdout="a.yaml:3: bad"),
                 C(id="E2", cmd="x", exit=1, stdout="nothing in common"),
                 C(id="E2", cmd="x", exit=127, stderr="x: command not found"),
                 C(id="E2", cmd="x", refused="not allowlisted"),
                 C(id="E2", cmd="x", exit=1, stdout="a.yaml:3: bad", timed_out=True)):
        assert pc.fails_the_same_on_base(head, base) is False


def test_manifest_lint_and_validate_entry_points_are_checks(tmp_path):
    root = tmp_path / "app"
    root.mkdir()
    (root / "package.json").write_text(json.dumps({"scripts": {"lint": "eslint .",
                                                               "test": "node --test"}}))
    (root / "Makefile").write_text("validate:\n\tpython3 v.py\nbuild:\n\ttrue\n")
    got, notes = pc.declared(root, ["package.json", "Makefile"])
    assert [c.command for c in got] == ["npm run lint", "make validate"] and not notes


def test_the_policy_step_checks_join_the_projects():
    pol = acc_policy.for_run(None, "", step_inputs={"checks": [
        {"id": "v", "run": "python3 v.py {file}", "applies_to": "*.yaml"}]})
    assert pol.checks == ({"id": "v", "run": "python3 v.py {file}", "applies_to": ["*.yaml"]},)


@pytest.mark.skipif(not shutil.which("git"), reason="git is required")
def test_the_ledger_gets_boss_s_finding_for_a_failed_project_check(eng, proj, tmp_path):
    root = _tenant_tree(tmp_path)
    build_id = f"crun_pc_{uuid.uuid4().hex[:8]}"
    spec = {"instructions": "Onboard the tenant", "acceptance_criteria": [
        "Tenant configs are validated against the rules"]}
    with eng.begin() as c:
        c.execute(text(
            "INSERT INTO code_task_runs (id, project_id, title, status, spec, finalize_ctx, state)"
            " VALUES (:id, :p, 'Onboarding', 'completed', CAST(:sp AS JSONB), CAST(:fc AS JSONB),"
            " '{}'::jsonb)"), {"id": build_id, "p": proj, "sp": json.dumps(spec),
                               "fc": json.dumps({"root_run_id": build_id})})
        acc_contract.freeze(c, project_id=proj, root_run_id=build_id,
                            sources=acc_contract.gather_sources(spec))
    prompts: list = []
    result = acc_session.run_job(
        eng, _Settings(),
        {"project_id": proj, "run_id": build_id, "lineage_root_run_id": build_id,
         "profile": "lean", "mode": "exercise", "title": "Onboarding"},
        ask=_quiet_ask(prompts), sandbox_opener=lambda *a, **k: _sbx(root))
    assert result["ok"] is True
    with eng.begin() as c:
        rows = acc_ledger.open_for(c, project_id=proj, lineage=build_id)
    titles = [r["title"] for r in rows]
    assert any(t.startswith("Shipped file config/tenants/lumen-pay.yaml fails the project's "
                            "own check tenantlint") for t in titles), titles


# ── B. couldn't check here ───────────────────────────────────────────────────────────────────

def _cmd(**kw: Any) -> acc_session.Command:
    return acc_session.Command(id=kw.pop("id", "E1"), cmd=kw.pop("cmd", "node gwlint/bin/gwlint"),
                               **kw)


def test_a_missing_tool_or_dependency_is_an_environment_failure_not_the_work():
    assert pc.env_failure(_cmd(exit=1, stderr="Error [ERR_MODULE_NOT_FOUND]: Cannot find "
                                               "package 'js-yaml' imported from /x/validator.js"))\
        == "the dependency js-yaml is not installed here"
    assert pc.env_failure(_cmd(cmd="docker compose up", exit=127)) == "docker is not installed here"
    assert pc.env_failure(_cmd(cmd="docker compose ps", refused="Executable is not allowlisted: "
                                                                "docker")) \
        == "docker is not available here"
    assert pc.env_failure(_cmd(exit=1, stderr="Cannot connect to the Docker daemon at unix://"))\
        == "docker is not available here"
    # The work's OWN file missing is the work's gap, not the sandbox's.
    assert pc.env_failure(_cmd(exit=1, stderr="Error: Cannot find module "
                                               "'/w/clone/gwlint/src/cli.js'")) is None
    assert pc.env_failure(_cmd(exit=1, stdout="3 violations")) is None
    assert pc.env_failure(_cmd(exit=0)) is None


def test_missing_resting_only_on_a_missing_tool_reads_couldnt_check(tmp_path):
    record = acc_session.CommandRecord([
        _cmd(id="E1", exit=1, stderr="Cannot find package 'js-yaml'"),
        _cmd(id="E2", cmd="node gwlint/bin/gwlint validate x.yaml", exit=1,
             stdout="SEC-UPSTREAM-002 line 4")])
    items = [{"n": 1, "id": "AC-1", "text": "gwlint exits 1 on the bad file"},
             {"n": 2, "id": "AC-2", "text": "gwlint --json"},
             {"n": 3, "id": "AC-3", "text": "compose boots"},
             {"n": 4, "id": "AC-4", "text": "the linter rejects http upstreams"}]
    reply = ("AC-1: MISSING — E1 crashed, gwlint cannot run\n"
             "AC-2: UNCHECKED — docker is not available here\n"
             "AC-3: MISSING — no compose file\n"
             "AC-4: MISSING — E2 shows the rule fires on the wrong line\n")
    got = {r["id"]: r for r in acc_verdict.parse_exercised(reply, items, root=tmp_path,
                                                           exec_log=record)}
    assert got["AC-1"]["status"] == acc_verdict.UNJUDGED and got["AC-1"]["unchecked"]
    assert got["AC-1"]["evidence"].startswith(
        "couldn't check here: the dependency js-yaml is not installed here")
    assert got["AC-2"]["status"] == acc_verdict.UNJUDGED and got["AC-2"]["unchecked"]
    assert got["AC-3"]["status"] == acc_verdict.MISSING          # no command: the agent's call
    assert got["AC-4"]["status"] == acc_verdict.MISSING          # the tool ran: a real result


def test_a_check_that_could_not_run_is_said_never_a_finding(tmp_path):
    root = tmp_path / "t"
    (root / ".boss").mkdir(parents=True)
    (root / "c.yaml").write_text("a: 1\n")
    (root / ".boss" / "validators.yaml").write_text(
        "validators:\n  - id: lint\n    applies_to: ['*.yaml']\n    run: 'node lint.js {file}'\n")
    _git_tree(root)

    class _Sbx(_LocalTreeSandbox):
        def exec(self, command, *, timeout=30, cwd=".", replay=False):
            return self.record.add(acc_session.Command(
                id=self.record.next_id(), cmd=command, exit=1,
                stderr="Error: Cannot find package 'js-yaml'"))

    res = acc_session.run_session(_Sbx(root), items=ITEMS, ask=None)
    assert res.checks.runs[0].env_failure == "the dependency js-yaml is not installed here"
    assert res.check_findings == []
    assert "COULDN'T CHECK (the dependency js-yaml" in res.checks.prompt_block()


def test_the_sealed_runner_has_the_read_only_toolset_and_nothing_that_runs_a_program(monkeypatch):
    from boss_engine.services.sandbox import SandboxError

    runner = acc_session._FencedRunner(type("S", (), {
        "sandbox_validation_allowed_commands": "node,npm"})(), "acceptance:x")
    ran: list = []
    monkeypatch.setattr(runner, "_spawn", lambda command, argv, **k: ran.append(argv) or argv)
    for ok in ("grep -n run-staging Makefile", "cat README.md", "cp a b", "ls -la config",
               "find config -name x.yaml", "node gwlint/bin/gwlint validate x"):
        runner.run(ok, timeout=5)
    assert len(ran) == 6
    for bad in ("find . -exec node -e 1 ;", "find . -delete", "bash x.sh", "env node x",
                "/bin/grep x y", "git log"):
        with pytest.raises(SandboxError):
            runner.run(bad, timeout=5)


@pytest.mark.parametrize("bad", [
    "rg --pre ./x.sh foo .", "rg --pre=./x.sh foo .", "rg --pre-glob=*.txt --pre=x foo",
    "sort --compress-program sh a b", "sort --compress-program=sh a b",
    "sort --compress-prog=sh a b", "sort -S 1 --compress=sh a",
    "find . -fprint /tmp/x", "find . -fprintf /tmp/x %p", "find . -fprint0 /tmp/x",
    "find . -fls /tmp/x", "find . -execdir id +", "find . -ok id +", "find . -okdir id +",
    "find . -exec id +", "find . -delete",
])
def test_no_read_only_tool_option_runs_a_program_in_any_spelling(monkeypatch, bad):
    """PR #436 review: options that run a program (or write where they choose) are refused in
    every spelling — `--opt value`, `--opt=value`, a GNU abbreviation."""
    from boss_engine.services.sandbox import SandboxError

    runner = acc_session._FencedRunner(type("S", (), {
        "sandbox_validation_allowed_commands": ""})(), "acceptance:x")
    monkeypatch.setattr(runner, "_spawn", lambda *a, **k: pytest.fail(f"ran {bad}"))
    with pytest.raises(SandboxError):
        runner.run(bad, timeout=5)


def test_ordinary_read_options_are_not_mistaken_for_running_a_program(monkeypatch):
    runner = acc_session._FencedRunner(type("S", (), {
        "sandbox_validation_allowed_commands": ""})(), "acceptance:x")
    ran: list = []
    monkeypatch.setattr(runner, "_spawn", lambda command, argv, **k: ran.append(argv) or argv)
    for ok in ("rg --pretty foo .", "rg -o foo .", "grep -o x y", "sort -o out.txt a",
               "find . -print", "find . -printf %p", "sort --count a", "ls -o"):
        runner.run(ok, timeout=5)
    assert len(ran) == 8


def test_locked_dependencies_are_installed_before_the_seal_with_scripts_off(tmp_path):
    def repo(path):
        path.mkdir()
        (path / "package.json").write_text('{"name": "x", "packageManager": "npm@1.0.0"}')
        (path / "package-lock.json").write_text("{}")
        (path / ".npmrc").write_text("git=./x\n")
        subprocess.run(["git", "init", "-q"], cwd=path, check=True)
        subprocess.run(["git", "add", "-A"], cwd=path, check=True)
        return path

    root = repo(tmp_path / "clone")
    calls: list = []

    def runner(argv, **kw):
        staged = sorted(p.name for p in Path(kw["cwd"]).iterdir())
        calls.append((argv, kw["env"], staged, json.loads((Path(kw["cwd"]) / "package.json")
                                                          .read_text())))
        (Path(kw["cwd"]) / "node_modules").mkdir()
        return subprocess.CompletedProcess(argv, 0, "", "")

    notes = acc_session.prepare_dependencies(root, runner=runner)
    argv, env, staged, manifest = calls[0]
    assert argv[:2] == ["npm", "ci"] and "--ignore-scripts" in argv
    assert env["npm_config_ignore_scripts"] == "true"
    # Only the manifest and the lockfile reach the install; no rc file, no packageManager.
    assert staged == ["package-lock.json", "package.json"] and "packageManager" not in manifest
    assert len(notes) == 1 and notes[0].startswith("node_modules installed from package-lock.json (")
    assert (root / "node_modules").is_dir()
    assert "/node_modules/" in (root / ".git" / "info" / "exclude").read_text()
    # Already there, or turned off: nothing runs.
    assert acc_session.prepare_dependencies(root, runner=runner) == [] and len(calls) == 1
    off = type("S", (), {"acceptance_install_deps": False})()
    assert "turned off" in acc_session.prepare_dependencies(tmp_path, off)[0]

    def failing(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", "E404")

    assert acc_session.prepare_dependencies(repo(tmp_path / "c2"), runner=failing) == [
        "npm ci failed (exit 1); node_modules was not prepared"]


# ── B. the plan is bounded ───────────────────────────────────────────────────────────────────

class _Agent:
    def __init__(self, plain: bool):
        from boss_engine.services.engine_contract import EngineCapabilities

        self.capabilities = EngineCapabilities(plain_completion=plain)
        self.calls: list = []

    def run_plain(self, prompt, **kw):
        self.calls.append(("plain", None, None))
        return {"summary": "RUN: npm test", "cost_usd_micros": 20_000}

    def run_role(self, prompt, cwd, *, read_only=False, max_turns=None, max_budget_usd=None,
                 **kw):
        assert read_only
        self.calls.append(("role", max_turns, max_budget_usd))
        return {"summary": "AC-1: HUMAN — x", "cost_usd_micros": 100_000}


@pytest.mark.parametrize("plain", [True, False])
def test_the_plan_is_one_plain_completion_or_a_short_session(eng, proj, monkeypatch, tmp_path,
                                                             plain):
    from boss_engine.config import Settings
    from boss_engine.services import code_agent

    agent = _Agent(plain)
    monkeypatch.setattr(code_agent, "make_code_agent", lambda *a, **k: agent)
    ask, lane = acc_session.engine_ask(eng, Settings(_env_file=None), project_id=proj,
                                       root=tmp_path, budget_usd=0.60, max_turns=24)
    ask("PLAN one line per item", phase="plan")
    ask("THE RECORD:", phase="judge")
    plan, judge = agent.calls
    if plain:
        assert plan[0] == "plain"
        assert judge[2] == pytest.approx(0.60 - 0.02)
    else:
        assert plan == ("role", acc_session.PLAN_TURNS, pytest.approx(0.60 * acc_session.PLAN_SHARE))
        assert judge[2] == pytest.approx(0.60 - 0.10)
    assert judge[0] == "role" and judge[1] <= 24


def test_the_brief_lists_the_files_and_reads_the_manifests_not_the_lockfiles(tmp_path):
    (tmp_path / "package.json").write_text('{"name": "x"}')
    (tmp_path / "package-lock.json").write_text("{}" * 10)
    brief = acc_session.repo_brief(tmp_path, ["package.json", "package-lock.json", "src/a.js"])
    assert "src/a.js" in brief and "--- package.json ---" in brief
    assert "package-lock.json" not in brief.split("\n", 1)[1].split("---")[0]
    big = acc_session.repo_brief(tmp_path, [f"f{i}.js" for i in range(5000)])
    assert len(big) <= acc_session.BRIEF_CAP + 200


class _SilentJudge(_Agent):
    """A judge that reads until its spend ceiling and answers nothing (Claude Code, Northgate)."""

    def run_role(self, prompt, cwd, *, read_only=False, max_turns=None, max_budget_usd=None,
                 **kw):
        self.calls.append(("role", max_turns, max_budget_usd))
        if "ANSWER NOW" in prompt:
            return {"summary": "AC-1: MISSING — E1 exit 1\nACCEPTANCE: NOT MET",
                    "cost_usd_micros": 30_000, "turns": 1}
        return {"summary": "(stopped at the session spend ceiling before finishing)",
                "cost_usd_micros": 200_000, "turns": 14, "stop_reason": "budget_cap"}

    def run_plain(self, prompt, **kw):
        self.calls.append(("plain", "ANSWER NOW" in prompt, None))
        return {"summary": "AC-1: MISSING — E1 exit 1\nACCEPTANCE: NOT MET",
                "cost_usd_micros": 40_000}


@pytest.mark.parametrize("plain", [True, False])
def test_a_judgement_that_answered_nothing_is_asked_once_to_answer_now(eng, proj, monkeypatch,
                                                                      tmp_path, plain):
    from boss_engine.config import Settings
    from boss_engine.services import code_agent

    agent = _SilentJudge(plain)
    monkeypatch.setattr(code_agent, "make_code_agent", lambda *a, **k: agent)
    ask, _ = acc_session.engine_ask(eng, Settings(_env_file=None), project_id=proj,
                                    root=tmp_path, budget_usd=0.60)
    got = ask("THE RECORD:", phase="judge")
    assert got["summary"].startswith("AC-1: MISSING")
    first, retry = agent.calls
    assert first[0] == "role"
    if plain:
        assert retry == ("plain", True, None)
        assert got["cost_usd_micros"] == 240_000
    else:
        assert retry == ("role", acc_session.ANSWER_NOW_TURNS, pytest.approx(0.40))
        assert got["cost_usd_micros"] == 230_000
    # Once only, and never when the first reply answered.
    agent.calls.clear()
    monkeypatch.setattr(agent, "run_role", lambda *a, **k: agent.calls.append("r") or {
        "summary": "AC-1: MET — evidence: E1 (exit 0) \"ok\"", "cost_usd_micros": 1})
    ask("THE RECORD:", phase="judge")
    assert agent.calls == ["r"]


@pytest.mark.skipif(not shutil.which("git"), reason="git is required")
@pytest.mark.parametrize("ship_bad", [True, False])
def test_the_scripted_engine_plays_the_acceptance_agent_from_the_record(tmp_path, monkeypatch,
                                                                        ship_bad):
    """Model-agnostic: the conformance engine answers the Acceptance Agent's own contract
    (plan, then AC-n lines from THE RECORD), so a stack run on it shows a real verdict."""
    from boss_engine.services import scripted_engine

    root = _tenant_tree(tmp_path)
    if not ship_bad:
        shutil.copy(DEMO / "partner" / "lumen-pay.corrected.yaml",
                    root / "config" / "tenants" / "lumen-pay.yaml")
        subprocess.run(["git", "commit", "-qam", "fixed"], cwd=root, check=True)
    monkeypatch.setenv("BOSS_SCRIPTED_ENGINE", "1")
    agent = scripted_engine.ScriptedEngine()
    sbx = _sbx(root)

    def ask(prompt):
        return agent.run_role(prompt, root, read_only=True)

    res = acc_session.run_session(sbx, items=ITEMS, ask=ask, title="Onboarding")
    rec = acc_verdict.parse_exercised(res.reply, ITEMS, root=root, exec_log=res.record)
    assert rec[0]["status"] == (acc_verdict.MISSING if ship_bad else acc_verdict.MET), rec
    if not ship_bad:
        assert all(r["verified"] for r in rec[0]["evidence_refs"])


def test_a_request_to_a_server_that_is_not_there_fails_in_seconds_not_its_timeout():
    """Claude Code planned six health probes on a gateway that never started; under the seal each
    one waited its whole 60 s. The request connects first (CONNECT_TIMEOUT); only a server that
    answers gets the full timeout."""
    import http.server
    import threading
    import time

    def request(url: str, timeout: int = 60) -> tuple[dict, float]:
        t0 = time.monotonic()
        got = subprocess.run(["python3", "-c", acc_session._REQUEST_SCRIPT, json.dumps(
            {"m": "GET", "u": url, "h": {}, "b": None, "t": timeout})],
            capture_output=True, text=True, timeout=timeout + 10)
        return json.loads(got.stdout.strip().splitlines()[-1]), time.monotonic() - t0

    srv = http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        ok, _ = request(f"http://127.0.0.1:{port}/")
        assert ok.get("s") == 200
    finally:
        srv.shutdown()
        srv.server_close()
    refused, took = request(f"http://127.0.0.1:{port}/healthz")
    assert refused["e"].startswith("no server listening") and took < 10
    # A dropped packet (a blackholed address stands in for the seal's DROP): seconds, not 60.
    dropped, took = request("http://10.255.255.1:9/healthz")
    assert dropped["e"].startswith("no server listening")
    assert took < acc_session.CONNECT_TIMEOUT + 5
