"""A DESIGN PARTNER'S GATEWAY ON THE INSTALL MACHINE (BOSSAPP-1593, gaps 1, 3 and 4).

On an install BOSS runs in a container, and `community-compose.yml` mounted no host folder for a
"This machine" config target: the file went into BOSS's own container, where the partner's
gateway never reads. And two settings the guide tells the operator to set in .env never reached
the container: BOSS_CONFIG_RELOAD_URLS and BOSS_SANDBOX_VALIDATION_ALLOWED_COMMANDS.

Pinned here:
  * the two settings are passed through to api and worker (the allowlist to the runner too),
    and the allowlist's compose default is config.py's, word for word;
  * BOSS_CONFIG_TARGET_DIRS in .env (only) mounts each named folder read-write at
    /var/lib/boss/config-targets/<name> in api and worker, and makes it a deploy root; unset,
    nothing is mounted and no overlay exists;
  * a folder that is the root, a system tree, the home folder, the install folder (or inside or
    above it), hidden, relative, missing, or a symlink into any of those is refused, and the
    lifecycle command stops with the reason;
  * the allowlist is read in one place: an entry with shell characters, a relative path or a
    shell is dropped; an absolute path is honoured exactly as listed.
No database.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from boss_engine.config import Settings
from boss_engine.services import config_deploy, sandbox

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "scripts/install/community-compose.yml"
MOUNT_ROOT = "/var/lib/boss/config-targets"


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_multi_constructor("!", lambda loader, suffix, node: (
    loader.construct_mapping(node) if isinstance(node, yaml.MappingNode) else
    loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode) else
    loader.construct_scalar(node)))


def _env(service: str) -> dict:
    doc = yaml.load(COMPOSE.read_text(encoding="utf-8"), Loader=_Loader)
    return doc["services"][service]["environment"]


# ── gaps 3 and 4: the settings reach the container ─────────────────────────────────────────────

@pytest.mark.parametrize("service", ["api", "worker"])
def test_the_reload_url_allowlist_reaches_api_and_worker(service):
    assert _env(service)["BOSS_CONFIG_RELOAD_URLS"] == "${BOSS_CONFIG_RELOAD_URLS:-}"


@pytest.mark.parametrize("service", ["api", "worker", "runner"])
def test_the_sandbox_allowlist_reaches_the_container_with_config_pys_default(service):
    value = _env(service)["BOSS_SANDBOX_VALIDATION_ALLOWED_COMMANDS"]
    default = Settings.model_fields["sandbox_validation_allowed_commands"].default
    # An empty compose default would replace config.py's list with "" (nothing allowed).
    assert value == "${BOSS_SANDBOX_VALIDATION_ALLOWED_COMMANDS:-" + default + "}"


# ── gap 4: one strict reading of the allowlist ─────────────────────────────────────────────────

def _settings(allowed: str) -> Settings:
    return Settings(BOSS_SANDBOX_VALIDATION_ALLOWED_COMMANDS=allowed)


def test_the_allowlist_keeps_program_names_and_exact_absolute_paths_only():
    s = _settings("python3, gwlint,/opt/partner-tools/bin/lint,gw lint,lint;rm,../x,./y,"
                  "/opt/../etc/x,bash,/bin/sh,sudo,$(id)")
    assert sandbox.allowed_executables(s) == {"python3", "gwlint", "/opt/partner-tools/bin/lint"}
    problems = " | ".join(sandbox.allowlist_problems(s))
    for dropped in ("gw lint", "lint;rm", "../x", "./y", "/opt/../etc/x", "bash", "/bin/sh",
                    "sudo", "$(id)"):
        assert repr(dropped) in problems


def test_an_allowed_program_runs_and_anything_else_is_refused_as_before():
    s = _settings("python3,gwlint,/opt/partner-tools/bin/lint,bash")
    sandbox.assert_allowed_executable("gwlint", s)
    sandbox.assert_allowed_executable("/opt/partner-tools/bin/lint", s)
    for refused in ("/opt/partner-tools/bin/other", "/usr/bin/gwlint", "bash", "mylinter",
                    "tools/lint", "../gwlint"):
        with pytest.raises(sandbox.SandboxError):
            sandbox.assert_allowed_executable(refused, s)


def test_every_reader_of_the_allowlist_reads_it_the_same_way():
    from boss_engine.services.code_task_service import _allowed_sandbox_commands

    s = _settings("node,lint;rm,sh")
    assert _allowed_sandbox_commands(s) == {"node"}
    for path in ("services/code_task_service.py", "services/sandbox_validation.py"):
        text = (ROOT / "engine/boss_engine" / path).read_text(encoding="utf-8")
        assert "sandbox_validation_allowed_commands.split" not in text, path


# ── gap 1: a host folder for "This machine" config targets ─────────────────────────────────────

@pytest.fixture()
def install(tmp_path):
    """An install folder with the resolver scripts, a home folder and a gateway folder beside it."""
    inst = tmp_path / "install"
    (inst / "scripts/install").mkdir(parents=True)
    for name in ("compose_files.sh", "config_target_dirs.sh", "community-compose.yml"):
        shutil.copy(ROOT / "scripts/install" / name, inst / "scripts/install" / name)
    (tmp_path / "home").mkdir()
    (tmp_path / "srv/gateway/staging").mkdir(parents=True)
    return inst


def _resolve(inst: Path, env_line: str, home: Path) -> subprocess.CompletedProcess:
    (inst / ".env").write_text(env_line + "\n")
    return subprocess.run(["bash", str(inst / "scripts/install/compose_files.sh"), str(inst)],
                          capture_output=True, text=True, timeout=30,
                          env={**os.environ, "HOME": str(home)})


def test_unset_nothing_is_mounted_and_no_overlay_is_left(install, tmp_path):
    stale = install / ".boss/config-targets.compose.yml"
    stale.parent.mkdir()
    stale.write_text("services: {}\n")
    out = _resolve(install, "BOSS_OTHER=1", tmp_path / "home")
    assert out.returncode == 0, out.stderr
    assert "config-targets" not in out.stdout
    assert not stale.exists()


def test_a_named_folder_is_mounted_read_write_at_the_fixed_path_in_api_and_worker(install, tmp_path):
    gateway = tmp_path / "srv/gateway"
    out = _resolve(install, f'BOSS_CONFIG_TARGET_DIRS="{gateway}"  # the partner gateway',
                   tmp_path / "home")
    assert out.returncode == 0, out.stderr
    assert str(install / ".boss/config-targets.compose.yml") in out.stdout
    doc = yaml.safe_load((install / ".boss/config-targets.compose.yml").read_text())
    assert set(doc["services"]) == {"api", "worker"}
    for service in doc["services"].values():
        (vol,) = service["volumes"]
        assert vol["type"] == "bind" and not vol.get("read_only")
        assert vol["source"] == str(gateway.resolve())
        assert vol["target"] == f"{MOUNT_ROOT}/gateway"
        assert vol["bind"]["create_host_path"] is False
        assert service["environment"]["BOSS_CONFIG_TARGET_MOUNTS"] == f"{MOUNT_ROOT}/gateway"


@pytest.fixture()
def isolated(monkeypatch):
    monkeypatch.setenv("BOSS_SANDBOX_ISOLATION", "required")


@pytest.mark.parametrize("value", ["off", "auto", ""])
def test_the_mounts_are_no_root_unless_builds_are_isolated_in_this_process(monkeypatch, value):
    """Review of #484: a shell-exported BOSS_SANDBOX_ISOLATION=off overrides .env in compose, so
    the engine checks again: the mounted folders are roots only under `required`."""
    if value:
        monkeypatch.setenv("BOSS_SANDBOX_ISOLATION", value)
    else:
        monkeypatch.delenv("BOSS_SANDBOX_ISOLATION", raising=False)
    s = Settings(BOSS_CONFIG_DEPLOY_ROOTS="/srv/own",
                 BOSS_CONFIG_TARGET_MOUNTS=f"{MOUNT_ROOT}/gateway")
    assert config_deploy.deploy_roots(s) == ["/srv/own"]
    assert config_deploy.root_problem(s, f"{MOUNT_ROOT}/gateway/staging") is not None


def test_the_mounted_folder_is_a_deploy_root_and_a_target_beneath_it_is_allowed(isolated):
    s = Settings(BOSS_CONFIG_DEPLOY_ROOTS="", BOSS_CONFIG_TARGET_MOUNTS=f"{MOUNT_ROOT}/gateway")
    assert config_deploy.deploy_roots(s) == [f"{MOUNT_ROOT}/gateway"]
    assert config_deploy.root_problem(s, f"{MOUNT_ROOT}/gateway/staging/partners") is None
    assert config_deploy.root_problem(s, f"{MOUNT_ROOT}/other/x") is not None
    # Never "/" as a root, however it is written.
    assert config_deploy.deploy_roots(Settings(BOSS_CONFIG_DEPLOY_ROOTS="/,//")) == []
    assert "BOSS_CONFIG_TARGET_DIRS" in config_deploy.root_problem(Settings(), "/srv/x")


def _refusal(install: Path, tmp_path: Path, value: str) -> str:
    out = _resolve(install, f"BOSS_CONFIG_TARGET_DIRS={value}", tmp_path / "home")
    assert out.returncode != 0, f"{value} was accepted: {out.stdout}"
    assert not (install / ".boss/config-targets.compose.yml").exists()
    return out.stderr


@pytest.mark.parametrize("value,why", [
    ("/", "too wide"),
    ("/etc", "system tree"),
    ("/usr/local", "system tree"),
    ("/var", "too wide"),
    ("relative/gateway", "not an absolute path"),
    ("/nowhere/at/all", "not an existing folder"),
    ("/srv/gate way", "characters"),
    ("/srv/gw;rm", "characters"),
])
def test_a_dangerous_or_wrong_folder_is_refused_with_its_reason(install, tmp_path, value, why):
    assert why in _refusal(install, tmp_path, value)


def test_the_home_folder_and_the_install_folder_are_never_mounted(install, tmp_path):
    assert "home folder" in _refusal(install, tmp_path, str(tmp_path / "home"))
    assert "home folder or a folder above it" in _refusal(install, tmp_path, str(tmp_path))
    assert "inside BOSS's install folder" in _refusal(install, tmp_path, str(install / "scripts"))
    assert "BOSS's install folder" in _refusal(install, tmp_path, str(install))


def test_a_hidden_folder_a_symlink_out_and_a_duplicate_name_are_refused(install, tmp_path):
    (tmp_path / "srv/.ssh").mkdir()
    assert "hidden folder" in _refusal(install, tmp_path, str(tmp_path / "srv/.ssh"))
    (tmp_path / "srv/etc-link").symlink_to("/etc")
    assert "system tree" in _refusal(install, tmp_path, str(tmp_path / "srv/etc-link"))
    (tmp_path / "other/gateway").mkdir(parents=True)
    assert "two folders are named 'gateway'" in _refusal(
        install, tmp_path, f"{tmp_path / 'srv/gateway'},{tmp_path / 'other/gateway'}")


def test_the_resolver_never_writes_volumes_itself():
    """The one compose-file resolver stays mount-free (test_the_install_checkout_is_never_mounted
    pins it); the only host folders BOSS mounts read-write are the ones .env names."""
    assert "volumes" not in (ROOT / "scripts/install/compose_files.sh").read_text(encoding="utf-8")
    text = (ROOT / "scripts/install/config_target_dirs.sh").read_text(encoding="utf-8")
    assert "BOSS_CONFIG_TARGET_DIRS" in text and "read_only" not in text


# ── security review of PR #484 ─────────────────────────────────────────────────────────────────

def test_the_mount_parent_is_boss_only_in_the_image():
    """P1-1: build sandboxes (pool uids) must not even enter the parent of the mounted folders.
    Verified on the worker image: uid 61000 is denied listing the parent, the mount and a file;
    uid 100 reads them (PR #484)."""
    text = (ROOT / "Dockerfile.community").read_text(encoding="utf-8")
    assert "mkdir -p /var/lib/boss/config-targets && chown boss:boss /var/lib/boss/config-targets" in text
    assert "chmod 700 /var/lib/boss/config-targets" in text
    # BOSS's own artifacts volume (where a sample project's stand-in gateways live) is unchanged.
    assert "chmod 750 /var/lib/boss/artifacts" in text


def test_the_folders_are_mounted_only_while_builds_are_isolated(install, tmp_path):
    for value in ("auto", "off"):
        (install / ".env").write_text(f"BOSS_CONFIG_TARGET_DIRS={tmp_path / 'srv/gateway'}\n"
                                      f"BOSS_SANDBOX_ISOLATION={value}\n")
        out = subprocess.run(["bash", str(install / "scripts/install/compose_files.sh"), str(install)],
                             capture_output=True, text=True, timeout=30,
                             env={**os.environ, "HOME": str(tmp_path / "home")})
        assert out.returncode != 0 and "BOSS_SANDBOX_ISOLATION=required" in out.stderr
        assert not (install / ".boss/config-targets.compose.yml").exists()
    (install / ".env").write_text(f"BOSS_CONFIG_TARGET_DIRS={tmp_path / 'srv/gateway'}\n"
                                  "BOSS_SANDBOX_ISOLATION=required\n")
    assert subprocess.run(["bash", str(install / "scripts/install/compose_files.sh"), str(install)],
                          capture_output=True, text=True, timeout=30,
                          env={**os.environ, "HOME": str(tmp_path / "home")}).returncode == 0


def test_a_folder_with_programs_dotfiles_or_open_permissions_is_refused(install, tmp_path):
    gw = tmp_path / "srv/gateway"
    (gw / "tool").write_text("#!/bin/sh\n")
    (gw / "tool").chmod(0o755)
    assert "executable file" in _refusal(install, tmp_path, str(gw))
    (gw / "tool").unlink()
    (gw / ".bashrc").write_text("")
    assert "looks like a home folder" in _refusal(install, tmp_path, str(gw))
    (gw / ".bashrc").unlink()
    gw.chmod(0o777)
    assert "writable by everyone" in _refusal(install, tmp_path, str(gw))
    gw.chmod(0o755)
    (tmp_path / "srv").chmod(0o775)
    assert "is writable by others" in _refusal(install, tmp_path, str(gw))
    (tmp_path / "srv").chmod(0o755)
    assert _resolve(install, f"BOSS_CONFIG_TARGET_DIRS={gw}", tmp_path / "home").returncode == 0


@pytest.mark.parametrize("value,why", [("/var/log", "system tree"), ("/var/lib", "system tree")])
def test_more_system_trees_are_refused(install, tmp_path, value, why):
    if not Path(value).is_dir():
        pytest.skip(f"no {value} on this machine")
    assert why in _refusal(install, tmp_path, value)


def test_the_invoking_users_home_is_checked_under_sudo(install, tmp_path):
    import getpass
    import pwd

    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    target = real_home / "Library"
    if not target.is_dir():
        pytest.skip("no ~/Library on this machine")
    (install / ".env").write_text(f"BOSS_CONFIG_TARGET_DIRS={target}\n")
    out = subprocess.run(["bash", str(install / "scripts/install/compose_files.sh"), str(install)],
                         capture_output=True, text=True, timeout=60,
                         env={**os.environ, "HOME": str(tmp_path / "home"),
                              "SUDO_USER": getpass.getuser()})
    assert out.returncode != 0 and "a home's own programs" in out.stderr


def test_a_refused_folder_never_blocks_a_stop(install, tmp_path):
    (install / ".env").write_text("BOSS_CONFIG_TARGET_DIRS=/etc\n")
    for verb in ("stop", "down", "ps", "logs"):
        out = subprocess.run(["bash", str(install / "scripts/install/compose_files.sh"), str(install)],
                             capture_output=True, text=True, timeout=30,
                             env={**os.environ, "HOME": str(tmp_path / "home"),
                                  "BOSS_COMPOSE_VERB": verb})
        assert out.returncode == 0 and "are not mounted" in out.stderr, verb
        assert "config-targets" not in out.stdout
    out = subprocess.run(["bash", str(install / "scripts/install/compose_files.sh"), str(install)],
                         capture_output=True, text=True, timeout=30,
                         env={**os.environ, "HOME": str(tmp_path / "home"), "BOSS_COMPOSE_VERB": "up"})
    assert out.returncode != 0


def test_boss_owned_roots_stay_roots_beside_the_mounts(isolated):
    """PR #485 keeps a sample project's gateways in BOSS's own artifacts volume
    (<artifacts>/sample-gateways), a deploy root that is not a host mount: the mounts add roots
    and take none away."""
    sample = "/var/lib/boss/artifacts/sample-gateways"
    s = Settings(BOSS_CONFIG_DEPLOY_ROOTS=sample,
                 BOSS_CONFIG_TARGET_MOUNTS=f"{MOUNT_ROOT}/gateway")
    assert config_deploy.deploy_roots(s) == [sample, f"{MOUNT_ROOT}/gateway"]
    assert config_deploy.root_problem(s, f"{sample}/prj_1/staging/tenants") is None
    assert config_deploy.root_problem(s, f"{MOUNT_ROOT}/gateway/staging") is None


def test_the_never_allowed_programs_include_the_wrappers():
    s = _settings("python3,busybox,setpriv,runuser,pkexec,chroot,nsenter,unshare,setsid,timeout,"
                  "nice,stdbuf")
    assert sandbox.allowed_executables(s) == {"python3"}


def test_validation_commands_read_the_one_allowlist():
    from boss_engine.services.sandbox_validation import (SandboxValidationConfigurationError,
                                                         SandboxValidationAdapter)

    runner = SandboxValidationAdapter.__new__(SandboxValidationAdapter)
    runner.settings = _settings("python3,/opt/partner-tools/bin/lint,bash")
    runner._assert_allowed_executable("/opt/partner-tools/bin/lint")
    runner._assert_allowed_executable("python3")
    for refused in ("bash", "/usr/bin/python3", "tools/lint"):
        with pytest.raises(SandboxValidationConfigurationError):
            runner._assert_allowed_executable(refused)
