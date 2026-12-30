"""THE MASKS HOLD ON A REAL `docker compose up`, not only in the overlay's text.

2026-12-30, laptop: `compose config` merged the overlay's tmpfs over ~/.codex, yet the container
`soak.py enable` recreated still mounted `volume /home/boss/.codex` (and the login in it): on a
recreate Compose carries the old container's volume mounts over to the new one. So `enable` now
removes the containers before creating them (overlay.rm_command). This test runs that sequence on
a real Docker with a throwaway project shaped like the install (a named volume on the CLI home),
then reads the container's actual mounts. Skipped where Docker is not available.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from soak_harness import docker, overlay  # noqa: E402

IMAGE = "alpine:3.20"


def _docker_ok() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "compose", "version"], capture_output=True,
                              timeout=20).returncode == 0 and \
            subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


pytestmark = pytest.mark.skipif(not _docker_ok(), reason="needs a Docker daemon with compose")


def _run(args: list[str], timeout: float = 180) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def test_enable_sequence_replaces_the_cli_home_volume_with_the_read_only_mask(tmp_path):
    root = tmp_path / "src"
    (root / "engine" / "boss_engine" / "services").mkdir(parents=True)
    (root / "engine" / "boss_engine" / "services" / "cli_harness.py").write_text(
        'A = Spec(home_env="CODEX_HOME", default_home="~/.codex")\n')
    (root / "Dockerfile.community").write_text("ENV HOME=/home/boss\n")
    base = {"services": {"engine": {
        "image": IMAGE, "command": ["sleep", "300"], "user": "100:101",
        "volumes": ["cli_home:/home/boss/.codex", "data:/data"]}},
        "volumes": {"cli_home": {}, "data": {}}}
    base_file = tmp_path / "compose.yml"
    base_file.write_text(yaml.safe_dump(base))
    doc = overlay.load(base_file)
    assert overlay.classify(doc)["executors"] == ["engine"]
    over_file = tmp_path / "soak.yml"
    over_text = overlay.generate(doc, root).replace(
        overlay.FIXTURE_SOURCE, str(tmp_path))                 # any read-only dir will do
    over_file.write_text(over_text)
    project = f"bosssoaktest{uuid.uuid4().hex[:8]}"
    plain = ["docker", "compose", "-p", project, "-f", str(base_file)]
    masked = plain + ["-f", str(over_file)]
    container = f"{project}-engine-1"
    try:
        assert _run(["docker", "pull", "-q", IMAGE], 300).returncode == 0, "pull the test image"
        # The install as it runs: the CLI home is a named volume holding a login.
        done = _run(plain + ["up", "-d", "--no-build", "engine"])
        assert done.returncode == 0, done.stderr[-500:]
        assert _run(["docker", "exec", "-u", "0", container, "sh", "-c",
                     "echo '{}' > /home/boss/.codex/auth.json"]).returncode == 0
        assert (docker.mounts(container) or {})["/home/boss/.codex"]["type"] == "volume"
        # `soak.py enable`'s sequence: remove, then create.
        for cmd in (overlay.rm_command(masked, ["engine"], []),
                    overlay.up_command(masked, ["engine"], [])):
            done = _run(cmd)
            assert done.returncode == 0, done.stderr[-500:]
        live = docker.mounts(container)
        assert live is not None
        assert overlay.mask_problems({}, doc, ["engine"], root, live={"engine": live}) == []
        assert live["/data"]["type"] == "volume", "every other mount is kept"
        probe = docker.model_probe([], ["/home/boss"], list(overlay.LOGIN_FILES))
        found = docker.parse_model_probe(docker.exec_(container, probe))
        assert found is not None and found["logins"] == [], "the volume's login is out of reach"
        write = _run(["docker", "exec", container, "sh", "-c",
                      "echo x > /home/boss/.codex/auth.json"])
        assert write.returncode != 0, "nothing running as the service's uid can restore a login"
        # And `disable` puts the volume, with its login, back.
        for cmd in (overlay.rm_command(plain, ["engine"], []),
                    overlay.up_command(plain, ["engine"], [])):
            assert _run(cmd).returncode == 0
        assert (docker.mounts(container) or {})["/home/boss/.codex"]["type"] == "volume"
        assert _run(["docker", "exec", container, "test", "-s",
                     "/home/boss/.codex/auth.json"]).returncode == 0, "the login was never touched"
    finally:
        _run(plain + ["down", "-v", "--remove-orphans"])
