"""CONNECT YOURS REFUSES AT THE PREFLIGHT WHAT THE SETUP WOULD REFUSE (UI re-walk N-9).

Sample › Connect yours › Use this gateway with `http://127.0.0.1:8080` came back `plan.ok: true`
with no warning; the loopback refusal came only after the step-up, when the setup's probe ran.
The preflight (connect_plan) and the probe (pinned_probe) now ask ONE classifier
(sample_projects.url_problem), so they cannot disagree.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from boss_engine.services import sample_projects


def _settings(tmp_path):
    return SimpleNamespace(config_deploy_roots=str(tmp_path), config_target_mounts="",
                           config_reload_urls="", config_reload_commands="")


def _plan(tmp_path, base: str) -> dict:
    folder = tmp_path / "tenants"
    folder.mkdir(exist_ok=True)
    return sample_projects.connect_plan(None, _settings(tmp_path), None,
                                        {"base_url": base, "directory": str(folder)})


@pytest.mark.parametrize("base", ["http://127.0.0.1:8080", "http://localhost:8080",
                                  "http://169.254.169.254", "http://[::ffff:169.254.169.254]",
                                  "http://100.64.1.1", "http://0.0.0.0:9"])
def test_the_preflight_refuses_what_the_probe_refuses(tmp_path, base):
    plan = _plan(tmp_path, base)
    assert plan["ok"] is False and plan["problems"], plan
    why, status = sample_projects.pinned_probe(plan["health_url"])
    assert why == plan["problems"][0] and status is None


def test_a_loopback_gateway_is_said_in_words_at_the_preflight(tmp_path):
    plan = _plan(tmp_path, "http://127.0.0.1:8080")
    assert "loopback" in plan["problems"][0].lower()


def test_a_reachable_address_passes_the_preflight(tmp_path):
    plan = _plan(tmp_path, "http://192.0.2.40:8080")
    assert plan["ok"] is True and plan["problems"] == [], plan


def test_there_is_one_classifier(tmp_path, monkeypatch):
    monkeypatch.setattr(sample_projects, "url_problem", lambda url: ("SAID BY THE ONE CLASSIFIER", []))
    assert _plan(tmp_path, "http://192.0.2.40")["problems"] == ["SAID BY THE ONE CLASSIFIER"]
    assert sample_projects.pinned_probe("http://192.0.2.40/readyz") == ("SAID BY THE ONE CLASSIFIER", None)
