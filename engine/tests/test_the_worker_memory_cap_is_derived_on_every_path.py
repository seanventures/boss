"""The worker's memory cap is derived on every path that (re)creates it (BOSSAPP-1540).

boss-1, 2026-11-29: PR #392 made light agent admission follow the worker container's cap, and
only install.sh derived BOSS_WORKER_MEM_LIMIT. `remote.sh update` never runs install.sh, so the
upgraded host kept compose's `${BOSS_WORKER_MEM_LIMIT:-512m}`: one CLI-sized agent at a time
instead of ~16.

The derivation now lives once, in scripts/install/worker_mem_limit.sh, called by name from every
path that (re)creates the worker (install.sh, `boss` before `compose up`, rollback.sh, checkup.sh
--repair, self_fix_installer.py's `up`, remote.sh update on the host) and never from read-only
ones. .env holds every secret, so the helper only APPENDS one line, under a lock, with no temporary
copy. An operator's value is kept. And when a worker still reports the bare 512m on a machine with
far more memory, the system doctor says so, naming the setting and the fix.
"""
from __future__ import annotations

import os
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from boss_engine.services import admission, system_doctor

ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "scripts" / "install" / "worker_mem_limit.sh"
RESOLVER = ROOT / "scripts" / "install" / "compose_files.sh"
GIB = 1024 ** 3

#: `docker info --format {{.MemTotal}}` answers FAKE_MEM_BYTES (nothing and exit 1 when unset);
#: every other call is logged, and a build records the --env-file it was given.
FAKE_DOCKER = """#!/usr/bin/env bash
log="${FAKE_LOG:-/dev/null}"
if [[ " $* " == *" info "* ]]; then
  printf 'docker %s\n' "$*" >> "$log"
  [[ " $* " == *MemTotal* ]] || exit 0
  [[ -n "${FAKE_MEM_BYTES:-}" ]] || exit 1
  echo "$FAKE_MEM_BYTES"; exit 0
fi
env_file=""
args=("$@")
for ((i=0; i<${#args[@]}; i++)); do
  [[ "${args[$i]}" == --env-file ]] && env_file="${args[$((i+1))]}"
done
printf 'docker %s\\n' "$*" >> "$log"
if [[ " $* " == *" build "* && -n "$env_file" ]]; then
  printf -- '--- build env\\n' >> "$log"; cat "$env_file" >> "$log"
fi
for ((i=0; i<${#args[@]}; i++)); do
  [[ "${args[$i]}" == exec ]] && exit 1
done
exit 0
"""
#: sudo never reaches the real Docker in a test.
FAKE_SUDO = "#!/usr/bin/env bash\nexit 1\n"


def _bin(tmp_path: Path, **extra: str) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in {"docker": FAKE_DOCKER, "sudo": FAKE_SUDO, **extra}.items():
        path = bin_dir / name
        path.write_text(body)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return bin_dir


def _env(bin_dir: Path, mem_gib: float | None, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if k not in ("BOSS_WORKER_MEM_LIMIT", "BOSS_DOCKER_CMD")}
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env.pop("FAKE_MEM_BYTES", None)
    if mem_gib is not None:
        env["FAKE_MEM_BYTES"] = str(int(mem_gib * GIB))
    env.update(extra)
    return env


def _helper(tmp_path: Path, env_text: str, mem_gib: float | None, **extra: str
            ) -> tuple[subprocess.CompletedProcess, Path]:
    env_file = tmp_path / ".env"
    env_file.write_text(env_text)
    env_file.chmod(0o600)
    done = subprocess.run(["bash", str(HELPER), str(env_file)], text=True, capture_output=True,
                          env=_env(_bin(tmp_path), mem_gib, **extra), timeout=30)
    return done, env_file


def _lines(env_file: Path) -> list[str]:
    return [l for l in env_file.read_text().splitlines() if l.startswith("BOSS_WORKER_MEM_LIMIT=")]


# ---- the one helper -------------------------------------------------------------------------

@pytest.mark.parametrize("gib, want", [(16, "3072m"), (8, "768m"), (1, "768m"), (64, "8192m"),
                                       (14, "768m"), (30, "8192m")])
def test_an_absent_cap_is_derived_from_dockers_memory_within_bounds(
        tmp_path: Path, gib: float, want: str) -> None:
    done, env_file = _helper(tmp_path, "BOSS_API_KEY=x", gib)   # no trailing newline
    assert done.returncode == 0, done.stderr
    assert _lines(env_file) == [f"BOSS_WORKER_MEM_LIMIT={want}"]
    assert "BOSS_API_KEY=x" in env_file.read_text().splitlines()   # appended, not glued on
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600          # .env stays private
    assert done.stdout == ""                                         # stdout is compose's -f args
    assert want in done.stderr and "host profile for Docker's" in done.stderr


def test_an_empty_line_counts_as_absent_and_the_appended_one_wins(tmp_path: Path) -> None:
    text = "BOSS_WORKER_MEM_LIMIT=\nBOSS_API_KEY=x\n"
    done, env_file = _helper(tmp_path, text, 16)
    assert done.returncode == 0, done.stderr
    # Appended, never rewritten: the empty line stays; compose reads the last one.
    assert env_file.read_text() == text + "BOSS_WORKER_MEM_LIMIT=3072m\n"


@pytest.mark.parametrize("value", ["2g", "1536m", '"6g"'])
def test_an_operator_value_in_env_is_kept(tmp_path: Path, value: str) -> None:
    text = f"BOSS_API_KEY=x\nBOSS_WORKER_MEM_LIMIT={value}\n"
    done, env_file = _helper(tmp_path, text, 16)
    assert done.returncode == 0, done.stderr
    assert env_file.read_text() == text
    assert "kept" in done.stderr


def test_an_exported_operator_value_is_what_gets_written(tmp_path: Path) -> None:
    done, env_file = _helper(tmp_path, "BOSS_API_KEY=x\n", 16, BOSS_WORKER_MEM_LIMIT="3g")
    assert done.returncode == 0, done.stderr
    assert _lines(env_file) == ["BOSS_WORKER_MEM_LIMIT=3g"]


def test_an_unreadable_docker_writes_nothing_rather_than_seal_in_512m(tmp_path: Path) -> None:
    done, env_file = _helper(tmp_path, "BOSS_API_KEY=x\n", None)
    assert done.returncode == 0, done.stderr
    assert _lines(env_file) == []
    assert "could not be read" in done.stderr and "BOSS_WORKER_MEM_LIMIT" in done.stderr


def test_an_exported_line_in_env_is_the_operators_and_wins(tmp_path: Path) -> None:
    text = "BOSS_API_KEY=x\nexport BOSS_WORKER_MEM_LIMIT=6g\n"
    done, env_file = _helper(tmp_path, text, 16)
    assert done.returncode == 0, done.stderr
    assert env_file.read_text() == text


def test_it_measures_the_docker_boss_uses(tmp_path: Path) -> None:
    log = tmp_path / "log"
    # The context saved in .env, when the shell names none.
    done, _ = _helper(tmp_path, "BOSS_DOCKER_CONTEXT=colima-boss\n", 16, FAKE_LOG=str(log),
                      DOCKER_CONTEXT="", DOCKER_HOST="")
    assert done.returncode == 0, done.stderr
    assert "docker --context colima-boss info" in log.read_text()
    # The command the caller resolved (boss.sh, remote.sh, rollback.sh pass it).
    log.write_text("")
    done, _ = _helper(tmp_path, "BOSS_API_KEY=x\n", 16, FAKE_LOG=str(log),
                      BOSS_DOCKER_CMD="docker --host unix:///tmp/other.sock")
    assert "docker --host unix:///tmp/other.sock info" in log.read_text()


# ---- .env holds every secret: never rewritten, never lost ------------------------------------

def test_a_failed_write_leaves_env_byte_identical(tmp_path: Path) -> None:
    text = "BOSS_DB_PASSWORD=not-a-real-secret\nBOSS_API_KEY=x"   # no trailing newline
    env_file = tmp_path / ".env"
    env_file.write_text(text)
    env_file.chmod(0o400)                       # the append fails, as on a full or read-only disk
    try:
        done = subprocess.run(["bash", str(HELPER), str(env_file)], text=True,
                              capture_output=True, env=_env(_bin(tmp_path), 16), timeout=30)
        assert done.returncode == 0, done.stderr
        assert env_file.read_text() == text
        assert "is read-only" in done.stderr and "written" not in done.stderr
        assert "Permission denied" not in done.stderr        # our words, not the shell's
    finally:
        env_file.chmod(0o600)
    assert sorted(p.name for p in tmp_path.iterdir()) == [".env", "bin"]   # no copy, no lock


def test_no_room_beside_env_is_said_as_such_and_leaves_it_byte_identical(tmp_path: Path) -> None:
    """mkdir of the lock fails with no lock there (a full disk; here a read-only directory)."""
    home = tmp_path / "install"
    home.mkdir()
    env_file = home / ".env"
    text = "BOSS_DB_PASSWORD=not-a-real-secret\nBOSS_API_KEY=x\n"
    env_file.write_text(text)
    home.chmod(0o555)
    try:
        done = subprocess.run(["bash", str(HELPER), str(env_file)], text=True,
                              capture_output=True, env=_env(_bin(tmp_path), 16), timeout=30)
    finally:
        home.chmod(0o755)
    assert done.returncode == 0, done.stderr
    assert env_file.read_text() == text
    assert "is the disk full" in done.stderr and "another run" not in done.stderr
    assert sorted(p.name for p in home.iterdir()) == [".env"]


def test_eight_runs_racing_to_clear_a_stale_lock_write_exactly_one_line(tmp_path: Path) -> None:
    """A killed writer left its lock 2 minutes ago; eight runs start at once. Clearing it is a
    rename only one can win, and the holder checks it still owns the lock before it appends."""
    env = _env(_bin(tmp_path), 16)
    env_file = tmp_path / ".env"
    lock = tmp_path / ".env.workermem.lock"
    secrets = "".join(f"BOSS_SECRET_{i}=value-{i}\n" for i in range(500))
    old = (datetime.now() - timedelta(minutes=2)).timestamp()
    for round_ in range(15):
        env_file.write_text(secrets)
        lock.mkdir()
        os.utime(lock, (old, old))
        runs = [subprocess.Popen(["bash", str(HELPER), str(env_file)], env=env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for _ in range(8)]
        assert all(r.wait(timeout=60) == 0 for r in runs)
        lines = env_file.read_text().splitlines()
        assert lines[:500] == secrets.splitlines(), f"round {round_}: a line was lost"
        assert lines[500:] == ["BOSS_WORKER_MEM_LIMIT=3072m"], f"round {round_}: {lines[500:]}"
        # No copy, no lock left; the record of the cap BOSS wrote (no secret in it) beside it.
        assert sorted(p.name for p in tmp_path.iterdir()) == [".env", ".env.mem-auto", "bin"], round_
        assert (tmp_path / ".env.mem-auto").read_text() == "BOSS_WORKER_MEM_LIMIT=3072m\n"
        (tmp_path / ".env.mem-auto").unlink()


def test_a_lock_held_by_a_live_run_is_never_cleared(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("BOSS_API_KEY=x\n")
    lock = tmp_path / ".env.workermem.lock"
    lock.mkdir()
    (lock / "owner").write_text(f"{os.getpid()} live\n")      # this test process: alive
    old = (datetime.now() - timedelta(minutes=5)).timestamp()
    os.utime(lock, (old, old))
    done = subprocess.run(["bash", str(HELPER), str(env_file)], text=True, capture_output=True,
                          env=_env(_bin(tmp_path), 16), timeout=60)
    assert done.returncode == 0
    assert env_file.read_text() == "BOSS_API_KEY=x\n"
    assert "another run is writing" in done.stderr
    assert (lock / "owner").read_text() == f"{os.getpid()} live\n"


def test_the_last_line_is_the_value_as_compose_reads_it(tmp_path: Path) -> None:
    text = "BOSS_WORKER_MEM_LIMIT=3072m\nBOSS_API_KEY=x\nBOSS_WORKER_MEM_LIMIT=2g\n"
    env_file = tmp_path / ".env"
    env_file.write_text(text)
    done = subprocess.run(["bash", "-c", f'source "{HELPER}"; boss_worker_mem_limit_in "$1"',
                           "_", str(env_file)], text=True, capture_output=True, timeout=30)
    assert done.stdout == "2g"
    # install.sh reads it the same way, so a reinstall honours the operator's later edit.
    install = (ROOT / "install.sh").read_text()
    assert 'boss_worker_mem_limit_in "$ENV_FILE"' in install
    assert "grep -m 1 '^BOSS_WORKER_MEM_LIMIT='" not in install


def test_the_helper_never_rewrites_or_copies_env() -> None:
    text = HELPER.read_text()
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    import re

    assert not re.search(r'(?<!>)> ?"\$env_file"', code), "the helper must only append"
    # The only renames are of the lock directory, never of .env or a copy of it.
    renames = re.findall(r"\bmv [^\n]*", code)
    assert renames and all('"$env_file"' not in r and "$tmp" not in r for r in renames), renames
    assert "mktemp" not in code
    assert '>> "$env_file"' in code


def test_four_concurrent_runs_on_a_big_env_never_lose_a_line(tmp_path: Path) -> None:
    secrets = "".join(f"BOSS_SECRET_{i}=value-{i}\n" for i in range(3000))
    env = _env(_bin(tmp_path), 16)
    env_file = tmp_path / ".env"
    for round_ in range(40):
        env_file.write_text(secrets)
        runs = [subprocess.Popen(["bash", str(HELPER), str(env_file)], env=env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for _ in range(4)]
        assert all(r.wait(timeout=60) == 0 for r in runs)
        lines = env_file.read_text().splitlines()
        assert lines[:3000] == secrets.splitlines(), f"round {round_}: a line was lost"
        assert lines[3000:] == ["BOSS_WORKER_MEM_LIMIT=3072m"], f"round {round_}: {lines[3000:]}"
        assert not (tmp_path / ".env.workermem.lock").exists()


# ---- which paths call it ------------------------------------------------------------------------

def test_the_resolver_stays_pure(tmp_path: Path) -> None:
    """compose_files.sh runs on every compose call (status, logs, CI): no Docker info, no write."""
    install = tmp_path / "install"
    (install / "scripts" / "install").mkdir(parents=True)
    for src in (HELPER, RESOLVER):
        (install / "scripts" / "install" / src.name).write_text(src.read_text())
    env_file = install / ".env"
    env_file.write_text("BOSS_API_KEY=x\n")
    log = tmp_path / "log"
    done = subprocess.run(["bash", str(install / "scripts/install/compose_files.sh"), ".", ".env"],
                          cwd=install, text=True, capture_output=True,
                          env=_env(_bin(tmp_path), 16, FAKE_LOG=str(log)), timeout=30)
    assert done.returncode == 0, done.stderr
    assert env_file.read_text() == "BOSS_API_KEY=x\n"
    assert not log.exists() or "MemTotal" not in log.read_text()
    assert "worker_mem_limit" not in RESOLVER.read_text()


def _boss(tmp_path: Path, command: str) -> tuple[subprocess.CompletedProcess, Path, str]:
    install = tmp_path / "install"
    (install / "scripts" / "install").mkdir(parents=True, exist_ok=True)
    for name in ("boss.sh", "compose_files.sh", "worker_mem_limit.sh", "community-compose.yml"):
        (install / "scripts" / "install" / name).write_text(
            (ROOT / "scripts" / "install" / name).read_text())
    env_file = install / ".env"
    # Port 1: nothing answers, so status's API probe fails fast.
    env_file.write_text("BOSS_API_KEY=x\nBOSS_API_PORT=1\nBOSS_COMMUNITY_WEB_ENABLED=0\n")
    log = tmp_path / "log"
    log.write_text("")
    done = subprocess.run(["bash", str(install / "scripts/install/boss.sh"), "--dir", str(install),
                           command], text=True, capture_output=True, timeout=120,
                          env=_env(_bin(tmp_path), 16, FAKE_LOG=str(log)), stdin=subprocess.DEVNULL)
    return done, env_file, log.read_text()


def test_boss_status_never_measures_or_writes_env(tmp_path: Path) -> None:
    done, env_file, log = _boss(tmp_path, "status")
    assert env_file.read_text() == "BOSS_API_KEY=x\nBOSS_API_PORT=1\nBOSS_COMMUNITY_WEB_ENABLED=0\n"
    assert "MemTotal" not in log, done.stdout + done.stderr


def test_boss_start_writes_it_before_compose_up(tmp_path: Path) -> None:
    done, env_file, log = _boss(tmp_path, "start")
    assert done.returncode == 0, done.stdout + done.stderr
    assert _lines(env_file) == ["BOSS_WORKER_MEM_LIMIT=3072m"]
    assert log.index("MemTotal") < log.index(" up -d")


def test_every_path_that_recreates_the_worker_calls_the_helper() -> None:
    install = ROOT / "scripts" / "install"
    for name in ("boss.sh", "rollback.sh", "checkup.sh", "remote.sh", "self_fix_installer.py"):
        assert "worker_mem_limit.sh" in (install / name).read_text(), name
        assert "host_mem_limits.sh" in (install / name).read_text(), name
    # install.sh derives through the helper: one formula, not a copy. upgrade.sh and
    # `boss update` run install.sh.
    text = (ROOT / "install.sh").read_text()
    assert "boss_worker_mem_limit_derive" in text and "* 35 / 100" not in text
    assert "host_mem_limits.sh" in text
    assert "install.sh" in (install / "upgrade.sh").read_text()


def test_the_doctor_uses_the_helpers_numbers() -> None:
    import re

    from boss_engine.services import host_sizing

    text = HELPER.read_text()
    pairs = re.search(r'^BOSS_WORKER_MEM_PROFILES="([^"]+)"$', text, re.M).group(1).split()
    shell = {int(a): int(b) for a, b in (p.split(":") for p in pairs)}
    python = {host_sizing.PROFILE_FROM_MB[n]: host_sizing.PROFILES[n]["worker"]
              for n in host_sizing.PROFILES}
    assert shell == python
    for mb in (1024, 7836, 15359, 15360, 28671, 28672, 65536):
        assert system_doctor.worker_cap_finding is not None
        assert host_sizing.worker_mb(mb) == max(v for k, v in shell.items() if mb >= k)
    low = int(system_doctor.COMPOSE_DEFAULT_WORKER_MB)
    compose = (ROOT / "scripts" / "install" / "community-compose.yml").read_text()
    assert f"${{BOSS_WORKER_MEM_LIMIT:-{low}m}}" in compose


# ---- remote.sh update, on the remote host ---------------------------------------------------

FAKE_SSH = """#!/usr/bin/env bash
while [[ $# -gt 0 ]]; do
  case "$1" in
    -o|-i|-p|-l) shift 2 ;;
    -t|-T|-q|-N) shift ;;
    *) break ;;
  esac
done
shift  # the host
printf '%s\\n' "$1" >> "$FAKE_SSH_LOG"
exec bash -c "$1"
"""

STUBS = """
preflight() { :; }
report_capacity() { :; }
backup_remote() { :; }
ship_source() { mkdir -p "$DIR"; printf 'deadbeef\\n' > "$DIR/.boss-shipped-commit"; }
clear_prev() { :; }
prune_remote() { :; }
claim_next() { :; }
wait_for_builds() { :; }
"""
ENTERPRISE = "engine/boss_engine/services/enterprise_network.py"


def _remote_update(tmp_path: Path, host_env: str, mem_gib: float | None, *,
                   ship_helper: bool = True) -> tuple[subprocess.CompletedProcess, Path, str, str]:
    host = tmp_path / "host" / "boss"
    (host / "scripts" / "install").mkdir(parents=True)
    (host / "scripts" / "install" / "reconcile_api_credentials.py").write_text("")
    (host / "scripts" / "install" / "compose_files.sh").write_text(RESOLVER.read_text())
    if ship_helper:
        (host / "scripts" / "install" / "worker_mem_limit.sh").write_text(HELPER.read_text())
    (host / "scripts" / "install" / "build_images.sh").write_text(
        "#!/usr/bin/env bash\nonly=\"\"\n"
        "while [[ $# -gt 0 ]]; do case \"$1\" in --only) only=\"$2\"; shift 2 ;; "
        "--dir) shift 2 ;; --) shift; break ;; *) shift ;; esac; done\n"
        "\"$@\" build $only\n")
    (host / ENTERPRISE).parent.mkdir(parents=True)
    (host / ENTERPRISE).write_text((ROOT / ENTERPRISE).read_text())
    (host / ".env").write_text(host_env)
    (host / ".boss-shipped-commit").write_text("cafef00d\n")

    src = (ROOT / "scripts" / "install" / "remote.sh").read_text()
    repo = tmp_path / "repo" / "scripts" / "install"
    repo.mkdir(parents=True)
    (repo / "remote_test.sh").write_text(src[:src.index('case "$CMD" in')] + STUBS + "cmd_update\n")
    if not ship_helper:
        # The resolver of an older tree does not know the helper either.
        (host / "scripts" / "install" / "compose_files.sh").write_text(
            "#!/usr/bin/env bash\nprintf '%s\\n' -f scripts/install/community-compose.yml\n")

    bin_dir = _bin(tmp_path, ssh=FAKE_SSH)
    log, ssh_log = tmp_path / "log", tmp_path / "ssh_log"
    log.write_text(""); ssh_log.write_text("")
    env = _env(bin_dir, mem_gib, FAKE_LOG=str(log), FAKE_SSH_LOG=str(ssh_log))
    done = subprocess.run(["bash", str(repo / "remote_test.sh"), "update", "--host", "fake-host",
                           "--dir", str(host)], env=env, text=True, capture_output=True,
                          timeout=60)
    return done, host / ".env", log.read_text(), ssh_log.read_text()


def test_remote_update_derives_the_cap_on_the_host_before_the_build(tmp_path: Path) -> None:
    done, env_file, log, ssh_log = _remote_update(
        tmp_path, "BOSS_API_KEY=x\nBOSS_DEDICATED_HOST=1\n", 16)
    assert done.returncode == 0, done.stdout + done.stderr
    # Over the ssh session, in the shipped tree, against the .env the build reads.
    assert "bash scripts/install/worker_mem_limit.sh '.env.worker-next." in ssh_log
    assert "BOSS_DOCKER_CMD='docker'" in ssh_log
    assert _lines(env_file) == ["BOSS_WORKER_MEM_LIMIT=3072m"]
    build_env = log.split("--- build env\n", 1)[1]
    assert "BOSS_WORKER_MEM_LIMIT=3072m" in build_env.splitlines()
    assert "--force-recreate api worker" in log   # the worker is recreated with it
    assert "BOSS_WORKER_MEM_LIMIT=3072m written" in done.stdout


def test_remote_update_keeps_an_operator_cap(tmp_path: Path) -> None:
    done, env_file, _, _ = _remote_update(
        tmp_path, "BOSS_API_KEY=x\nBOSS_DEDICATED_HOST=1\nBOSS_WORKER_MEM_LIMIT=2g\n", 16)
    assert done.returncode == 0, done.stdout + done.stderr
    assert _lines(env_file) == ["BOSS_WORKER_MEM_LIMIT=2g"]
    assert "BOSS_WORKER_MEM_LIMIT=2g kept" in done.stdout


def test_remote_update_onto_an_older_tree_says_so_and_goes_on(tmp_path: Path) -> None:
    done, env_file, _, _ = _remote_update(
        tmp_path, "BOSS_API_KEY=x\nBOSS_DEDICATED_HOST=1\n", 16, ship_helper=False)
    assert done.returncode == 0, done.stdout + done.stderr
    assert _lines(env_file) == []
    assert "no worker_mem_limit.sh" in done.stdout + done.stderr


# ---- the system doctor names it ---------------------------------------------------------------

def _cap(total_mb: float, scope: str = "docker_vm") -> admission.Capacity:
    return admission.Capacity(total_mb=total_mb, available_mb=total_mb * 0.8, scope=scope)


def _report(limit_mb: float, **extra) -> dict:
    return {"worker": "w_1", "limit_mb": limit_mb, "used_mb": 110.0,
            "at": datetime.now(timezone.utc).isoformat(), **extra}


def test_a_bare_512m_worker_on_a_big_machine_is_a_finding_with_the_fix() -> None:
    found = system_doctor.worker_cap_finding(_report(512.0), _cap(16 * 1024))
    assert found is not None
    assert found["kind"] == "worker_memory_cap_default"
    assert "BOSS_WORKER_MEM_LIMIT" in found["detail"] and "boss update" in found["detail"]
    assert "3072m" in found["detail"]
    assert found["evidence"]["agents_now"] == 1 and found["evidence"]["agents_with_suggested"] >= 8
    keys = {o["key"] for o in found["options"]}
    assert keys <= system_doctor.OFFERED_OPTIONS and keys <= set(system_doctor._CHOICES)
    assert not keys & system_doctor.DESTRUCTIVE


@pytest.mark.parametrize("report, cap", [
    (_report(3072.0), _cap(16 * 1024)),                     # derived: fine
    (_report(2048.0), _cap(16 * 1024)),                     # an operator's own small value
    (_report(512.0), _cap(2 * 1024)),                       # a small machine: 512m is right
    (_report(512.0), _cap(16 * 1024, scope="container")),   # the API sees only its own cap
    (_report(512.0, at=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()),
     _cap(16 * 1024)),                                      # a worker that is gone
    ({}, _cap(16 * 1024)),                                  # no report
])
def test_no_finding_when_the_cap_is_not_the_bare_default_on_a_big_machine(report, cap) -> None:
    assert system_doctor.worker_cap_finding(report, cap) is None


def test_diagnose_raises_it_from_the_signals() -> None:
    sig = system_doctor.Signals(cap=_cap(16 * 1024), worker_memory=_report(512.0))
    assert "worker_memory_cap_default" in {f["kind"] for f in system_doctor.diagnose(sig)}
    sig.worker_memory = _report(3072.0)
    assert "worker_memory_cap_default" not in {f["kind"] for f in system_doctor.diagnose(sig)}
