"""THE FLAG THAT CAPS THE BUILD CACHE IS THE ONE THIS DOCKER HONOURS.

Since BuildKit and buildx 0.17 (Docker 27.3+) `docker builder prune --keep-storage` is a deprecated
alias of --reserved-space: a floor, which bounds nothing; the cap is --max-used-space. An older
Docker has no --max-used-space and --keep-storage is its cap. prune.sh and the steward ask the CLI
(`builder prune --help`) and use the flag it lists.

The Docker here is a fake that models both generations' semantics on a cache-size state file, so
the test proves the RESULT: after the prune the cache is within the cap, on either Docker; and a
new Docker whose help did not list the flag (so --keep-storage was sent) is left over the cap,
which prune.sh reports as a failure.
"""
from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ._prune_support import named

REPO = Path(__file__).resolve().parents[2]
PRUNE = REPO / "scripts" / "install" / "prune.sh"

# State file: "<size GB>|<reclaimable GB>". FAKE_GEN=new|old; FAKE_HIDE_FLAG=1 hides the new flag
# from --help (the negative control).
FAKE_DOCKER = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_DOCKER_LOG"
case "$1" in
  info) exit 0 ;;
  system) IFS='|' read -r size free < "$FAKE_CACHE_STATE"
          printf 'Images|1GB|0B (0%%)\nBuild Cache|%sGB|%sGB\n' "$size" "$free"; exit 0 ;;
  builder)
    args="$*"
    if [[ "$args" == *--help* ]]; then
      [[ "$FAKE_GEN" == new && -z "${FAKE_HIDE_FLAG:-}" ]] &&
        echo "      --max-used-space bytes   Maximum amount of disk space allowed to keep for cache"
      echo "      --keep-storage bytes     Amount of disk space to keep for cache"
      exit 0
    fi
    cap=""
    if [[ "$args" =~ --max-used-space\ ([0-9]+)gb ]]; then
      [[ "$FAKE_GEN" == new ]] || { echo 'unknown flag: --max-used-space' >&2; exit 125; }
      cap="${BASH_REMATCH[1]}"
    fi
    if [[ "$args" =~ --keep-storage\ ([0-9]+)gb && "$FAKE_GEN" == old ]]; then
      cap="${BASH_REMATCH[1]}"          # the old cap; on a new Docker only a floor (no effect)
    fi
    if [[ -n "$cap" ]]; then
      IFS='|' read -r size free < "$FAKE_CACHE_STATE"
      (( size > cap )) && size="$cap"
      (( free > size )) && free="$size"
      printf '%s|%s\n' "$size" "$free" > "$FAKE_CACHE_STATE"
    fi
    exit 0 ;;
  *) exit 0 ;;
esac
"""


def _prune(tmp_path: Path, gen: str, *, hide: bool = False, size: int = 30) -> tuple[subprocess.CompletedProcess, int, list[str]]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    exe = bindir / "docker"
    exe.write_text(FAKE_DOCKER)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    state, log = tmp_path / "cache", tmp_path / "log"
    state.write_text(f"{size}|{size}\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BOSS_", "DOCKER_", "FAKE_"))}
    env.update({"PATH": f"{bindir}{os.pathsep}{env['PATH']}", "FAKE_DOCKER_LOG": str(log),
                "FAKE_CACHE_STATE": str(state), "FAKE_GEN": gen, "BOSS_DEDICATED_HOST": "1",
                "BOSS_BUILD_CACHE_CAP_GB": "10", **({"FAKE_HIDE_FLAG": "1"} if hide else {})})
    out = subprocess.run(["bash", str(PRUNE), "--cache-only", *named(tmp_path / "install")],
                         env=env, capture_output=True, text=True, timeout=60)
    after = int(state.read_text().split("|")[0])
    return out, after, log.read_text().splitlines()


@pytest.mark.parametrize("gen, flag", [("new", "--max-used-space"), ("old", "--keep-storage")])
def test_the_flag_this_docker_lists_bounds_the_cache_to_the_cap(tmp_path, gen, flag):
    out, after, calls = _prune(tmp_path, gen)
    assert out.returncode == 0, out.stdout + out.stderr
    assert after <= 10, f"{gen} Docker left {after} GB of cache over the 10 GB cap"
    prunes = [c for c in calls if c.startswith("builder prune") and not c.endswith("--help")]
    assert prunes and all(f" {flag} " in c for c in prunes), prunes
    assert any(f"{flag} 10gb" in c for c in prunes), prunes
    assert "builder prune --help" in calls                      # asked, not assumed


def test_the_wrong_flag_on_a_new_docker_bounds_nothing_and_prune_says_so(tmp_path):
    """The control: --keep-storage on a new Docker is a floor, so the cache stays over the cap."""
    out, after, calls = _prune(tmp_path, "new", hide=True)
    assert after == 30
    assert out.returncode != 0
    assert any("--keep-storage 10gb" in c for c in calls)


def _steward():
    spec = importlib.util.spec_from_file_location("steward_capflag", REPO / "scripts/install/steward.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("help_text, want", [
    ("  --max-used-space bytes  Maximum amount of disk space allowed\n  --keep-storage bytes\n",
     "--max-used-space"),
    ("  --keep-storage bytes  Amount of disk space to keep for cache\n", "--keep-storage"),
    (None, "--keep-storage"),                     # the CLI could not say: the flag every Docker takes
])
def test_the_steward_asks_the_cli_which_flag_caps(help_text, want):
    steward = _steward()
    seen: list[list[str]] = []

    def runner(argv, **_kw):
        seen.append(list(argv))
        if help_text is None:
            raise OSError("no docker")
        return SimpleNamespace(returncode=0, stdout=help_text, stderr="")

    assert steward.cap_flag(["docker", "builder", "prune"], runner) == want
    assert seen == [["docker", "builder", "prune", "--help"]]


#: The only files that may name the pre-0.17 flag: the fallback itself, once per runtime (the
#: engine's helper; prune.sh and the host steward run without the engine), and this guard, whose
#: fake Docker models the older generation.
LEGACY_ALLOWED = {"engine/boss_engine/services/build_cache_cap.py", "scripts/install/prune.sh",
                  "scripts/install/steward.py",
                  "engine/tests/test_the_cache_cap_flag_bounds_the_cache.py"}


def test_nothing_else_in_the_repository_names_the_old_flag():
    legacy = "--keep-" + "storage"
    found = subprocess.run(["git", "grep", "-l", "-F", "--", legacy], cwd=REPO,
                           capture_output=True, text=True, timeout=120)
    assert found.returncode in (0, 1), found.stderr
    offenders = sorted(set(found.stdout.split()) - LEGACY_ALLOWED)
    assert not offenders, (f"{legacy} is a floor on Docker 27.3+, not a cap: use "
                           f"boss_engine/services/build_cache_cap.py instead, in {offenders}")


def test_the_fallbacks_send_the_old_flag_only_when_the_cli_lacks_the_new_one():
    legacy = "--keep-" + "storage"
    prune = "\n".join(ln for ln in PRUNE.read_text().splitlines() if not ln.lstrip().startswith("#"))
    assert prune.count(legacy) == 1 and f"CAP_FLAG={legacy}" in prune
    steward = (REPO / "scripts/install/steward.py").read_text()
    assert f'"{legacy}", f"' not in steward
    from boss_engine.services import build_cache_cap as bc

    assert bc.LEGACY_CAP_FLAG == legacy and bc.CAP_FLAG == "--max-used-space"


@pytest.mark.parametrize("gen, want", [("new", "--max-used-space"), ("old", "--keep-" + "storage")])
def test_the_engine_helper_and_its_shell_form_pick_the_flag_the_cli_lists(tmp_path, gen, want):
    from boss_engine.services import build_cache_cap as bc

    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "docker"
    exe.write_text(FAKE_DOCKER)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "FAKE_GEN": gen,
           "FAKE_DOCKER_LOG": str(tmp_path / "log"), "FAKE_CACHE_STATE": str(tmp_path / "cache")}
    (tmp_path / "cache").write_text("30|30\n")
    os.environ["FAKE_GEN"] = gen
    try:
        assert bc.cap_flag((str(exe), "builder", "prune")) == want
    finally:
        del os.environ["FAKE_GEN"]
    # the remote form (add_server's capped prune on a watched server) bounds the cache too
    cmd = f"docker builder prune -f {bc.shell_cap_flag()} 10gb"
    done = subprocess.run(["sh", "-c", cmd], env=env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert int((tmp_path / "cache").read_text().split("|")[0]) <= 10


def test_the_reaper_caps_with_the_flag_the_cli_lists(tmp_path, monkeypatch):
    from boss_engine.services import resource_reaper

    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "docker"
    exe.write_text(FAKE_DOCKER)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "cache").write_text("300|300\n")
    for k, v in {"FAKE_GEN": "new", "FAKE_DOCKER_LOG": str(tmp_path / "log"),
                 "FAKE_CACHE_STATE": str(tmp_path / "cache"), "BOSS_DEDICATED_HOST": "1"}.items():
        monkeypatch.setenv(k, v)
    full = {"total_gb": 100.0, "free_gb": 10.0, "used_fraction": 0.9}
    resource_reaper.prune_disk(binary=str(exe), usage=full)
    assert int((tmp_path / "cache").read_text().split("|")[0]) <= 20       # 20% of the disk
    assert any("--max-used-space 20gb" in ln for ln in (tmp_path / "log").read_text().splitlines())
