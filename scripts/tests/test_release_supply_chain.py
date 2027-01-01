"""The release supply chain (.github/workflows/release.yml, scripts/release/) keeps its promises.

- every image the installer builds and every shipped package gets an SBOM: the workflow's
  matrix comes from scripts/release/release_plan.py, which reads the compose file and the tree,
  so a new image or package cannot be left out;
- every action is pinned to a commit, the default token is read-only, and only the signing and
  publishing jobs get more; nothing is uploaded or pushed off a tag, and no image is pushed
  unless the repository opts in (vars.BOSS_PUBLISH_IMAGES);
- the verifier users run fails closed on a changed, missing, unlisted or escaping file;
- the tool installer pins a checksum for every platform it accepts.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/release.yml"
REL = ROOT / "scripts/release"
sys.path.insert(0, str(REL))

import pnpm_sbom  # noqa: E402
import release_plan  # noqa: E402


def _wf() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _jobs() -> dict:
    return _wf()["jobs"]


# -- the workflow ------------------------------------------------------------------------------

def test_every_action_is_pinned_to_a_commit():
    uses = re.findall(r"uses:\s*([^\s#]+)", WORKFLOW.read_text(encoding="utf-8"))
    assert uses
    loose = [u for u in uses if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", u)]
    assert not loose, f"actions not pinned to a commit SHA: {loose}"


def test_the_default_token_is_read_only_and_only_signing_jobs_get_more():
    wf = _wf()
    assert wf["permissions"] == {"contents": "read"}
    elevated = {name: job.get("permissions") for name, job in wf["jobs"].items() if job.get("permissions")}
    assert set(elevated) == {"attest", "publish", "publish-images"}
    assert elevated["attest"] == {"contents": "read", "id-token": "write", "attestations": "write"}
    assert elevated["publish"] == {"contents": "write"}
    assert elevated["publish-images"] == {"contents": "read", "packages": "write", "id-token": "write"}


def test_nothing_is_uploaded_or_pushed_off_a_tag():
    jobs = _jobs()
    tag_push = "startsWith(github.ref, 'refs/tags/v') && github.event_name == 'push'"
    assert tag_push in jobs["publish"]["if"]
    assert tag_push in jobs["publish-images"]["if"]
    assert "vars.BOSS_PUBLISH_IMAGES == 'true'" in jobs["publish-images"]["if"]
    assert set(jobs["publish"]["needs"]) >= {"attest", "version-guard"}
    # the only image push outside publish-images is to the job-local registry
    text = WORKFLOW.read_text(encoding="utf-8")
    for name, job in jobs.items():
        if name == "publish-images":
            continue
        body = yaml.safe_dump(job)
        assert "push: true" not in body, name
        assert "ghcr.io" not in body, name
    assert "docker push -q \"$local_ref\"" in text and 'local_ref="localhost:5000/' in text


def test_the_image_matrix_is_the_plan_not_a_hand_list():
    jobs = _jobs()
    for name in ("images", "publish-images"):
        assert jobs[name]["strategy"]["matrix"]["image"] == "${{ fromJSON(needs.plan.outputs.images) }}"
    plan = "\n".join(s.get("run", "") for s in jobs["plan"]["steps"])
    assert "release_plan.py images" in plan


def test_signing_is_keyless_and_verified_the_way_users_verify():
    attest = "\n".join(s.get("run", "") or "" for s in _jobs()["attest"]["steps"])
    assert "cosign sign-blob --yes --bundle" in attest
    assert "--key" not in attest
    assert "verify-release.sh --dir" in attest and "--signature cosign" in attest and "--signature gh" in attest
    used = [s.get("uses", "") for s in _jobs()["attest"]["steps"]]
    assert any(u.startswith("actions/attest-build-provenance@") for u in used)


# -- the plan ----------------------------------------------------------------------------------

def test_every_compose_build_is_an_image_in_the_plan():
    compose = yaml.safe_load((ROOT / "scripts/install/community-compose.yml").read_text(encoding="utf-8"))
    built = {name for name, svc in compose["services"].items() if svc.get("build")}
    planned = set()
    for entry in release_plan.images():
        planned.update(entry["services"].split(","))
        assert (ROOT / entry["dockerfile"]).is_file(), entry
        assert (ROOT / entry["context"]).is_dir(), entry
    assert built == planned
    by_name = {e["name"]: e for e in release_plan.images()}
    assert {"api", "worker", "web", "egress", "db"} <= set(by_name)
    # built with the installer's build args at their defaults (the web bundle refuses to build
    # without its API URL), and never with an unexpanded ${...}
    assert "NEXT_PUBLIC_BOSS_API_URL=http://127.0.0.1:8000" in by_name["web"]["build_args"].splitlines()
    assert "BOSS_TOOLCHAINS=java,go" in by_name["api"]["build_args"].splitlines()
    assert all("${" not in e["build_args"] for e in by_name.values())


def test_every_package_directory_is_in_the_plan():
    paths = {p["path"] for p in release_plan.packages()}
    assert {"engine", "metatron", "apps/api", "apps/web", "packages/api-client"} <= paths
    for parent in release_plan.PACKAGE_PARENTS:
        for child in (ROOT / parent).iterdir():
            if child.is_dir() and any((child / m).is_file() for m in release_plan.MANIFESTS):
                assert child.relative_to(ROOT).as_posix() in paths, child


def test_a_pnpm_workspace_package_resolves_its_own_closure():
    doc = pnpm_sbom.build("apps/web", "0.0.0-test")
    assert doc["bomFormat"] == "CycloneDX" and doc["specVersion"] == "1.6"
    comps = doc["components"]
    assert comps and all(c["scope"] in ("required", "excluded") for c in comps)
    assert all(c["purl"].startswith("pkg:npm/") and "link:" not in c["version"] for c in comps)
    lock = yaml.safe_load((ROOT / "pnpm-lock.yaml").read_text(encoding="utf-8"))
    direct = lock["importers"]["apps/web"].get("dependencies") or {}
    names = {c["name"] for c in comps if c["scope"] == "required"}
    linked = {n for n, spec in direct.items() if str(spec.get("version", "")).startswith("link:")}
    assert set(direct) - linked <= names
    assert any(c.get("hashes") for c in comps)


# -- the tools ---------------------------------------------------------------------------------

def test_every_tool_platform_has_a_pinned_checksum():
    text = (REL / "install-tools.sh").read_text(encoding="utf-8")
    pins = dict(re.findall(r"^((?:SYFT|COSIGN)_SHA256_\w+)=(\S*)$", text, re.M))
    assert len(pins) == 6
    bad = {k: v for k, v in pins.items() if not re.fullmatch(r"[0-9a-f]{64}", v)}
    assert not bad, f"unpinned tool checksums: {sorted(bad)}"


def test_image_signing_refuses_a_tag():
    r = subprocess.run(["bash", str(REL / "sign-image.sh"), "--ref", "ghcr.io/x/boss:1.0", "--sbom", "/dev/null"],
                       capture_output=True, text=True)
    assert r.returncode == 2 and "digest" in r.stderr


# -- the verifier ------------------------------------------------------------------------------

def _bundle(tmp_path: Path) -> Path:
    d = tmp_path / "rel"
    d.mkdir()
    (d / "boss-source.cdx.json").write_text(json.dumps({"bomFormat": "CycloneDX"}))
    (d / "install.sh").write_text("#!/bin/sh\necho hi\n")
    lines = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}" for p in sorted(d.iterdir())]
    (d / "SHA256SUMS").write_text("\n".join(lines) + "\n")
    return d


def _verify(d: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(REL / "verify-release.sh"), "--dir", str(d), *extra],
                          capture_output=True, text=True)


def test_the_verifier_passes_an_intact_bundle(tmp_path):
    r = _verify(_bundle(tmp_path), "--signature", "skip", "--strict")
    assert r.returncode == 0, r.stderr
    assert "2 files match" in r.stdout


@pytest.mark.parametrize("break_it, message", [
    (lambda d: (d / "install.sh").write_text("#!/bin/sh\ncurl evil\n"), "mismatch"),
    (lambda d: (d / "install.sh").unlink(), "missing"),
    (lambda d: (d / "SHA256SUMS").write_text(f"{'0' * 64}  ../escape\n"), "outside"),
    (lambda d: (d / "SHA256SUMS").write_text(""), "lists no files"),
])
def test_the_verifier_fails_closed(tmp_path, break_it, message):
    d = _bundle(tmp_path)
    break_it(d)
    r = _verify(d, "--signature", "skip")
    assert r.returncode == 1 and message in r.stderr


def test_strict_refuses_an_unlisted_file(tmp_path):
    d = _bundle(tmp_path)
    (d / "surprise.sh").write_text("x")
    assert _verify(d, "--signature", "skip").returncode == 0
    r = _verify(d, "--signature", "skip", "--strict")
    assert r.returncode == 1 and "not listed" in r.stderr


def test_a_signature_check_without_its_bundle_fails(tmp_path):
    r = subprocess.run(["bash", str(REL / "verify-release.sh"), "--dir", str(_bundle(tmp_path)),
                        "--signature", "cosign"], capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin", "COSIGN": shutil.which("true") or "/usr/bin/true"})
    assert r.returncode == 1 and "SHA256SUMS.sigstore.json" in r.stderr
