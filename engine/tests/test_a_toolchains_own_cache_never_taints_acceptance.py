"""A TOOLCHAIN'S OWN CACHE NEVER TAINTS AN ACCEPTANCE SESSION; ANY OTHER WRITE STILL DOES
(laptop practice run 10, wfr_f13ad473: "Not accepted · 9 gaps", all nine false).

`go run ./cmd/gwlint validate …` (the repository's own checker) filled Go's build cache in the
session's TMPDIR and wrote Go's telemetry counters under ~/.config; the session read both as a
code-writing command changing files outside the tracked tree, and every later command's evidence
— gwlint's `violations: []` — was refused. These hold:

  * a toolchain run by name (go, npm, pnpm, yarn, pip, cargo, mvn, gradle) may ADD entries to its
    own caches (sandbox_identity puts them in TMPDIR) without tainting the session;
  * the same toolchain REWRITING an existing cache entry taints (a planted build output must
    displace the real one), and so does any write it makes elsewhere in HOME or TMPDIR;
  * any other program writing into a cache taints (it is not the toolchain filling its cache);
  * Go's telemetry is off before the seal, and npm/pip/.NET are told not to write update checks;
  * the verdict says what the tainting command changed, in words.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from boss_engine.services.acceptance import session as asn
from boss_engine.services.acceptance import verdict as av
from boss_engine.services.sandbox import CommandResult


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture()
def world(tmp_path: Path):
    src = tmp_path / "origin"
    src.mkdir()
    _git(src, "init", "-q", "-b", "main")
    _git(src, "config", "user.email", "t@example.invalid")
    _git(src, "config", "user.name", "t")
    (src / "cmd" / "gwlint").mkdir(parents=True)
    (src / "cmd" / "gwlint" / "main.go").write_text("package main\nfunc main() {}\n")
    (src / "go.mod").write_text("module x\n\ngo 1.21\n")
    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "one")
    work = tmp_path / "acc"
    work.mkdir()
    root = work / "clone"
    asn._git(["clone", "--quiet", "--no-hardlinks", str(src), str(root)], work)
    asn._cut_remotes(root)
    home, tmp = tmp_path / "home", tmp_path / "tmp"
    gocache = tmp / ".cache" / "go-build"
    gocache.mkdir(parents=True)
    home.mkdir()
    return root, home, tmp, gocache


class _Runner:
    """Plays each command's file effects (no real toolchain needed): `go run` adds a cache
    entry, or rewrites one, or writes in HOME; `python3 plant.py` writes into the cache."""

    def __init__(self, effects):
        self.effects = effects

    def run(self, command: str, *, timeout: int, cwd=None):
        for path, content in self.effects.get(command, ()):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(content)
        time.sleep(0.01)
        return CommandResult(command=command, argv=command.split(), exit_code=0, duration_ms=1,
                             timed_out=False, stdout='{"violations": []}', stderr="")


def _sandbox(root: Path, home: Path, tmp: Path, gocache: Path, effects) -> asn.AcceptanceSandbox:
    return asn.AcceptanceSandbox(root=root, head_sha=asn._git(["rev-parse", "HEAD"], root),
                                 runner=_Runner(effects), watch=(home, tmp),
                                 tool_caches=(str(gocache),))


#: A toolchain call that is not a plain call into the work (it fetches): watched with HOME and
#: TMPDIR, where the caches are. (The checker's own `go run` is a plain call: watched for writes
#: outside the clone and its TMPDIR — Go's telemetry in ~/.config was what tainted run 10.)
CHECK = "go mod download"
AGAIN = "go run ./cmd/gwlint validate config/b.yaml --json"


def test_a_toolchain_filling_its_own_cache_does_not_taint(world):
    root, home, tmp, gocache = world
    sbx = _sandbox(root, home, tmp, gocache, {
        CHECK: [(gocache / "ab" / "ab12-a", "action"), (gocache / "cd" / "cd34-d", "out")],
        AGAIN: [(gocache / "ef" / "ef56-a", "action")]})
    first = sbx.exec(CHECK)
    second = sbx.exec(AGAIN)
    assert first.plain is False, "a fetch is not a plain call: its writes are watched"
    assert second.tainted_by is None and sbx.tainted_by is None


def test_a_toolchain_rewriting_a_cache_entry_taints(world):
    root, home, tmp, gocache = world
    (gocache / "ab").mkdir()
    (gocache / "ab" / "ab12-a").write_text("the real build")
    sbx = _sandbox(root, home, tmp, gocache, {CHECK: [(gocache / "ab" / "ab12-a", "planted")]})
    sbx.exec(CHECK)
    after = sbx.exec(AGAIN)
    assert after.tainted_by == "E1"
    assert "rewrote an existing tool-cache entry" in sbx.tainted_why
    assert "/" not in sbx.tainted_why.split("(", 1)[1].split(" in ")[0][:2]


def test_any_other_write_still_taints(world):
    root, home, tmp, gocache = world
    for cmd, path in ((CHECK, home / ".flag"),                         # the toolchain, in HOME
                      ("python3 plant.py", gocache / "zz" / "zz-a")):   # not a toolchain
        sbx = _sandbox(root, home, tmp, gocache, {cmd: [(path, "x")]})
        sbx.exec(cmd)
        after = sbx.exec(AGAIN)
        assert after.tainted_by == "E1", cmd
        assert "changed files outside the tracked tree" in sbx.tainted_why
        path.unlink()


def test_the_verdict_says_what_the_earlier_command_changed():
    cmd = asn.Command(id="E2", cmd="make check", kind="exec", argv=["make", "check"], exit=0,
                      plain=True, tree_dirty=False, tainted_by="E1",
                      tainted_why="changed files outside the tracked tree (.flag in the "
                                  "session's HOME or temp)")
    why = av.manufactured(cmd)
    assert why and "(E1)" in why and ".flag in the session's HOME or temp" in why


def test_tools_write_no_state_into_home(tmp_path):
    notes = asn.quiet_tool_state(tmp_path)
    assert notes == []
    assert (tmp_path / ".config" / "go" / "telemetry" / "mode").read_text().strip() == "off"
    from boss_engine.services import sandbox_identity

    src = Path(sandbox_identity.__file__).read_text()
    for name in ("NPM_CONFIG_UPDATE_NOTIFIER", "PIP_DISABLE_PIP_VERSION_CHECK",
                 "YARN_CACHE_FOLDER", "npm_config_store_dir"):
        assert name in src


def test_the_cache_dirs_come_from_the_sessions_environment():
    env = {"GOCACHE": "/t/.cache/go-build", "GOMODCACHE": "/t/go/pkg/mod",
           "npm_config_cache": "/t/.npm", "PIP_CACHE_DIR": "/t/.cache/pip",
           "MAVEN_OPTS": "-Dmaven.repo.local=/t/.m2", "XDG_CACHE_HOME": "/t/.cache",
           "HOME": "/h"}
    dirs = asn.tool_cache_dirs(env)
    assert "/t/.cache/go-build" in dirs and "/t/.m2" in dirs and "/t/.npm" in dirs
    assert "/t/.cache" not in dirs, "a general cache dir is not a toolchain's own"
    assert asn.tool_invocation(["go", "run", "."]) and not asn.tool_invocation(["./go"])
    assert not asn.tool_invocation(["python3", "plant.py"])
    assert os.sep not in "go"


# ── review of #450: only building, testing and fetching the clone; never a cached test ───────

@pytest.mark.parametrize("command,exempt", [
    ("go build ./...", True), ("go test ./...", True), ("go vet ./...", True),
    ("go list ./...", True), ("go run ./cmd/gwlint validate x.yaml", True),
    ("go mod download", True), ("npm ci", True), ("npm install", True), ("npm test", True),
    ("npm run lint", True), ("pnpm install", True), ("yarn test", True),
    ("pip install -r requirements.txt", True), ("pip download -d d x", True),
    ("cargo test", True), ("mvn -q test", True), ("gradle build", True),
    ("npm exec planter", False), ("npx planter", False), ("pnpm dlx planter", False),
    ("yarn dlx planter", False), ("yarn exec planter", False), ("go run /tmp/x", False),
    ("go run example.com/x@latest", False), ("go build ../other", False),
    ("go generate ./...", False), ("go test example.com/x@v1", False),
    ("npm install left-pad", False), ("pip install ./local", False), ("pip install -e .", False),
    ("pip install -r /etc/reqs.txt", False), ("mvn exec:java", False), ("gradle run", False),
    ("cargo run", False), ("./gradlew build", False)])
def test_only_building_testing_and_fetching_the_clone_is_exempt(command, exempt):
    assert asn.tool_invocation(command.split()) is exempt, command


@pytest.mark.parametrize("planter", ["npm exec planter", "pnpm dlx planter", "go run /tmp/x"])
def test_an_exec_style_child_writing_a_cache_entry_taints(world, planter):
    root, home, tmp, gocache = world
    sbx = _sandbox(root, home, tmp, gocache, {planter: [(gocache / "ab" / "ab12-a", "ok")]})
    sbx.exec(planter)
    after = sbx.exec(AGAIN)
    assert after.tainted_by == "E1", planter
    assert "changed files outside the tracked tree" in sbx.tainted_why


def test_go_test_evidence_never_comes_from_the_test_cache():
    cached = asn.Command(id="E1", cmd="go test ./...", kind="exec", argv=["go", "test", "./..."],
                         exit=0, plain=True, tree_dirty=False,
                         stdout="ok  \tnorthgate/cmd/gwlint\t(cached)\n")
    ran = asn.Command(id="E2", cmd="go test ./...", kind="exec", argv=["go", "test", "./..."],
                      exit=0, plain=True, tree_dirty=False, stdout="ok  \tnorthgate/cmd/gwlint\t0.4s\n")
    assert "cached result" in (av.manufactured(cached) or "")
    assert not av.manufactured(ran)



def test_the_sealed_sessions_env_never_reads_a_cached_test(tmp_path, monkeypatch):
    from boss_engine.services import sandbox_identity, toolchains

    monkeypatch.setattr(toolchains, "sandbox_env",
                        lambda home: {"GOFLAGS": "-modcacherw", "GOCACHE": f"{home}/.cache/go-build"})
    ident = sandbox_identity.SandboxIdentity(key="k", uid=61900, run_dir=tmp_path, sealed=True)
    env = ident.env({})
    assert env["GOFLAGS"].split() == ["-modcacherw", "-count=1"]
    assert "-Dorg.gradle.caching=false" in env["GRADLE_OPTS"]
    assert env["GOCACHE"].startswith(str(ident.tmp)), "the caches stay in TMPDIR"
