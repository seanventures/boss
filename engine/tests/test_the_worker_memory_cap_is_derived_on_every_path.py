"""The worker's memory cap is derived on every path that (re)creates it (BOSSAPP-1540).

boss-1, 2026-11-29: PR #392 made light agent admission follow the worker container's cap, and
only install.sh derived BOSS_WORKER_MEM_LIMIT. `remote.sh update` never runs install.sh, so the
upgraded host kept compose's `${BOSS_WORKER_MEM_LIMIT:-512m}`: one CLI-sized agent at a time
instead of ~16.

The derivation now lives once, in scripts/install/worker_mem_limit.sh, and the one compose-file
resolver (compose_files.sh) that every lifecycle path runs calls it; remote.sh update also runs
it by name on the host. An operator's value is kept. And when a worker still reports the bare
512m on a machine with far more memory, the system doctor says so, naming the setting and the fix.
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
if [[ "$1" == info ]]; then
  [[ -n "${FAKE_MEM_BYTES:-}" ]] || exit 1
  echo "$FAKE_MEM_BYTES"; exit 0
fi
log="${FAKE_LOG:-/dev/null}"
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
    env = {k: v for k, v in os.environ.items() if k != "BOSS_WORKER_MEM_LIMIT"}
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

@pytest.mark.parametrize("gib, want", [(16, "5734m"), (8, "2867m"), (1, "512m"), (64, "8192m")])
def test_an_absent_cap_is_derived_from_dockers_memory_within_bounds(
        tmp_path: Path, gib: float, want: str) -> None:
    done, env_file = _helper(tmp_path, "BOSS_API_KEY=x", gib)   # no trailing newline
    assert done.returncode == 0, done.stderr
    assert _lines(env_file) == [f"BOSS_WORKER_MEM_LIMIT={want}"]
    assert "BOSS_API_KEY=x" in env_file.read_text().splitlines()   # appended, not glued on
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600          # .env stays private
    assert done.stdout == ""                                         # stdout is compose's -f args
    assert want in done.stderr and "35% of Docker's" in done.stderr


def test_an_empty_line_counts_as_absent_and_is_replaced(tmp_path: Path) -> None:
    done, env_file = _helper(tmp_path, "BOSS_WORKER_MEM_LIMIT=\nBOSS_API_KEY=x\n", 16)
    assert done.returncode == 0, done.stderr
    assert _lines(env_file) == ["BOSS_WORKER_MEM_LIMIT=5734m"]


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


def test_the_resolver_every_lifecycle_path_runs_writes_it(tmp_path: Path) -> None:
    """compose_files.sh is the one call boss.sh, install.sh, upgrade.sh, rollback.sh, restore.sh,
    checkup.sh --repair, self_fix_installer.py, mcp_access.py and remote.sh make before compose."""
    install = tmp_path / "install"
    (install / "scripts" / "install").mkdir(parents=True)
    for src in (HELPER, RESOLVER):
        (install / "scripts" / "install" / src.name).write_text(src.read_text())
    env_file = install / ".env"
    env_file.write_text("BOSS_API_KEY=x\n")
    done = subprocess.run(["bash", str(install / "scripts/install/compose_files.sh"), ".", ".env"],
                          cwd=install, text=True, capture_output=True,
                          env=_env(_bin(tmp_path), 16), timeout=30)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["-f", "scripts/install/community-compose.yml"]
    assert _lines(env_file) == ["BOSS_WORKER_MEM_LIMIT=5734m"]
    # A second call is a no-op: the value is now the operator's.
    again = subprocess.run(["bash", str(install / "scripts/install/compose_files.sh"), ".", ".env"],
                           cwd=install, text=True, capture_output=True,
                           env=_env(_bin(tmp_path), 64), timeout=30)
    assert again.returncode == 0 and again.stderr == ""
    assert _lines(env_file) == ["BOSS_WORKER_MEM_LIMIT=5734m"]


def test_every_lifecycle_script_reaches_compose_through_the_resolver() -> None:
    install = ROOT / "scripts" / "install"
    for name in ("boss.sh", "upgrade.sh", "rollback.sh", "restore.sh", "checkup.sh",
                 "remote.sh", "self_fix_installer.py", "mcp_access.py"):
        assert "compose_files" in (install / name).read_text(), name
    assert "boss_ensure_worker_mem_limit" in RESOLVER.read_text()
    # install.sh derives through the helper: one formula, not a copy.
    text = (ROOT / "install.sh").read_text()
    assert "boss_worker_mem_limit_derive" in text and "* 35 / 100" not in text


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
    assert _lines(env_file) == ["BOSS_WORKER_MEM_LIMIT=5734m"]
    build_env = log.split("--- build env\n", 1)[1]
    assert "BOSS_WORKER_MEM_LIMIT=5734m" in build_env.splitlines()
    assert "--force-recreate api worker" in log   # the worker is recreated with it
    assert "BOSS_WORKER_MEM_LIMIT=5734m written" in done.stdout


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
    assert "5734m" in found["detail"]
    assert found["evidence"]["agents_now"] == 1 and found["evidence"]["agents_with_suggested"] >= 15
    keys = {o["key"] for o in found["options"]}
    assert keys <= system_doctor.OFFERED_OPTIONS and keys <= set(system_doctor._CHOICES)
    assert not keys & system_doctor.DESTRUCTIVE


@pytest.mark.parametrize("report, cap", [
    (_report(5734.0), _cap(16 * 1024)),                     # derived: fine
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
    sig.worker_memory = _report(5734.0)
    assert "worker_memory_cap_default" not in {f["kind"] for f in system_doctor.diagnose(sig)}
