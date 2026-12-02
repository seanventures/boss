"""A PROJECT'S CHECKERS GET THEIR DEPENDENCIES BEFORE THEY RUN (laptop chain, 2026-12-01).

`go run ./cmd/gwlint validate {file} --json` needed gopkg.in/yaml.v3; the build sandbox could not
reach the module proxy, so the fixer, the validator and `go vet`/`go test` all failed on a
download. BOSS now runs `go mod download` as itself, hardened, into the module cache the sandbox's
commands read — before the fixer, the validator, the agents or the suite run (the build) and
before the seal (the Acceptance session). It runs no repo code; a failure is said, never raised.
"""
from __future__ import annotations

import inspect
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from boss_engine.services import toolchain_prefetch as tp

REPO = Path(__file__).resolve().parents[2]


def test_the_download_env_is_boss_s_never_the_repo_s(tmp_path):
    source = {"PATH": "/usr/bin:/bin", "GOFLAGS": "-toolexec=/tmp/evil -mod=mod",
              "GOENV": "/repo/go.env", "GOTOOLCHAIN": "go1.99.0+auto", "GOPROXY": "http://evil",
              "GONOSUMDB": "*", "GOINSECURE": "*", "GOPRIVATE": "*", "GOWORK": "/repo/go.work",
              "ANTHROPIC_API_KEY": "sk-ant-not-real", "DATABASE_URL": "postgres://x"}
    env = tp.go_download_env(tmp_path / "w", tmp_path / "mod", source)
    assert env["GOFLAGS"] == "-mod=readonly"               # never -toolexec / -overlay / -modfile
    assert env["GOENV"] == "off" and env["GOTOOLCHAIN"] == "local" and env["GOWORK"] == "off"
    assert env["GOVCS"] == "*:off" and env["CGO_ENABLED"] == "0"
    assert env["GOPROXY"].startswith("https://proxy.golang.org")
    for name in ("GONOSUMDB", "GONOSUMCHECK", "GOPRIVATE", "GONOPROXY", "GOINSECURE"):
        assert env[name] == ""
    assert env["GOMODCACHE"] == str(tmp_path / "mod")
    assert "ANTHROPIC_API_KEY" not in env and "DATABASE_URL" not in env


def test_it_runs_go_mod_download_and_says_a_failure(tmp_path):
    (tmp_path / "go.mod").write_text("module x\n\ngo 1.21\n")
    seen = {}

    def ok(argv, **kw):
        seen.update(argv=argv, env=kw["env"], cwd=kw["cwd"])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    notes = tp.prefetch_go(tmp_path, tmp_path / "cache", runner=ok)
    assert seen["argv"] == ["go", "mod", "download"] and seen["cwd"] == str(tmp_path)
    assert notes and notes[0].startswith("go modules prefetched")

    def offline(argv, **kw):
        return SimpleNamespace(returncode=1, stdout="", stderr="dial tcp: no such host")

    notes = tp.prefetch_go(tmp_path, tmp_path / "cache", runner=offline)
    assert "go mod download failed (exit 1)" in notes[0]

    def boom(argv, **kw):
        raise OSError("no go")

    assert "could not run" in tp.prefetch_go(tmp_path, tmp_path / "cache", runner=boom)[0]
    assert tp.prefetch_go(tmp_path / "nothing-here", tmp_path / "cache", runner=ok) == []


@pytest.mark.skipif(not shutil.which("go"), reason="needs a Go toolchain")
def test_go_mod_download_runs_no_repo_code(tmp_path):
    """A repo whose code would leave a mark if anything ran it: an init(), a go:generate, a
    TestMain, a go.work, a newer toolchain line. The real `go mod download` leaves no mark."""
    repo = tmp_path / "repo"
    repo.mkdir()
    mark = tmp_path / "pwned"
    (repo / "go.mod").write_text("module example.com/x\n\ngo 1.21\n\ntoolchain go1.99.0\n")
    (repo / "main.go").write_text(
        "package main\n\nimport \"os\"\n\n//go:generate touch " + str(mark) + "\n\n"
        "func init() { os.WriteFile(\"" + str(mark) + "\", nil, 0o600) }\n\nfunc main() {}\n")
    (repo / "x_test.go").write_text(
        "package main\n\nimport (\"os\"; \"testing\")\n\nfunc TestMain(m *testing.M) {\n"
        "\tos.WriteFile(\"" + str(mark) + "\", nil, 0o600)\n}\n")
    (repo / "go.work").write_text("go 1.21\n\nuse ../elsewhere\n")
    notes = tp.prefetch_go(repo, tmp_path / "cache")
    assert not mark.exists(), notes
    assert notes and ("prefetched" in notes[0] or "failed" in notes[0])
    # Nothing in the repo changed (-mod=readonly): no go.sum written, go.mod as it was.
    assert not (repo / "go.sum").exists()
    assert "toolchain go1.99.0" in (repo / "go.mod").read_text()


def test_the_build_prefetches_into_the_sandboxes_own_module_cache(tmp_path):
    ident = SimpleNamespace(home=tmp_path / "home")
    sandbox = SimpleNamespace(_sandbox=ident)
    cache = tp.sandbox_gomodcache(sandbox)
    assert str(cache).startswith(str(tmp_path / "home")) and cache.parts[-3:] == ("go", "pkg",
                                                                                 "mod")


def test_a_build_with_declared_checkers_or_a_remediation_prefetches(tmp_path):
    assert not tp.wanted(tmp_path)
    assert tp.wanted(tmp_path, {"input": "a.yaml"})
    (tmp_path / ".boss").mkdir()
    (tmp_path / ".boss" / "validators.yaml").write_text("validators: []\n")
    assert tp.wanted(tmp_path)


def test_the_build_prefetches_before_any_check_runs():
    """governed_code_task_service: the prefetch sits before the mechanical fixer (the first
    command a remediation runs) and so before the validator, the agents and the suite."""
    from boss_engine.services import governed_code_task_service as g

    src = inspect.getsource(g)
    at = src.index("_prefetch.for_build(sandbox, root, settings)")
    assert at < src.index("_input_fidelity.seed_auto_fix(")


def test_the_acceptance_session_prefetches_go_before_the_seal(tmp_path):
    from boss_engine.services.acceptance import session

    (tmp_path / "go.mod").write_text("module x\n\ngo 1.21\n")
    calls = {}
    ident = SimpleNamespace(env=lambda _e: {"GOMODCACHE": str(tmp_path / "tmp" / "mod")})
    real = tp.prefetch_go
    try:
        tp.prefetch_go = lambda root, cache, **kw: calls.setdefault("cache", cache) and ["ok"]
        session._prefetch_go(tmp_path, ident)
    finally:
        tp.prefetch_go = real
    assert calls["cache"] == tmp_path / "tmp" / "mod"
    src = inspect.getsource(session)
    assert "_prefetch_go(root, ident, settings)" in src


def test_a_build_sandbox_needs_no_dns_its_proxy_is_an_address():
    """PR #437 review: Docker's DNS forwards any name upstream (the compose network is not
    internal), so a sandbox lookup is a channel out. The fence is unchanged (no rule matches
    Docker's DNAT-ed resolver port), and the one name a build needs, its egress proxy, is
    resolved by BOSS and handed over as an address."""
    from boss_engine.services.sandbox_identity import proxy_by_address

    text = (REPO / "scripts" / "sandbox" / "entrypoint.sh").read_text()
    assert "--ctorigdstport" not in text
    assert "iptables -A BOSS_SEALED -d 127.0.0.11/32 -j REJECT" in text

    def fake(host, port, *a):
        assert host == "egress"
        return [(2, 1, 6, "", ("172.18.0.5", port))]

    assert proxy_by_address("http://egress:8091", resolve=fake) == "http://172.18.0.5:8091"
    assert proxy_by_address("http://10.0.0.2:8091", resolve=fake) == "http://10.0.0.2:8091"
    assert proxy_by_address("http://u:p@egress:8091", resolve=fake) == "http://u:p@172.18.0.5:8091"

    def broken(*a):
        raise OSError("no resolver")

    assert proxy_by_address("http://egress:8091", resolve=broken) == "http://egress:8091"
    subprocess.run(["sh", "-n", str(REPO / "scripts" / "sandbox" / "entrypoint.sh")], check=True)
