"""Tests never call a real model: under pytest a Vigil agent step whose engine calls a model is
refused, unless BOSS_VIGIL_TESTS_REAL_ENGINE=1 says so on purpose. Tests pin the scripted
conformance engine."""
from __future__ import annotations

import pytest

from boss_engine.vigil import capabilities as caps
from boss_engine.vigil import engines
from boss_engine.vigil.settings import VigilSettings


def _settings(engine: str) -> VigilSettings:
    return VigilSettings().merged({"validator": {"engine": engine},
                                   "root_cause": {"engine": engine}})


def test_a_real_engine_is_refused_under_pytest(monkeypatch):
    monkeypatch.delenv(engines.REAL_ENGINE_OPT_IN, raising=False)
    for role in engines.ROLES:
        with pytest.raises(engines.RealEngineInTests) as caught:
            engines.agent_engine(role, _settings("claude_code"))
        assert "scripted" in str(caught.value)
        with pytest.raises(engines.RealEngineInTests):
            engines.agent_engine(role, _settings("codex"))


def test_the_scripted_engine_and_the_explicit_opt_in_pass(monkeypatch):
    monkeypatch.delenv(engines.REAL_ENGINE_OPT_IN, raising=False)
    assert engines.agent_engine("root_cause", _settings("scripted")) == ("scripted", "")
    monkeypatch.setenv(engines.REAL_ENGINE_OPT_IN, "1")
    assert engines.agent_engine("validator", _settings("codex"))[0] == "codex"


def test_the_root_cause_step_refuses_before_its_agent_runs(monkeypatch):
    """The step resolves its engine before it hands anything to the agent hook."""
    monkeypatch.delenv(engines.REAL_ENGINE_OPT_IN, raising=False)
    called = []
    monkeypatch.setattr(caps, "ROOT_CAUSE", lambda *a, **k: called.append(a) or {})
    from boss_engine.vigil import runs

    monkeypatch.setattr(runs, "add_counts", lambda *a, **k: {})
    monkeypatch.setattr(caps, "_folder", lambda *a: object())
    scope = {"settings": _settings("claude_code").to_dict(), "report_version": 1}
    monkeypatch.setattr(caps, "_scope", lambda _f: scope)
    from boss_engine.vigil import pipeline as pl

    monkeypatch.setattr(pl, "read_json", lambda *_a, **_k: {"problems": {"new": [
        {"id": "p1", "severity": 95, "region_tier": 0, "verdict": "confirmed"}]}})
    with pytest.raises(engines.RealEngineInTests):
        caps._root_cause_step(None, None, "p", {}, {"vigil_run_id": "vr_1"})
    assert not called
    scope["settings"] = _settings("scripted").to_dict()
    caps._root_cause_step(None, None, "p", {}, {"vigil_run_id": "vr_1"})
    assert called
