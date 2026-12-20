"""MT-11 release engineering plumbing tests (`BOSSAPP-1382`).

Covers:
1. Packaging (`package-release.sh`) + checksum verification (`verify-release.sh`) passing on valid
   archives and failing closed on tampered archives.
2. Standalone zero-Python installer (`install-metatron.sh`) working with NO `python3` in PATH,
   refusing an archive whose SHA-256 does not match SHA256SUMS, and downloading from the default
   GitHub release URL (or the override) when no source is given.
3. GitHub artifact attestation checks: verified with `gh` when it is available, a clear note when
   it is not, refused when `gh attestation verify` fails or when required and gh is missing.
4. `boss metatron` running the Rust binary with NO `python3` in PATH (and never leaking API keys);
   the retired Python terminal and its `--legacy` path are gone.
5. Upgrade path refreshing the verified Rust binary.
6. Homebrew formula renderer (`render-homebrew-formula.sh`) generating valid multi-arch Ruby.
"""

from __future__ import annotations

import os
import platform
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BOSS_SH = ROOT / "scripts" / "install" / "boss.sh"
MT_SCRIPTS = ROOT / "metatron" / "scripts"


def _os_arch() -> tuple[str, str]:
    sys_name = platform.system().lower()
    os_tok = "darwin" if sys_name == "darwin" else "linux"
    mach = platform.machine().lower()
    arch_tok = "arm64" if mach in {"arm64", "aarch64"} else "x86_64"
    return os_tok, arch_tok


def _make_fake_rust_binary(path: Path, version: str = "0.1.0-test") -> None:
    path.write_text(
        f"#!/bin/sh\n"
        f"if [ \"$1\" = \"--version\" ]; then echo 'metatron {version}'; exit 0; fi\n"
        f"printf 'RUST_METATRON_OK url=%s project=%s has_key=%s args=%s\\n' "
        f"\"$BOSS_API_URL\" \"$BOSS_PROJECT_ID\" \"$([ -n \"$BOSS_API_KEY\" ] && echo yes || echo no)\" \"$*\"\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def _no_python_path(tmp_path: Path) -> str:
    """Create a minimal PATH directory with POSIX tools needed by boss.sh/install-metatron.sh
    and STRICTLY NO python/python3 binary."""
    bin_dir = tmp_path / "no_py_bin"
    bin_dir.mkdir(exist_ok=True)
    for tool in [
        "bash", "sh", "awk", "sed", "grep", "cut", "head", "tail", "tr", "cat",
        "mkdir", "cp", "mv", "rm", "chmod", "dirname", "basename", "uname",
        "mktemp", "tar", "find", "shasum", "sha256sum", "cksum", "env",
    ]:
        found = shutil.which(tool)
        if found:
            target = bin_dir / tool
            if not target.exists():
                target.symlink_to(found)
    assert not (bin_dir / "python").exists()
    assert not (bin_dir / "python3").exists()
    return str(bin_dir)


def _make_fake_install(tmp_path: Path) -> Path:
    inst = tmp_path / "install"
    (inst / "scripts" / "install").mkdir(parents=True)
    (inst / "metatron" / "scripts").mkdir(parents=True)
    shutil.copy2(BOSS_SH, inst / "scripts" / "install" / "boss.sh")
    for name in ["install-metatron.sh", "verify-release.sh"]:
        src = MT_SCRIPTS / name
        dst = inst / "metatron" / "scripts" / name
        shutil.copy2(src, dst)
        dst.chmod(0o755)
    # Minimal .env + compose stub so boss.sh `need_install` succeeds without Docker
    (inst / "scripts" / "install" / "community-compose.yml").write_text(
        "services: {}\n",
        encoding="utf-8",
    )
    (inst / ".env").write_text(
        "BOSS_API_PORT=8123\n"
        "BOSS_DEFAULT_PROJECT_ID=boss-dogfood\n"
        "BOSS_HOST_API_KEY=boss_pat_fake_host_key_for_test\n",
        encoding="utf-8",
    )
    return inst


def test_package_and_verify_release_checksum_passes_and_fails_on_tamper(tmp_path: Path) -> None:
    os_tok, arch_tok = _os_arch()
    fake_bin = tmp_path / "metatron"
    _make_fake_rust_binary(fake_bin)
    out_dir = tmp_path / "dist"

    pkg = subprocess.run(
        [
            "bash",
            str(MT_SCRIPTS / "package-release.sh"),
            "--bin", str(fake_bin),
            "--version", "0.1.0",
            "--os", os_tok,
            "--arch", arch_tok,
            "--out-dir", str(out_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert pkg.returncode == 0, pkg.stderr
    archive = Path(pkg.stdout.strip())
    assert archive.is_file()
    sums = out_dir / "SHA256SUMS"
    assert sums.is_file()

    # Valid archive passes verification
    ok = subprocess.run(
        [
            "bash",
            str(MT_SCRIPTS / "verify-release.sh"),
            "--archive", str(archive),
            "--checksums", str(sums),
            "--attestation", "skip",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout.startswith("OK ")

    # Tampered archive MUST fail closed!
    archive.write_bytes(archive.read_bytes() + b"TAMPERED")
    bad = subprocess.run(
        [
            "bash",
            str(MT_SCRIPTS / "verify-release.sh"),
            "--archive", str(archive),
            "--checksums", str(sums),
            "--attestation", "skip",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0
    assert "SHA-256 mismatch" in bad.stderr


def test_install_and_boss_metatron_rust_run_with_zero_python(
    tmp_path: Path,
) -> None:
    os_tok, arch_tok = _os_arch()
    inst = _make_fake_install(tmp_path)
    no_py_path = _no_python_path(tmp_path)

    # 1. Package a release archive for this OS/arch
    src_bin = tmp_path / "src_metatron"
    _make_fake_rust_binary(src_bin, version="0.1.0-mt11")
    rel_dir = tmp_path / "release_dir"
    subprocess.run(
        [
            "bash",
            str(MT_SCRIPTS / "package-release.sh"),
            "--bin", str(src_bin),
            "--version", "0.1.0",
            "--os", os_tok,
            "--arch", arch_tok,
            "--out-dir", str(rel_dir),
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    # 2. Install via `boss metatron --install-binary --from-dir ...` with NO python3 in PATH!
    env_no_py = {"PATH": no_py_path, "HOME": str(tmp_path)}
    install_res = subprocess.run(
        [
            "bash",
            str(inst / "scripts" / "install" / "boss.sh"),
            "--dir", str(inst),
            "metatron",
            "--install-binary",
            "--from-dir", str(rel_dir),
        ],
        env=env_no_py,
        capture_output=True,
        text=True,
        check=False,
    )
    assert install_res.returncode == 0, install_res.stderr
    installed_bin = inst / "bin" / "metatron"
    assert installed_bin.is_file()
    assert bool(installed_bin.stat().st_mode & stat.S_IXUSR)

    # 3. `boss metatron` (default Step 4 when binary installed) AND `boss metatron --rust`
    # both run cleanly on a machine with ZERO Python!
    for extra in [[], ["--rust"]]:
        run_res = subprocess.run(
            [
                "bash",
                str(inst / "scripts" / "install" / "boss.sh"),
                "--dir", str(inst),
                "metatron",
                *extra,
                "--plain",
            ],
            env=env_no_py,
            capture_output=True,
            text=True,
            check=False,
        )
        assert run_res.returncode == 0, run_res.stderr
        assert "RUST_METATRON_OK" in run_res.stdout
        assert "has_key=yes" in run_res.stdout
        assert "boss_pat_fake_host_key_for_test" not in run_res.stdout
        assert "boss_pat_fake_host_key_for_test" not in run_res.stderr

    # 4. The retired Python terminal is gone from the repo, and boss.sh has no --legacy path.
    assert not (ROOT / "scripts" / "metatron_tui.py").exists()
    boss_text = BOSS_SH.read_text(encoding="utf-8")
    assert "--legacy" not in boss_text and "metatron_tui" not in boss_text


def test_render_homebrew_formula_generates_multi_arch_ruby(tmp_path: Path) -> None:
    sums = tmp_path / "SHA256SUMS"
    sums.write_text(
        "1111111111111111111111111111111111111111111111111111111111111111  metatron-0.2.0-darwin-arm64.tar.gz\n"
        "2222222222222222222222222222222222222222222222222222222222222222  metatron-0.2.0-darwin-x86_64.tar.gz\n"
        "3333333333333333333333333333333333333333333333333333333333333333  metatron-0.2.0-linux-arm64.tar.gz\n"
        "4444444444444444444444444444444444444444444444444444444444444444  metatron-0.2.0-linux-x86_64.tar.gz\n",
        encoding="utf-8",
    )
    out = tmp_path / "Formula" / "metatron.rb"
    res = subprocess.run(
        [
            "bash",
            str(MT_SCRIPTS / "render-homebrew-formula.sh"),
            "--version", "0.2.0",
            "--base-url", "https://github.com/seanventures/boss/releases/download/metatron-v0.2.0",
            "--checksums", str(sums),
            "--out", str(out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    rb = out.read_text(encoding="utf-8")
    assert "class Metatron < Formula" in rb
    assert 'version "0.2.0"' in rb
    assert "1111111111111111111111111111111111111111111111111111111111111111" in rb
    assert "4444444444444444444444444444444444444444444444444444444444444444" in rb


def test_boss_upgrade_installs_the_verified_rust_binary(
    tmp_path: Path,
) -> None:
    """MT-11 upgrade-path test: `boss upgrade` with a release source installs the verified Rust
    binary, and `boss metatron` then runs it with ZERO Python."""
    os_tok, arch_tok = _os_arch()
    inst = _make_fake_install(tmp_path)
    # Stub upgrade.sh to succeed without touching git/docker
    upgrade_sh = inst / "scripts" / "install" / "upgrade.sh"
    upgrade_sh.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    upgrade_sh.chmod(0o755)

    assert not (inst / "bin" / "metatron").exists()

    # Build a release bundle and run `boss upgrade` with BOSS_METATRON_RELEASE_DIR set.
    src_bin = tmp_path / "upgraded_metatron"
    _make_fake_rust_binary(src_bin, version="0.2.0-upgraded")
    rel_dir = tmp_path / "upgrade_release"
    subprocess.run(
        [
            "bash",
            str(MT_SCRIPTS / "package-release.sh"),
            "--bin", str(src_bin),
            "--version", "0.2.0",
            "--os", os_tok,
            "--arch", arch_tok,
            "--out-dir", str(rel_dir),
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    env_upg = dict(os.environ)
    env_upg["BOSS_METATRON_RELEASE_DIR"] = str(rel_dir)
    upg = subprocess.run(
        [
            "bash",
            str(inst / "scripts" / "install" / "boss.sh"),
            "--dir", str(inst),
            "upgrade",
        ],
        env=env_upg,
        capture_output=True,
        text=True,
        check=False,
    )
    assert upg.returncode == 0, upg.stderr
    assert (inst / "bin" / "metatron").is_file()

    # After upgrade: `boss metatron` launches the new verified Rust binary with ZERO Python!
    no_py_path = _no_python_path(tmp_path)
    after = subprocess.run(
        [
            "bash",
            str(inst / "scripts" / "install" / "boss.sh"),
            "--dir", str(inst),
            "metatron",
            "--plain",
        ],
        env={"PATH": no_py_path, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert after.returncode == 0, after.stderr
    assert "RUST_METATRON_OK" in after.stdout


# ---- the installer: checksum, default URL, attestation --------------------------------------

def _release(tmp_path: Path, name: str = "rel", version: str = "0.3.0") -> Path:
    os_tok, arch_tok = _os_arch()
    src_bin = tmp_path / f"{name}_bin"
    _make_fake_rust_binary(src_bin, version=version)
    rel_dir = tmp_path / name
    subprocess.run(
        ["bash", str(MT_SCRIPTS / "package-release.sh"), "--bin", str(src_bin),
         "--version", version, "--os", os_tok, "--arch", arch_tok, "--out-dir", str(rel_dir)],
        check=True, capture_output=True, text=True,
    )
    return rel_dir


def _fake_tools(tmp_path: Path, rel_dir: Path, gh: str | None) -> dict[str, str]:
    """A PATH whose curl serves files from rel_dir (logging each URL) and whose gh, when given,
    is a script body; no real network, no real gh."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(exist_ok=True)
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/bin/sh\nout=; url=\n"
        "while [ \"$#\" -gt 0 ]; do\n"
        "  case \"$1\" in -o) out=\"$2\"; shift 2; continue ;; http*) url=\"$1\" ;; esac\n"
        "  shift\ndone\n"
        "printf '%s\\n' \"$url\" >> \"$FAKE_CURL_LOG\"\n"
        "f=\"$FAKE_RELEASE_DIR/${url##*/}\"\n"
        "[ -f \"$f\" ] || exit 22\n"
        "cp \"$f\" \"$out\"\n",
        encoding="utf-8",
    )
    curl.chmod(0o755)
    if gh is not None:
        (bin_dir / "gh").write_text("#!/bin/sh\n" + gh, encoding="utf-8")
        (bin_dir / "gh").chmod(0o755)
    no_py = _no_python_path(tmp_path)
    for tool in ("curl", "gh"):
        link = Path(no_py) / tool
        if link.is_symlink() or link.exists():
            link.unlink()
    return {
        "PATH": f"{bin_dir}:{no_py}",
        "HOME": str(tmp_path),
        "FAKE_RELEASE_DIR": str(rel_dir),
        "FAKE_CURL_LOG": str(tmp_path / "curl.log"),
    }


def _install(env: dict[str, str], bin_dir: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(MT_SCRIPTS / "install-metatron.sh"), "--bin-dir", str(bin_dir), *args],
        env=env, capture_output=True, text=True, check=False,
    )


def test_the_installer_refuses_an_archive_whose_checksum_does_not_match(tmp_path: Path) -> None:
    rel_dir = _release(tmp_path)
    archive = next(rel_dir.glob("metatron-*.tar.gz"))
    archive.write_bytes(archive.read_bytes() + b"TAMPERED")
    bin_dir = tmp_path / "bin"
    # From a local bundle and from a download: both refuse, and nothing is installed.
    for args in (("--from-dir", str(rel_dir)), ()):
        env = _fake_tools(tmp_path, rel_dir, gh=None)
        res = _install(env, bin_dir, *args)
        assert res.returncode != 0, res.stdout
        assert "SHA-256 mismatch" in res.stderr
        assert "refusing" in res.stderr
        assert not (bin_dir / "metatron").exists()


def test_the_installer_downloads_from_the_default_release_url_and_honours_the_override(
    tmp_path: Path,
) -> None:
    rel_dir = _release(tmp_path)
    env = _fake_tools(tmp_path, rel_dir, gh=None)
    res = _install(env, tmp_path / "bin")
    assert res.returncode == 0, res.stderr
    urls = Path(env["FAKE_CURL_LOG"]).read_text().split()
    assert urls[0] == "https://github.com/seanventures/boss/releases/latest/download/SHA256SUMS"
    assert urls[1].startswith("https://github.com/seanventures/boss/releases/latest/download/metatron-")
    # No gh here: a clear note that only the checksum was checked, never a silent pass.
    assert "GitHub CLI (gh) not found" in res.stderr
    assert "gh attestation verify" in res.stderr
    assert (tmp_path / "bin" / "metatron").is_file()

    Path(env["FAKE_CURL_LOG"]).unlink()
    res = _install(dict(env, BOSS_METATRON_RELEASE_URL="https://mirror.example/metatron"),
                   tmp_path / "bin2")
    assert res.returncode == 0, res.stderr
    assert Path(env["FAKE_CURL_LOG"]).read_text().split()[0] == "https://mirror.example/metatron/SHA256SUMS"

    Path(env["FAKE_CURL_LOG"]).unlink()
    res = _install(env, tmp_path / "bin3", "--tag", "v9.9.9")
    assert res.returncode == 0, res.stderr
    assert Path(env["FAKE_CURL_LOG"]).read_text().split()[0] == (
        "https://github.com/seanventures/boss/releases/download/v9.9.9/SHA256SUMS")


def test_the_installer_verifies_the_attestation_with_gh_and_refuses_a_failure(tmp_path: Path) -> None:
    rel_dir = _release(tmp_path)
    calls = tmp_path / "gh.log"
    ok_gh = (f"printf '%s\\n' \"$*\" >> '{calls}'\n"
             "case \"$1 $2\" in 'auth status') exit 0 ;; 'attestation verify') exit 0 ;; esac\nexit 1\n")
    env = _fake_tools(tmp_path, rel_dir, gh=ok_gh)
    res = _install(env, tmp_path / "bin")
    assert res.returncode == 0, res.stderr
    verify = [line for line in calls.read_text().splitlines() if line.startswith("attestation verify")]
    assert len(verify) == 1 and verify[0].endswith("--repo seanventures/boss")

    bad_gh = ("case \"$1 $2\" in 'auth status') exit 0 ;; "
              "'attestation verify') echo 'no matching attestations found' >&2; exit 1 ;; esac\nexit 1\n")
    env = _fake_tools(tmp_path, rel_dir, gh=bad_gh)
    res = _install(env, tmp_path / "bin_bad")
    assert res.returncode != 0
    assert "did NOT verify" in res.stderr
    assert not (tmp_path / "bin_bad" / "metatron").exists()


def test_a_required_attestation_is_refused_without_gh_or_without_a_sign_in(tmp_path: Path) -> None:
    rel_dir = _release(tmp_path)
    env = _fake_tools(tmp_path, rel_dir, gh=None)
    res = _install(env, tmp_path / "bin", "--attestation", "require")
    assert res.returncode != 0
    assert "needs the GitHub CLI (gh)" in res.stderr
    assert not (tmp_path / "bin" / "metatron").exists()

    signed_out = "case \"$1 $2\" in 'auth status') exit 1 ;; esac\nexit 1\n"
    env = _fake_tools(tmp_path, rel_dir, gh=signed_out)
    res = _install(env, tmp_path / "bin", "--attestation", "require")
    assert res.returncode != 0
    assert "gh auth login" in res.stderr
    res = _install(env, tmp_path / "bin")  # auto: says so, relies on the checksum
    assert res.returncode == 0, res.stderr
    assert "gh is not signed in" in res.stderr


def test_the_release_workflow_attests_with_least_privilege() -> None:
    yaml = __import__("pytest").importorskip("yaml")
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "metatron.yml").read_text(encoding="utf-8"))
    assert wf["permissions"] == {"contents": "read"}
    jobs = wf["jobs"]
    assert jobs["attest"]["permissions"] == {
        "contents": "read", "id-token": "write", "attestations": "write"}
    assert jobs["publish"]["permissions"] == {"contents": "write"}
    for name, job in jobs.items():
        if name not in {"attest", "publish"}:
            assert "permissions" not in job, name
    attest_steps = jobs["attest"]["steps"]
    uses = [step.get("uses", "") for step in attest_steps]
    assert any(u.startswith("actions/attest-build-provenance@") and len(u.split("@")[1]) == 40
               for u in uses), "attest-build-provenance pinned by commit SHA"
    assert "workflow_dispatch" in jobs["attest"]["if"]
    assert "workflow_dispatch" not in jobs["publish"]["if"], "a dispatch is a dry run: no upload"
    assert "secrets." not in (ROOT / ".github" / "workflows" / "metatron.yml").read_text()
