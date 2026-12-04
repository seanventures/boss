"""NO TEST TOUCHES THE REAL HOME (2026-12-03: a test run deleted 9 of the operator's real backups).

engine/boss_engine/dev/test_home.py gives every suite a temporary HOME and a guard. Proven here
without ever touching the real home: every probe names a path that does not exist and is refused
by the guard before the operating system sees it.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

import pytest

from boss_engine.dev import test_home

ROOT = Path(__file__).resolve().parents[2]
REAL = test_home.real_home()
needs_home = pytest.mark.skipif(REAL is None, reason="this account has no real home to guard")


def _forget_probe(marker: str) -> None:
    """A refusal this test provoked on purpose is not a violation of the run."""
    test_home.STATE.violations[:] = [v for v in test_home.STATE.violations if marker not in v]


def test_home_is_a_temporary_directory_of_this_test(isolated_home):
    assert Path(os.environ["HOME"]) == isolated_home
    assert Path.home() == isolated_home and Path("~").expanduser() == isolated_home
    if REAL is not None:
        assert not str(isolated_home).startswith(str(REAL) + os.sep)
    assert os.environ["GIT_CONFIG_GLOBAL"].startswith(str(test_home.STATE.session_home))


@needs_home
@pytest.mark.parametrize("name", ["boss-backups", ".boss", "boss"])
def test_a_bosss_path_under_the_real_home_is_refused(name):
    marker = f"guard-probe-{uuid.uuid4().hex}"
    probe = REAL / name / marker
    with pytest.raises(PermissionError, match="test isolation"):
        open(probe, encoding="utf-8")                         # noqa: SIM115 — even a read
    with pytest.raises(PermissionError):
        os.listdir(probe)
    assert any(marker in v for v in test_home.STATE.violations)
    _forget_probe(marker)


@needs_home
def test_a_write_anywhere_else_under_the_real_home_is_refused():
    marker = f"guard-probe-{uuid.uuid4().hex}"
    with pytest.raises(PermissionError):
        open(REAL / marker, "w", encoding="utf-8")            # noqa: SIM115
    with pytest.raises(PermissionError):
        os.remove(REAL / marker)
    _forget_probe(marker)


@needs_home
def test_a_child_with_the_real_home_is_refused_and_one_without_home_gets_the_tests():
    with pytest.raises(PermissionError):
        subprocess.run(["true"], env={"PATH": "/usr/bin:/bin", "HOME": str(REAL)}, check=False)
    _forget_probe("real HOME")
    out = subprocess.run(["sh", "-c", 'printf %s "$HOME"; printf "|"; cd ~ && pwd -P'],
                         env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, check=True)
    home, tilde = out.stdout.strip().split("|")
    assert Path(home).resolve() == Path(os.environ["HOME"]).resolve() == Path(tilde).resolve()


def test_a_shell_scripts_default_backup_dir_lands_in_the_test_home(isolated_home):
    out = subprocess.run(["bash", "-c", 'printf %s "${BOSS_BACKUP_DIR:-$HOME/boss-backups}"'],
                         capture_output=True, text=True, check=True)
    assert out.stdout == str(isolated_home / "boss-backups")


@needs_home
def test_a_test_that_reaches_the_real_home_fails_the_whole_session(tmp_path):
    """The session fails even when the test itself swallowed the refusal."""
    (tmp_path / "conftest.py").write_text(textwrap.dedent(f"""
        import sys
        from pathlib import Path
        sys.path.insert(0, {str(ROOT / "engine")!r})
        from boss_engine.dev import test_home as _test_home
        _test_home.activate(Path({str(ROOT)!r}))
        from boss_engine.dev.test_home import *  # noqa
    """))
    (tmp_path / "test_careless.py").write_text(textwrap.dedent(f"""
        import shutil
        def test_prunes_the_real_backups():
            try:
                shutil.rmtree({str(REAL / "boss-backups" / ("guard-probe-" + uuid.uuid4().hex))!r})
            except PermissionError:
                pass
    """))
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           str(tmp_path)], capture_output=True, text=True, timeout=300,
                          cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(ROOT / "engine")})
    assert done.returncode == 1, done.stdout + done.stderr
    assert "1 passed" in done.stdout
    assert "TEST ISOLATION" in done.stderr and "test_prunes_the_real_backups" in done.stderr


def test_every_suite_activates_the_guard_first():
    for conftest in ("conftest.py", "engine/tests/conftest.py", "apps/api/tests/conftest.py",
                     "apps/worker/tests/conftest.py", "scripts/tests/conftest.py",
                     "tests/conftest.py"):
        text = (ROOT / conftest).read_text()
        assert "_test_home.activate(_REPO_ROOT)" in text, conftest
        # Before the suite's own imports and settings: nothing else reads HOME first.
        head = text.split("_test_home.activate(_REPO_ROOT)", 1)[0]
        assert "\nimport os" not in head and "os.environ" not in head, conftest


def test_the_shell_runner_isolates_home_too():
    lib = (ROOT / "scripts/lib/test_home.sh").read_text()
    assert "mktemp -d" in lib and "export HOME" in lib
    tier = (ROOT / "scripts/test-tier.sh").read_text()
    assert ". \"$ROOT/scripts/lib/test_home.sh\"" in tier and "boss_test_home_enter" in tier
    done = subprocess.run(["bash", "-c", '. "$1"; boss_test_home_enter; printf %s "$HOME"',
                           "_", str(ROOT / "scripts/lib/test_home.sh")],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    if REAL is not None:
        assert not done.stdout.startswith(str(REAL) + os.sep) and done.stdout != str(REAL)


def _user_site_module() -> str:
    """A top-level module this interpreter imports from the user's site-packages, if any."""
    import site

    user = os.path.realpath(site.getusersitepackages())
    for name, mod in sorted(sys.modules.items()):
        path = getattr(mod, "__file__", None) or ""
        if "." not in name and path and os.path.realpath(path).startswith(user + os.sep):
            return name
    for entry in sorted(os.listdir(user)) if os.path.isdir(user) else []:
        if entry.isidentifier() and os.path.isdir(os.path.join(user, entry)):
            return entry
    return ""


def test_a_package_importable_before_the_home_swap_stays_importable_after_it(isolated_home):
    """HOME is temporary, but the interpreter's packages are not: a child Python (as the shell
    runner starts pytest, and as tests start their own) still finds the user's site-packages."""
    import importlib
    import site

    assert Path(os.environ["HOME"]) == isolated_home
    name = _user_site_module()
    if not name:
        pytest.skip("this interpreter has no user site-packages to lose")
    importlib.import_module(name)
    child = subprocess.run([sys.executable, "-c", f"import {name}, site; print(site.getusersitepackages())"],
                           capture_output=True, text=True, timeout=120)
    assert child.returncode == 0, child.stderr
    assert os.path.realpath(child.stdout.strip()) == os.path.realpath(site.getusersitepackages())


def test_the_shell_runner_keeps_the_user_site_packages_too(tmp_path):
    """Started from a developer's shell (HOME = their home: here a stand-in), the runner moves HOME
    and every Python it starts still uses the user site-packages of the home it came from."""
    dev_home = tmp_path / "developer"
    dev_home.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUSERBASE"}
    env["HOME"] = str(dev_home)
    before = subprocess.run([sys.executable, "-c", "import site; print(site.getusersitepackages())"],
                            env=env, capture_output=True, text=True, timeout=60).stdout.strip()
    assert before.startswith(str(dev_home))
    done = subprocess.run(
        ["bash", "-c", '. "$1"; boss_test_home_enter; printf "%s|" "$HOME"; '
         '"$2" -c "import site; print(site.getusersitepackages())"',
         "_", str(ROOT / "scripts/lib/test_home.sh"), sys.executable],
        env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    home, after = done.stdout.strip().split("|")
    assert home != str(dev_home)                       # HOME moved…
    assert after == before                             # …the interpreter's packages did not
