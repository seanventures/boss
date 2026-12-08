"""A step's default agent can always run that step (walk A-1, 2026-12-07).

The start card staffed More tests with Vera (QA) and its own swap picker listed Vera under
"Can't run More tests · Passport lacks code_task:retry". More tests' extend_code_task runs as the
BUILD's builder (workflow_capability_runner._start_on_the_branch), never as the step's agent, so
the check asked Vera for a permission she never uses. The one rule now (consent.step_agent_needs)
leaves a branch tool's permission to the builder, and this pins, for EVERY catalogue capability,
that its default captain passes the very check the picker uses (start_card_staffing.eligibility)
with the Passport its shipped preset gives it.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from boss_engine.config import get_settings
from boss_engine.identity import consent
from boss_engine.identity.passports import BASELINE_PRESET, preset_for_role
from boss_engine.identity.permissions_gen import PASSPORT_PRESETS
from boss_engine.services import start_card_staffing, step_staffing, workflow_capabilities
from boss_engine.services.agent_persona import persona_of

SETTINGS = get_settings()


def _agent(role_key: str) -> tuple[dict, SimpleNamespace]:
    """The shipped agent for a role, and the Passport its preset gives it (as passports.backfill:
    the persona's callsign, else the role key, else the baseline). A captain roster id with no
    role of its own (product_manager) is the shipped agent that does its work (ROSTER_AGENTS)."""
    from boss_engine.agents.supervisors import ROSTER_AGENTS

    spec = step_staffing._shipped_kin_spec(SETTINGS, role_key)  # noqa: SLF001
    if not spec and role_key in ROSTER_AGENTS:
        spec = step_staffing._shipped_kin_spec(SETTINGS, ROSTER_AGENTS[role_key])  # noqa: SLF001
    callsign = str(persona_of({"role_key": role_key, "spec": spec}).get("callsign") or "")
    preset = preset_for_role(callsign) or preset_for_role(role_key) or BASELINE_PRESET
    agent = {"role_key": role_key, "name": callsign or role_key, "lifecycle": "active",
             "team": str(spec.get("team") or ""), "callsign": callsign}
    passport = SimpleNamespace(active=True, ceiling=frozenset(PASSPORT_PRESETS[preset].permissions),
                               ceiling_preset=preset)
    return agent, passport


def _captained():
    return sorted((key, cap.captain) for key, cap in workflow_capabilities.CAPABILITIES.items()
                  if cap.captain and not getattr(cap, "is_code", False))


@pytest.mark.parametrize("cap_key,captain", _captained())
def test_every_capability_default_passes_the_pickers_check(cap_key, captain):
    agent, passport = _agent(captain)
    step = {"id": cap_key, "kind": "capability", "binding": {"capability": cap_key},
            "captain": captain, "default_captain": captain}
    verdict = start_card_staffing.eligibility(step, [agent], lambda _key: passport, SETTINGS,
                                              {captain: agent["name"]})
    assert verdict[captain] == ("", ""), (
        f"{cap_key}'s default {captain} ({passport.ceiling_preset}) cannot run it: "
        f"{verdict[captain][1]}")


def _catalogue_steps():
    from boss_engine.services import step_agents
    from boss_engine.services.workflow_catalogue import CATALOGUE

    seen = set()
    for entry in CATALOGUE:
        for step in entry.get("steps") or []:
            binding = step.get("binding") if isinstance(step.get("binding"), dict) else {}
            cap_key = str(binding.get("capability") or "")
            captain = step_agents.named_agent(step) if isinstance(step, dict) else ""
            if not cap_key or not captain or captain == step_agents.HUMAN \
                    or binding.get("agent_work") or step_agents.is_gate(step):
                continue
            if (cap_key, captain) not in seen:
                seen.add((cap_key, captain))
                yield pytest.param(step, captain, id=f"{entry.get('key')}.{step.get('id')}")


@pytest.mark.parametrize("step,captain", list(_catalogue_steps()))
def test_every_catalogue_steps_default_passes_the_pickers_check(step, captain):
    """The defaults a SHIPPED workflow staffs its steps with (DEFAULT_STEP_AGENTS, pass 2's QA,
    a role agent) — not only a capability's own captain."""
    agent, passport = _agent(captain)
    verdict = start_card_staffing.eligibility(step, [agent], lambda _key: passport, SETTINGS,
                                              {captain: agent["name"]})
    assert verdict[captain] == ("", ""), (
        f"{step.get('id')}'s default {captain} ({passport.ceiling_preset}) cannot run it: "
        f"{verdict[captain][1]}")


def test_more_tests_leaves_the_branch_tool_to_the_builder():
    # The consent still asks for it (the builder carries it) ...
    assert "code_task:retry" in consent._capability_needs("more_tests")[0]  # noqa: SLF001
    # ... but the step's own agent is never checked for it.
    assert "code_task:retry" not in consent.step_agent_needs("more_tests")
    assert "code_task:retry" not in consent.step_agent_needs("plrr")
    # A build's own retry is still its agent's.
    assert consent.step_agent_needs("build") == consent._capability_needs("build")[0]  # noqa: SLF001
    vera, passport = _agent("qa")
    assert "code_task:retry" not in passport.ceiling, "QA's preset legitimately lacks it"
    step = {"id": "more_tests", "kind": "capability", "binding": {"capability": "more_tests"},
            "captain": "qa", "default_captain": "qa"}
    verdict = start_card_staffing.eligibility(step, [vera], lambda _k: passport, SETTINGS, {})
    assert verdict["qa"] == ("", "")
