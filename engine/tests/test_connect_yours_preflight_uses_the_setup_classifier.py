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


def test_the_loopback_refusal_gives_gateway_advice_not_run_recovery(tmp_path):
    """UI re-walk 2 M-7: the refusal ended "in Infra › Fleet › the target, set the health URL …
    then retry the step": run-recovery words, where there is no target or step yet."""
    said = _plan(tmp_path, "http://127.0.0.1:8080")["problems"][0]
    assert "Base URL" in said and "retry the step" not in said and "Infra › Fleet › the target" not in said


@pytest.mark.parametrize("base", ["http://127.0.0.1:8080", "http://169.254.169.254"])
def test_setup_refuses_the_gateway_the_preflight_refuses_before_anything_exists(base):
    """UI re-walk 2 N-9: Set up sample posted a loopback gateway the preflight had refused. The
    setup now refuses it (422 gateway_refused, the same words) before a project or a job exists:
    the refusal is raised before the context's database is touched."""
    class NoDatabase:
        @property
        def engine(self):
            raise AssertionError("refused before the database")

    with pytest.raises(sample_projects.SampleError) as refused:
        sample_projects.start_setup(NoDatabase(), sample_projects.GATEWAY,
                                    options={"gateway": {"mode": "connect", "base_url": base,
                                                         "directory": "/srv/t"}})
    assert refused.value.status == 422 and refused.value.code == "gateway_refused"
    assert refused.value.message == sample_projects.url_problem(base + "/readyz")[0]
