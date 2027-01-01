"""A machine that cannot lower a container's OOM score still installs (BOSS_NO_NEGATIVE_OOM).

Nested Docker, rootless and hardened runtimes refuse to create a container whose
oom_score_adj is negative (the write needs CAP_SYS_RESOURCE the runtime does not have), which
stopped the README install on a cloud box at "Database or API did not start". The installer
detects that exact refusal at first start, records BOSS_NO_NEGATIVE_OOM=1 in .env, and retries;
scripts/install/compose_files.sh — the ONE compose-file resolver every lifecycle path uses —
then overrides every negative oom_score_adj of community-compose.yml to 0 (positive ones keep
working: builds still die before BOSS's own services).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
RESOLVER = ROOT / "scripts/install/compose_files.sh"
COMPOSE = ROOT / "scripts/install/community-compose.yml"


def _resolve(env_file: Path) -> list[str]:
    result = subprocess.run(["bash", str(RESOLVER), str(ROOT), str(env_file)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return result.stdout.split()


def _oom_services(negative: bool) -> set[str]:
    doc = yaml.safe_load(COMPOSE.read_text())
    return {name for name, svc in doc["services"].items()
            if isinstance(svc, dict) and isinstance(svc.get("oom_score_adj"), int)
            and (svc["oom_score_adj"] < 0) == negative}


def test_without_the_flag_no_overlay_is_added(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("BOSS_INSTALL_TIER=dev\n")
    args = _resolve(env_file)
    assert not any("no-negative-oom" in a for a in args)


def test_the_flag_overrides_every_negative_oom_score_and_no_positive_one(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("BOSS_NO_NEGATIVE_OOM=1\n")
    fake_root = tmp_path / "root"
    (fake_root / "scripts/install").mkdir(parents=True)
    (fake_root / "scripts/install/community-compose.yml").write_text(COMPOSE.read_text())
    result = subprocess.run(["bash", str(RESOLVER), str(fake_root), str(env_file)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    args = result.stdout.split()
    overlay_args = [a for a in args if a.endswith("no-negative-oom.compose.yml")]
    assert overlay_args, f"the resolver added no overlay: {args}"
    # The overlay comes AFTER the base file, so its values win the merge.
    base_at = [i for i, a in enumerate(args) if a.endswith("community-compose.yml")][0]
    assert args.index(overlay_args[0]) > base_at
    overlay_path = fake_root / ".boss/no-negative-oom.compose.yml"
    overlay = yaml.safe_load(overlay_path.read_text())
    assert set(overlay["services"]) == _oom_services(negative=True)
    assert set(overlay["services"]).isdisjoint(_oom_services(negative=False))
    for svc in overlay["services"].values():
        assert svc == {"oom_score_adj": 0}


def test_the_flag_never_hides_a_broken_base_compose(tmp_path):
    """A missing base compose fails the resolve loudly instead of writing an empty overlay."""
    env_file = tmp_path / ".env"
    env_file.write_text("BOSS_NO_NEGATIVE_OOM=1\n")
    fake_root = tmp_path / "root"
    (fake_root / "scripts/install").mkdir(parents=True)
    result = subprocess.run(["bash", str(RESOLVER), str(fake_root), str(env_file)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode != 0


def test_the_installer_recovers_from_the_refusal_and_records_the_flag():
    install = (ROOT / "install.sh").read_text()
    recover = install.index("oom_score_adj: Permission denied")
    assert "BOSS_NO_NEGATIVE_OOM=1" in install
    # The recovery sits on the first `up`, before the stack-failure death.
    assert recover < install.index("The stack did not start.")
    # And the resolver, not the installer alone, owns the overlay: every lifecycle path gets it.
    resolver = RESOLVER.read_text()
    assert "BOSS_NO_NEGATIVE_OOM=1" in resolver
    assert "no-negative-oom.compose.yml" in resolver


@pytest.mark.parametrize("negative", [True, False])
def test_the_compose_file_still_declares_oom_scores(negative):
    """The base file keeps its OOM design on every normal machine: this guard fails if someone
    'fixes' the cloud shape by deleting the scores instead."""
    assert _oom_services(negative), f"community-compose.yml lost its {'negative' if negative else 'positive'} oom_score_adj values"
