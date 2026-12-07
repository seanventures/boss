"""WINDOWS PRIVATE FILES (follow-up to #464, review P1-1): Windows Python reports every file as
mode 0o666, so the .env (console password, keys), backups and backup keys are checked by their
NTFS ACL (scripts/install/windows_acl.py, via icacls) instead of skipped, and get an owner-only
ACL when BOSS writes them. An ACL that cannot be verified is a loud warning under %USERPROFILE%
and a refusal anywhere else (`--dir D:\\boss`). The decision logic runs here with a fake icacls;
no Windows is needed. macOS and Linux keep the POSIX mode check exactly as before."""
from __future__ import annotations

import importlib.util
import io
import subprocess
from pathlib import Path

import pytest

INSTALL = Path(__file__).resolve().parents[2] / "scripts" / "install"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"winacl_test_{name}", INSTALL / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


acl = _load("windows_acl")
ENV = {"USERDOMAIN": "DESKTOP-7Q", "USERNAME": "pat", "COMPUTERNAME": "DESKTOP-7Q",
       "USERPROFILE": r"C:\Users\pat"}
IN_PROFILE = r"C:\Users\pat\boss\.env"
OUTSIDE = r"D:\boss\.env"


def _icacls(path: str, *aces: str) -> str:
    pad = " " * (len(path) + 1)
    lines = [f"{path} {aces[0]}"] + [pad + ace for ace in aces[1:]]
    return "\n".join(lines) + "\n\nSuccessfully processed 1 files; Failed processing 0 files\n"


def _runner(output: str = "", code: int = 0, calls: list | None = None):
    def run(argv):
        if calls is not None:
            calls.append(argv)
        return subprocess.CompletedProcess(argv, code, output, "")
    return run


OWNER_ONLY = ("NT AUTHORITY\\SYSTEM:(F)", "BUILTIN\\Administrators:(F)", "DESKTOP-7Q\\pat:(F)")


@pytest.mark.parametrize("path", [IN_PROFILE, OUTSIDE])
def test_an_owner_only_acl_is_private_anywhere(path):
    assert acl.verdict(Path(path), run=_runner(_icacls(path, *OWNER_ONLY)), env=ENV)[0] == "ok"


@pytest.mark.parametrize("broad", [
    "Everyone:(R)", "BUILTIN\\Users:(I)(RX)", "NT AUTHORITY\\Authenticated Users:(I)(M)",
    "*S-1-5-11:(I)(M)", "*S-1-1-0:(R)", "DESKTOP-7Q\\sam:(R)"])
@pytest.mark.parametrize("path", [IN_PROFILE, OUTSIDE])
def test_a_grant_to_other_people_is_refused_even_in_the_profile(path, broad):
    state, why = acl.verdict(Path(path), run=_runner(_icacls(path, *OWNER_ONLY, broad)), env=ENV)
    assert state == "refuse" and broad.split(":(")[0] in why
    assert "windows_acl.py secure" in why


def test_inherit_only_and_deny_entries_do_not_count():
    out = _icacls(IN_PROFILE, *OWNER_ONLY, "CREATOR OWNER:(OI)(CI)(IO)(F)",
                  "Everyone:(DENY)(W)")
    assert acl.verdict(Path(IN_PROFILE), run=_runner(out), env=ENV)[0] == "ok"


def test_a_drive_root_default_acl_is_refused():
    """What `--dir D:\\boss` inherits on a non-system drive: Authenticated Users may modify."""
    out = _icacls(OUTSIDE, "BUILTIN\\Administrators:(I)(F)", "NT AUTHORITY\\SYSTEM:(I)(F)",
                  "NT AUTHORITY\\Authenticated Users:(I)(M)", "BUILTIN\\Users:(I)(RX)")
    assert acl.verdict(Path(OUTSIDE), run=_runner(out), env=ENV)[0] == "refuse"


@pytest.mark.parametrize(("path", "expected"), [(IN_PROFILE, "warn"), (OUTSIDE, "refuse")])
def test_an_unverifiable_acl_warns_in_the_profile_and_is_refused_outside(path, expected):
    localised = _icacls(path, "NT-AUTORITÄT\\SYSTEM:(F)", "VORDEFINIERT\\Administratoren:(F)",
                        "DESKTOP-7Q\\pat:(F)")
    for run in (_runner(localised), _runner("Access is denied.", code=5)):
        state, why = acl.verdict(Path(path), run=run, env=ENV)
        assert state == expected, why
        assert "could not verify" in why


def test_a_missing_icacls_is_unverified_not_private():
    def run(argv):
        raise FileNotFoundError("icacls")
    assert acl.verdict(Path(OUTSIDE), run=run, env=ENV)[0] == "refuse"
    assert acl.verdict(Path(IN_PROFILE), run=run, env=ENV)[0] == "warn"


def test_the_warning_is_loud_and_printed_once():
    out = io.StringIO()
    run = _runner("", code=1)
    for _ in range(3):
        assert acl.shared(Path(IN_PROFILE), run=run, env=ENV, stream=out) is False
    assert out.getvalue().count("WARNING") == 1


def test_secure_sets_owner_only_then_checks_it_took(tmp_path):
    calls: list = []
    target = tmp_path / "f"
    target.write_text("")
    acl.secure(target, run=_runner(_icacls(str(target), *OWNER_ONLY), calls=calls), env=ENV)
    grant, remove, by_sid, by_name = calls
    assert grant[:3] == ["icacls", str(target), "/inheritance:r"]
    assert grant[3:] == ["/grant:r", "DESKTOP-7Q\\pat:(F)", "*S-1-5-18:(F)", "*S-1-5-32-544:(F)"]
    assert remove[2] == "/remove:g" and "*S-1-1-0" in remove and "*S-1-5-11" in remove
    # The check: Get-Acl by SID first, icacls when that gave no usable answer.
    assert by_sid[0] == "powershell.exe" and "Get-Acl" in by_sid[-1]
    assert by_name == ["icacls", str(target)]
    # A directory's grant is inherited by what it will hold.
    calls.clear()
    acl.secure(tmp_path, run=_runner(_icacls(str(tmp_path), *OWNER_ONLY), calls=calls), env=ENV)
    assert "DESKTOP-7Q\\pat:(OI)(CI)(F)" in calls[0]


def test_secure_raises_when_the_acl_is_still_shared(tmp_path):
    target = tmp_path / "f"
    target.write_text("")
    with pytest.raises(RuntimeError, match="Everyone"):
        acl.secure(target, run=_runner(_icacls(str(target), *OWNER_ONLY, "Everyone:(R)")),
                   env=ENV)


# ── by SID (PowerShell Get-Acl): localised names do not matter ─────────────────────────────
ME_SID = "S-1-5-21-1111-2222-3333-1001"


def _get_acl(*aces: str, me: str = ME_SID) -> str:
    return "\n".join([f"ME|{me}", *(f"ACE|{a}" for a in aces)]) + "\n"


SID_OWNER_ONLY = ("S-1-5-18|Allow|None|NT-AUTORITÄT\\SYSTEM",
                  "S-1-5-32-544|Allow|None|VORDEFINIERT\\Administratoren",
                  f"{ME_SID}|Allow|None|DESKTOP-7Q\\pat")


def _by_tool(powershell: str = "", icacls: str = "", ps_code: int = 0, calls=None):
    def run(argv):
        if calls is not None:
            calls.append(argv)
        out, code = (powershell, ps_code) if argv[0] == "powershell.exe" else (icacls, 0)
        return subprocess.CompletedProcess(argv, code, out, "")
    return run


@pytest.mark.parametrize("path", [IN_PROFILE, OUTSIDE])
def test_localised_owner_only_names_are_private_by_sid(path):
    run = _by_tool(_get_acl(*SID_OWNER_ONLY))
    assert acl.verdict(Path(path), run=run, env=ENV)[0] == "ok"


@pytest.mark.parametrize("broad", [
    "S-1-1-0|Allow|None|Jeder",
    "S-1-5-32-545|Allow|None|VORDEFINIERT\\Benutzer",
    "S-1-5-11|Allow|None|NT-AUTORITÄT\\Authentifizierte Benutzer",
    "S-1-5-21-1111-2222-3333-1002|Allow|None|DESKTOP-7Q\\sam",  # another account
])
@pytest.mark.parametrize("path", [IN_PROFILE, OUTSIDE])
def test_localised_broad_groups_are_refused_by_sid(path, broad):
    run = _by_tool(_get_acl(*SID_OWNER_ONLY, broad))
    state, why = acl.verdict(Path(path), run=run, env=ENV)
    assert state == "refuse" and broad.rsplit("|", 1)[1] in why


def test_by_sid_inherit_only_and_deny_entries_do_not_count():
    run = _by_tool(_get_acl(*SID_OWNER_ONLY, "S-1-1-0|Deny|None|Jeder",
                            "S-1-5-32-545|Allow|InheritOnly|VORDEFINIERT\\Benutzer",
                            "S-1-3-0|Allow|NoPropagateInherit, InheritOnly|ERSTELLER-BESITZER"))
    assert acl.verdict(Path(OUTSIDE), run=run, env=ENV)[0] == "ok"


@pytest.mark.parametrize(("path", "expected"), [(IN_PROFILE, "warn"), (OUTSIDE, "refuse")])
def test_an_unknown_sid_is_unverified(path, expected):
    run = _by_tool(_get_acl(*SID_OWNER_ONLY, "S-1-3-4|Allow|None|OWNER RIGHTS"))
    assert acl.verdict(Path(path), run=run, env=ENV)[0] == expected


def test_without_powershell_the_icacls_names_decide():
    run = _by_tool("", _icacls(OUTSIDE, *OWNER_ONLY, "Everyone:(R)"), ps_code=1)
    assert acl.verdict(Path(OUTSIDE), run=run, env=ENV)[0] == "refuse"
    run = _by_tool("not an answer", _icacls(OUTSIDE, *OWNER_ONLY))
    assert acl.verdict(Path(OUTSIDE), run=run, env=ENV)[0] == "ok"


def test_the_powershell_path_is_quoted_as_a_literal():
    argv = acl.powershell_argv(Path(r"D:\it's\.env"))
    assert "-LiteralPath 'D:\\it''s\\.env'" in argv[-1]


# ── the callers: backup_archive.py and console_password.py ──────────────────────────────────
class FakeAcl:
    def __init__(self, shared: bool):
        self.is_shared, self.checked, self.secured = shared, [], []

    def shared(self, path):
        self.checked.append(Path(path))
        return self.is_shared

    def secure(self, path):
        assert Path(path).read_bytes() == b"", "the ACL is set before any byte is written"
        self.secured.append(Path(path))


@pytest.fixture
def archive():
    return _load("backup_archive")


@pytest.fixture
def password():
    return _load("console_password")


@pytest.mark.parametrize("shared", [True, False])
def test_on_windows_the_backup_check_is_the_acl(archive, monkeypatch, tmp_path, shared):
    fake = FakeAcl(shared)
    monkeypatch.setattr(archive, "_on_windows", lambda: True)
    monkeypatch.setattr(archive, "_windows_acl", lambda: fake)
    target = tmp_path / ".env"
    target.write_text("X=1\n")
    target.chmod(0o600)  # the mode bits are not what decides on Windows
    assert archive.shared_mode(target) is shared and fake.checked == [target]
    if shared:
        with pytest.raises(ValueError, match="private regular file"):
            archive.private_file(target)
    else:
        archive.private_file(target)


def test_on_windows_a_written_backup_file_is_made_owner_only_first(archive, monkeypatch, tmp_path):
    fake = FakeAcl(False)
    monkeypatch.setattr(archive, "_on_windows", lambda: True)
    monkeypatch.setattr(archive, "_windows_acl", lambda: fake)
    archive._write_private_bytes(tmp_path / "manifest.json", b"{}\n")
    assert (tmp_path / "manifest.json").read_bytes() == b"{}\n"
    assert [p.name for p in fake.secured] == [f".manifest.json.writing.{__import__('os').getpid()}"]
    key = archive.ensure_key_file(tmp_path / "keys")
    assert fake.secured[-1] == key and len(key.read_bytes()) > 32


def test_on_posix_the_backup_check_is_the_mode_as_before(archive, tmp_path):
    target = tmp_path / ".env"
    target.write_text("X=1\n")
    target.chmod(0o644)
    assert archive.shared_mode(target) is True
    target.chmod(0o600)
    assert archive.shared_mode(target) is False


@pytest.mark.parametrize("shared", [True, False])
def test_on_windows_the_password_reads_only_a_private_env(password, monkeypatch, tmp_path, shared):
    fake = FakeAcl(shared)
    monkeypatch.setattr(password, "_on_windows", lambda: True)
    monkeypatch.setattr(password, "_windows_acl", lambda: fake)
    env = tmp_path / ".env"
    env.write_text("BOSS_CONSOLE_PASSWORD=" + "a" * 48 + "\n")
    env.chmod(0o644)  # ignored on Windows: the ACL decides
    if shared:
        with pytest.raises(SystemExit, match="must be private"):
            password.private_env(env)
    else:
        assert password.private_env(env)[0].startswith("BOSS_CONSOLE_PASSWORD=")
    assert fake.checked == [env]


def test_on_windows_a_reset_password_file_is_owner_only_before_it_is_written(
        password, monkeypatch, tmp_path, capsys):
    fake = FakeAcl(False)
    monkeypatch.setattr(password, "_on_windows", lambda: True)
    monkeypatch.setattr(password, "_windows_acl", lambda: fake)
    env = tmp_path / ".env"
    env.write_text("BOSS_CONSOLE_PASSWORD=" + "a" * 48 + "\n")
    password.reset(env, env.read_text().splitlines())
    assert len(fake.secured) == 1 and fake.secured[0].name.startswith(".env.console-")
    assert "a" * 48 not in env.read_text()
    assert "a" * 48 not in capsys.readouterr().out


def test_on_posix_the_password_still_needs_chmod_600(password, tmp_path):
    env = tmp_path / ".env"
    env.write_text("BOSS_CONSOLE_PASSWORD=" + "a" * 48 + "\n")
    env.chmod(0o640)
    with pytest.raises(SystemExit, match=r"chmod 600"):
        password.private_env(env)


class FailingAcl(FakeAcl):
    def secure(self, path):
        raise RuntimeError("icacls could not make it private: Access is denied.")


def test_a_key_file_that_could_not_be_secured_is_removed(archive, monkeypatch, tmp_path):
    monkeypatch.setattr(archive, "_on_windows", lambda: True)
    monkeypatch.setattr(archive, "_windows_acl", lambda: FailingAcl(False))
    with pytest.raises(RuntimeError, match="Access is denied"):
        archive.ensure_key_file(tmp_path / "keys")
    assert not (tmp_path / "keys" / "operator.key").exists()


def test_a_failed_reset_shows_the_real_error_and_leaves_no_temporary(
        password, monkeypatch, tmp_path):
    monkeypatch.setattr(password, "_on_windows", lambda: True)
    monkeypatch.setattr(password, "_windows_acl", lambda: FailingAcl(False))
    env = tmp_path / ".env"
    env.write_text("BOSS_CONSOLE_PASSWORD=" + "a" * 48 + "\n")
    with pytest.raises(RuntimeError, match="Access is denied"):
        password.reset(env, env.read_text().splitlines())
    assert [p.name for p in tmp_path.iterdir()] == [".env"]
    assert "a" * 48 in env.read_text()
