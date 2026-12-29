"""Tests for the reproducible in-repo CI boss/merge-gate runner (BOSSAPP-1547)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import boss_merge_gate as bmg  # noqa: E402


def _make_proc(
    cmd: Sequence[str],
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=list(cmd),
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _init_git_repo(repo: Path, files: Mapping[str, bytes | str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@boss.invalid"], cwd=repo, check=True)
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


# ---------------------------------------------------------------------------
# 1. markers check
# ---------------------------------------------------------------------------


def test_markers_passes_on_clean_tree_with_sql_and_markdown_dividers(tmp_path: Path) -> None:
    sep = "=" * 7
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            "db/schema.sql": f"-- {sep} section divider {sep}\nCREATE TABLE IF NOT EXISTS t (id TEXT);\n",
            "docs/README.md": f"Overview\n{sep}\n\nSome text.\n",
            "engine/mod.py": f"# {sep}\nx = 1\n",
            "assets/blob.bin": b"\x00\x01\x02" + (b"<" * 7) + b" HEAD\n",
        },
    )

    res = bmg.run_markers(bmg.GateConfig(repo_root=repo))
    assert res.status == "PASS"
    assert res.metadata["hit_count"] == 0
    assert res.metadata["scanned_files"] == 4


def test_markers_catches_injected_conflict_markers(tmp_path: Path) -> None:
    open_m = "<" * 7 + " HEAD"
    mid_m = "=" * 7
    close_m = ">" * 7 + " ai/codex/feature"
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            "engine/conflicted.py": f"x = 1\n{open_m}\ny = 2\n{mid_m}\ny = 3\n{close_m}\n",
            "engine/clean.py": "ok = True\n",
        },
    )

    res = bmg.run_markers(bmg.GateConfig(repo_root=repo))
    assert res.status == "FAIL"
    assert res.metadata["hit_count"] == 3
    hit_lines = [(h["path"], h["line"], h["marker"]) for h in res.metadata["hits"]]
    assert hit_lines == [
        ("engine/conflicted.py", 2, "<" * 7),
        ("engine/conflicted.py", 4, "=" * 7),
        ("engine/conflicted.py", 6, ">" * 7),
    ]


def test_markers_catches_orphan_separator_in_code_file(tmp_path: Path) -> None:
    mid_m = "=" * 7
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            "apps/api/routes.py": f"def ok():\n{mid_m}\n    return 1\n",
        },
    )
    res = bmg.run_markers(bmg.GateConfig(repo_root=repo))
    assert res.status == "FAIL"
    assert res.metadata["hit_count"] == 1
    assert res.metadata["hits"][0]["path"] == "apps/api/routes.py"


# ---------------------------------------------------------------------------
# 2. schema-x2 lexical + DB 2x apply checks
# ---------------------------------------------------------------------------


def test_schema_lint_passes_on_valid_idempotent_sql() -> None:
    sql = """
    -- Header comment with 'unmatched quote in comment
    /* Outer /* nested */ block comment */
    CREATE TABLE IF NOT EXISTS items (
      id TEXT PRIMARY KEY,
      note TEXT DEFAULT 'it''s ok'
    );
    CREATE UNIQUE INDEX IF NOT EXISTS idx_items_id ON items (id);
    DO $$
    BEGIN
      CREATE TEMP TABLE probe_tmp (x INT);
      DROP TABLE probe_tmp;
    END $$;
    DO $custom$
    BEGIN
      PERFORM 1;
    END $custom$;
    """
    report = bmg.lint_schema_sql(sql)
    assert report.ok, report.errors
    assert report.statements == 4
    assert report.dollar_blocks == 2
    assert report.do_blocks == 2


def test_schema_lint_catches_unclosed_dollar_quote_pr412_bug() -> None:
    # Single unclosed DO $$ block (missing END $$;)
    broken_eof = """
    CREATE TABLE IF NOT EXISTS items (id TEXT PRIMARY KEY);
    DO $$
    BEGIN
      IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'c1') THEN
        ALTER TABLE items ADD CONSTRAINT c1 CHECK (id <> '');
      END IF;
    """
    rep1 = bmg.lint_schema_sql(broken_eof)
    assert not rep1.ok
    assert any("unclosed dollar-quoted block $$" in e for e in rep1.errors)

    # Missing END $$; followed by another DO $$ block (swallows the next opener!)
    broken_mid = """
    DO $$
    BEGIN
      PERFORM 1;
    -- oops: missing END $$; here!

    DO $$
    BEGIN
      PERFORM 2;
    END $$;
    """
    rep2 = bmg.lint_schema_sql(broken_mid)
    assert not rep2.ok
    assert any(
        "does not end with END" in e or "unclosed dollar-quoted block" in e
        for e in rep2.errors
    )


def test_schema_lint_catches_non_idempotent_top_level_ddl() -> None:
    sql = """
    CREATE TABLE widgets (id TEXT PRIMARY KEY);
    CREATE INDEX idx_widgets_id ON widgets (id);
    """
    rep = bmg.lint_schema_sql(sql)
    assert not rep.ok
    assert any("CREATE TABLE missing IF NOT EXISTS" in e for e in rep.errors)
    assert any("CREATE INDEX missing IF NOT EXISTS" in e for e in rep.errors)


def test_schema_lint_passes_on_real_repo_schema() -> None:
    sql = (ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    rep = bmg.lint_schema_sql(sql)
    assert rep.ok, f"db/schema.sql lint errors: {rep.errors[:5]}"
    assert rep.statements > 100
    assert rep.dollar_blocks > 10


def test_schema_x2_offline_mode_skips_psql_and_labels_lexical(tmp_path: Path) -> None:
    schema = tmp_path / "schema.sql"
    schema.write_text("CREATE TABLE IF NOT EXISTS t (id TEXT);\n", encoding="utf-8")
    called: list[Sequence[str]] = []

    def fake_run(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        called.append(cmd)
        return _make_proc(cmd, 0)

    cfg = bmg.GateConfig(
        repo_root=tmp_path,
        schema_path=schema,
        database_url="postgresql://boss:secret@localhost:5432/boss_test",
        offline=True,
    )
    res = bmg.run_schema_x2(cfg, run_cmd=fake_run)
    assert res.status == "PASS"
    assert res.label == "schema-x2 (lexical)"
    assert res.mode == "lexical"
    assert called == []


def test_schema_x2_db_mode_runs_psql_exact_twice_and_redacts_password(tmp_path: Path) -> None:
    schema = tmp_path / "db" / "schema.sql"
    schema.parent.mkdir(parents=True)
    schema.write_text("CREATE TABLE IF NOT EXISTS t (id TEXT);\n", encoding="utf-8")

    log_file = tmp_path / "psql_calls.log"
    fake_psql = tmp_path / "fake_psql"
    fake_psql.write_text(
        f"#!/usr/bin/env bash\n"
        f"echo \"$*\" >> {str(log_file)!r}\n"
        f"exit 0\n",
        encoding="utf-8",
    )
    fake_psql.chmod(fake_psql.stat().st_mode | stat.S_IXUSR)

    cfg = bmg.GateConfig(
        repo_root=tmp_path,
        schema_path=schema,
        database_url="postgresql+psycopg://boss:supersecret@localhost:5432/boss_merge_gate",
        psql_bin=str(fake_psql),
    )
    res = bmg.run_schema_x2(cfg)
    assert res.status == "PASS"
    assert res.label == "schema-x2 (db x2)"
    assert res.mode == "db x2"
    assert res.metadata["db_applied"] is True
    assert len(res.metadata["passes"]) == 2
    assert "supersecret" not in res.detail
    assert "supersecret" not in json.dumps(res.to_dict())

    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert len(calls) == 2
    for call in calls:
        assert "ON_ERROR_STOP=1" in call
        assert str(schema) in call
        assert "postgresql://boss:supersecret@localhost:5432/boss_merge_gate" in call


@pytest.mark.parametrize("fail_on_pass", [1, 2])
def test_schema_x2_db_mode_fails_if_either_apply_fails(
    tmp_path: Path, fail_on_pass: int
) -> None:
    schema = tmp_path / "db" / "schema.sql"
    schema.parent.mkdir(parents=True)
    schema.write_text("CREATE TABLE IF NOT EXISTS t (id TEXT);\n", encoding="utf-8")

    call_count = 0

    def fake_run(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal call_count
        call_count += 1
        if call_count == fail_on_pass:
            return _make_proc(cmd, 3, stderr=f"ERROR: boom on pass {call_count}")
        return _make_proc(cmd, 0)

    cfg = bmg.GateConfig(
        repo_root=tmp_path,
        schema_path=schema,
        database_url="postgresql://boss:pw@localhost:5432/boss_test",
        psql_bin="/usr/bin/psql",
    )
    res = bmg.run_schema_x2(cfg, run_cmd=fake_run)
    assert res.status == "FAIL"
    assert res.label == "schema-x2 (db x2)"
    assert call_count == fail_on_pass
    assert f"pass {fail_on_pass}/2 failed" in res.detail
    assert f"boom on pass {fail_on_pass}" in res.output_tail


# ---------------------------------------------------------------------------
# 3. web-types, py3.11, and p0-tier checks
# ---------------------------------------------------------------------------


def test_web_types_uses_web_node_modules_override(tmp_path: Path) -> None:
    (tmp_path / "apps" / "web").mkdir(parents=True)
    nm = tmp_path / "shared_nm"
    tsc = nm / ".bin" / "tsc"
    tsc.parent.mkdir(parents=True)
    tsc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    tsc.chmod(tsc.stat().st_mode | stat.S_IXUSR)

    seen: list[tuple[Sequence[str], Path, Mapping[str, str] | None]] = []

    def fake_run(
        cmd: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        seen.append((cmd, cwd, env))
        return _make_proc(cmd, 0)

    cfg = bmg.GateConfig(repo_root=tmp_path, web_node_modules=nm)
    res = bmg.run_web_types(cfg, run_cmd=fake_run)
    assert res.status == "PASS"
    assert res.mode == "web-node-modules"
    assert len(seen) == 1
    assert seen[0][0] == (str(tsc.resolve()), "--noEmit")
    assert seen[0][1] == tmp_path / "apps" / "web"

    def fake_fail(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _make_proc(
            cmd,
            2,
            stdout="src/app/page.tsx(10,3): error TS2322: Type 'number' is not assignable to type 'string'.\n",
        )

    res_fail = bmg.run_web_types(cfg, run_cmd=fake_fail)
    assert res_fail.status == "FAIL"
    assert "1 TS error(s)" in res_fail.detail
    assert "TS2322" in res_fail.output_tail


def test_py311_all_subchecks_pass_and_failures_are_caught(tmp_path: Path) -> None:
    def all_pass(
        cmd: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        joined = " ".join(cmd)
        if "--version" in cmd:
            return _make_proc(cmd, 0, stdout="Python 3.11.16\n")
        if "ruff" in joined:
            return _make_proc(cmd, 0, stdout="All checks passed!\n")
        if "compileall" in joined:
            return _make_proc(cmd, 0)
        if "known_failures.py" in joined:
            return _make_proc(cmd, 0, stdout="known failures per suite: engine 0, api 0\n")
        if "identity_matrix" in joined:
            assert env is not None
            assert str(tmp_path / "engine") in env["PYTHONPATH"]
            return _make_proc(
                cmd,
                0,
                stdout="[identity] route coverage: 2562 operations, 2562 declared, 0 undeclared\n",
            )
        raise AssertionError(f"unexpected command: {cmd}")

    cfg = bmg.GateConfig(repo_root=tmp_path, python_bin="/fake/bin/python")
    res = bmg.run_py311(cfg, run_cmd=all_pass)
    assert res.status == "PASS"
    assert [s.name for s in res.subchecks] == [
        "python-version",
        "ruff",
        "compileall",
        "known-failures-check",
        "identity-matrix",
    ]

    # Failure case: Python 3.10 + 2 undeclared routes
    def old_py_and_undeclared(cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        joined = " ".join(cmd)
        if "--version" in cmd:
            return _make_proc(cmd, 0, stdout="Python 3.10.14\n")
        if "identity_matrix" in joined:
            return _make_proc(
                cmd,
                0,
                stdout="[identity] route coverage: 2562 operations, 2560 declared, 2 undeclared\n",
            )
        return _make_proc(cmd, 0)

    res_fail = bmg.run_py311(cfg, run_cmd=old_py_and_undeclared)
    assert res_fail.status == "FAIL"
    assert set(res_fail.metadata["failed_subchecks"]) == {
        "python-version",
        "identity-matrix",
    }
    assert "2 undeclared" in res_fail.detail


def test_p0_tier_invokes_test_tier_script_with_tier_and_pg_url(tmp_path: Path) -> None:
    script = tmp_path / "scripts" / "test-tier.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

    captured: list[tuple[Sequence[str], Mapping[str, str] | None]] = []

    def fake_run(
        cmd: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        captured.append((cmd, env))
        return _make_proc(cmd, 0, stdout="problems: 0\n== tier changed  (logs: /tmp/x)\n")

    old_pg = os.environ.pop("BOSS_TEST_PG_URL", None)
    try:
        cfg = bmg.GateConfig(
            repo_root=tmp_path,
            tier="changed",
            since="origin/main",
            database_url="postgresql+psycopg://boss:pw@127.0.0.1:55700/boss_merge_gate",
        )
        res = bmg.run_p0_tier(cfg, run_cmd=fake_run)
    finally:
        if old_pg is not None:
            os.environ["BOSS_TEST_PG_URL"] = old_pg

    assert res.status == "PASS"
    assert res.label == "p0-tier (changed)"
    assert captured[0][0] == ("bash", str(script), "changed", "--since", "origin/main")
    assert captured[0][1] is not None
    assert captured[0][1]["BOSS_TEST_PG_URL"] == "postgresql://boss:pw@127.0.0.1:55700"


# ---------------------------------------------------------------------------
# 4. Orchestration, filtering, JSON/Markdown reports, exit codes
# ---------------------------------------------------------------------------


def test_resolve_selected_checks_only_skip_and_errors() -> None:
    assert bmg.resolve_selected_checks(None, None) == bmg.ALL_CHECKS
    assert bmg.resolve_selected_checks("py3.11,markers", None) == ("markers", "py3.11")
    assert bmg.resolve_selected_checks(None, "web-types,p0-tier") == (
        "schema-x2",
        "markers",
        "py3.11",
    )
    with pytest.raises(ValueError, match="unknown check"):
        bmg.resolve_selected_checks("bogus", None)
    with pytest.raises(ValueError, match="no checks selected"):
        bmg.resolve_selected_checks("markers", "markers")


def test_main_writes_json_and_markdown_and_returns_nonzero_on_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            "db/schema.sql": "CREATE TABLE IF NOT EXISTS ok (id TEXT);\n",
            "apps/web/tsconfig.json": "{}\n",
            "scripts/test-tier.sh": "#!/usr/bin/env bash\nexit 0\n",
        },
    )
    nm = tmp_path / "nm"
    tsc = nm / ".bin" / "tsc"
    tsc.parent.mkdir(parents=True)
    tsc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    tsc.chmod(tsc.stat().st_mode | stat.S_IXUSR)

    def stub_runner(
        cmd: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "git":
            return bmg._default_run_cmd(cmd, cwd=cwd, env=env, timeout=timeout)
        joined = " ".join(cmd)
        if "--noEmit" in cmd:
            return _make_proc(cmd, 0)
        if "--version" in cmd:
            return _make_proc(cmd, 0, stdout="Python 3.11.16\n")
        if "identity_matrix" in joined:
            return _make_proc(cmd, 0, stdout="[identity] 0 undeclared\n")
        if "test-tier.sh" in joined:
            return _make_proc(cmd, 1, stdout="problems: 1\nNEW FAILURE: engine/tests/test_x.py::test_a\n")
        return _make_proc(cmd, 0, stdout="OK\n")

    json_path = tmp_path / "out" / "report.json"
    md_path = tmp_path / "out" / "summary.md"

    rc = bmg.main(
        [
            "--repo-root",
            str(repo),
            "--offline",
            "--web-node-modules",
            str(nm),
            "--json",
            str(json_path),
            "--markdown",
            str(md_path),
        ],
        run_cmd=stub_runner,
    )
    assert rc == 1

    stdout = capsys.readouterr().out
    assert "boss/merge-gate" in stdout
    assert "FAIL" in stdout
    assert "schema-x2 (lexical)" in stdout

    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["gate"] == "boss/merge-gate"
    assert data["ticket"] == "BOSSAPP-1547"
    assert data["status"] == "FAIL"
    assert data["exit_code"] == 1
    assert data["summary"] == {"total": 5, "passed": 4, "failed": 1, "skipped": 0}
    assert [c["name"] for c in data["checks"]] == list(bmg.ALL_CHECKS)

    md = md_path.read_text(encoding="utf-8")
    assert "## BOSS Merge Gate (`boss/merge-gate`) — **FAIL**" in md
    assert "| Check | Mode | Status | Time | Detail |" in md
    assert "### Failure Diagnostics" in md
    assert "NEW FAILURE: engine/tests/test_x.py::test_a" in md


def test_main_returns_zero_when_all_selected_checks_pass(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            "db/schema.sql": "CREATE TABLE IF NOT EXISTS ok (id TEXT);\n",
        },
    )
    json_path = tmp_path / "ok.json"
    md_path = tmp_path / "ok.md"
    rc = bmg.main(
        [
            "--repo-root",
            str(repo),
            "--offline",
            "--only",
            "markers,schema-x2",
            "--json",
            str(json_path),
            "--markdown",
            str(md_path),
        ]
    )
    assert rc == 0
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["status"] == "PASS"
    assert data["summary"] == {"total": 2, "passed": 2, "failed": 0, "skipped": 0}
    assert "## BOSS Merge Gate (`boss/merge-gate`) — **PASS**" in md_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 5. Reproducible CI template, wrapper, and docs contract
# ---------------------------------------------------------------------------


def test_ci_workflow_template_and_docs_exist_and_are_valid() -> None:
    template_path = ROOT / "docs" / "maintainers" / "ci" / "boss-merge-gate.workflow.yaml"
    docs_path = ROOT / "docs" / "maintainers" / "MERGE_GATE.md"
    wrapper_path = ROOT / "scripts" / "boss-merge-gate.sh"

    assert template_path.is_file()
    assert docs_path.is_file()
    assert wrapper_path.is_file()
    assert os.access(wrapper_path, os.X_OK)

    raw_yaml = template_path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw_yaml)
    assert parsed["name"] == "boss/merge-gate"
    job = parsed["jobs"]["merge-gate"]
    assert job["services"]["postgres"]["image"] == "pgvector/pgvector:pg16"
    steps_text = "\n".join(str(s.get("run", "")) + " " + str(s.get("with", "")) for s in job["steps"])
    assert "3.11" in steps_text
    assert "9.15.0" in steps_text
    assert "22" in steps_text    # Node 22 (4a14b4705)
    assert "./scripts/boss-merge-gate.sh" in steps_text
    assert "GITHUB_STEP_SUMMARY" in steps_text

    doc_text = docs_path.read_text(encoding="utf-8")
    for check in bmg.ALL_CHECKS:
        assert check in doc_text
    assert "make merge-gate" in doc_text
    assert "docs/maintainers/ci/boss-merge-gate.workflow.yaml" in doc_text
