"""A seed never writes into a Studio profile it did not make (review of #462, BOSSAPP-1565).

A new agent from an Agency template gets a Studio profile under its own key. That key came from
the template's name, and core spec-pack profiles carry the same kind of names (`security_engineer`,
`data_engineer`, `technical_writer`). When a later pack shipped a profile under that key,
`_seed_agent` found the agent's profile and published the pack's version on it, pointed at the
pack's role: the agent's profile moved to a shared role and the operator's choice was replaced.

Pinned here, without a database:

* `_seed_agent` refuses a profile whose source is not the spec pack, before writing anything;
* a template agent's profile never takes a key the spec pack seeds a profile under.
"""
from __future__ import annotations

import types
from pathlib import Path

import pytest

from boss_engine.services import agent_from_template, seed_exclusions
from boss_engine.services.agent_studio import AgentStudioService

ROOT = Path("/specpack")


def _studio(monkeypatch, *, existing: dict):
    def no_write(*_a, **_k):
        raise AssertionError("the seed wrote into a profile it did not make")

    monkeypatch.setattr(seed_exclusions, "is_excluded", lambda *a, **k: False)
    monkeypatch.setattr(AgentStudioService, "_find_agent_by_key",
                        lambda self, c, p, key: existing.get(key))
    for name in ("create_agent", "create_agent_version", "publish_agent_version"):
        monkeypatch.setattr(AgentStudioService, name, no_write)
    return AgentStudioService(types.SimpleNamespace(specpack_root=ROOT))


@pytest.mark.parametrize("source", ["agency_template", "operator"])
def test_the_seed_skips_a_profile_it_did_not_make(monkeypatch, source):
    studio = _studio(monkeypatch, existing={
        "security_engineer": {"id": "agent_1", "agent_key": "security_engineer",
                              "source": source}})
    payload = {"id": "security_engineer", "name": "Security Engineer",
               "version": {"role_key": "security_reviewer"}}
    with pytest.raises(ValueError, match="not overwritten"):
        studio._seed_agent(object(), "p1", payload, "boss",
                           ROOT / "agents" / "security_engineer.yaml")


def test_a_template_agents_profile_never_takes_a_spec_pack_key(monkeypatch):
    made: list[str] = []

    def find_path(self, key):
        return ROOT / "agents" / f"{key}.yaml" if key == "security_engineer" else None

    def create_agent(self, c, *, agent_key, **_k):
        made.append(agent_key)
        return {"id": "agent_new"}

    monkeypatch.setattr(AgentStudioService, "_find_agent_by_key", lambda *a: None)
    monkeypatch.setattr(AgentStudioService, "_find_template_path", find_path)
    monkeypatch.setattr(AgentStudioService, "create_agent", create_agent)
    monkeypatch.setattr(AgentStudioService, "create_agent_version",
                        lambda self, c, d, **k: {"id": "v1", "status": "draft"})
    monkeypatch.setattr(AgentStudioService, "publish_agent_version",
                        lambda self, c, p, v, **k: {"id": v, "status": "published"})
    settings = types.SimpleNamespace(specpack_root=ROOT)
    payload = {"id": "agency_security_security_engineer", "name": "Security Engineer",
               "version": {"role_key": "security_reviewer", "requested_skills": []}}
    out = agent_from_template._write_profile(
        object(), settings, "p1", "security_engineer", "Security Engineer", payload,
        ROOT / "agents" / "agency" / "security" / "agency_security_security_engineer.yaml",
        [], "ceo")
    assert made == ["security_engineer_profile"]
    assert out["agent_key"] == "security_engineer_profile"
