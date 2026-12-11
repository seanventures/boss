"""The permission catalogue is one file, and everything derived from it is current.

packages/identity/catalogue.yaml is the only place a permission or a built-in role's membership is
defined (IDENTITY.md §6.2, D4). The Python enum, the TypeScript union, the DB seed and the published
table are generated from it and committed, so a catalogue edit shows its whole effect in review.
This file fails when any of them is stale, and pins the reviewed shape of the built-in roles.
"""
from __future__ import annotations

import copy

import pytest
import yaml

from boss_engine.identity import codegen
from boss_engine.identity.catalogue import NEVER_DELEGABLE, CatalogueError, load, parse, source_path
from boss_engine.identity.permissions_gen import (
    PASSPORT_PRESETS,
    PERMISSION_META,
    ROLE_PERMISSIONS,
    Permission,
)


def test_every_generated_file_is_current():
    stale = codegen.stale()
    assert not stale, (
        f"regenerate with `PYTHONPATH=engine python -m boss_engine.identity.codegen`: {stale}")


def test_generation_is_deterministic():
    assert codegen.render_all() == codegen.render_all()


def test_the_built_in_roles_are_the_reviewed_sizes():
    # Changing one of these numbers is a reviewed decision (IDENTITY.md §6.9), not a side effect.
    # +12 for the app platform (APP_TEMPLATES_AND_SECURITY_LOOP.md §8.2): template:*, app_secret:*,
    # security_scan:run, security_finding:triage, oidc:admin, oidc_client:manage,
    # oidc_pool_user:manage, oidc_app:sign_in. +1 app_link:manage (S5: operators link apps, §5.1).
    # +1 oidc:read (Owner/Admin/Auditor, no step-up: the App sign-in console's reads; integration).
    # +2 self_fix:ticket_read and self_fix:ticket_report, held only by the new fixed system role
    # system_self_installer (BOSS fixes itself, BOSS_FIXES_ITSELF.md §6.5; operator decision 1:
    # the host self-installer runs signed tickets and nothing else).
    # +2 knowledge:read and knowledge:manage (BOSSAPP-622). Read is held by every human role.
    # Manage is owner and admin, with step-up.
    # +1 knowledge:review (BOSSAPP-768): approving, editing or rejecting the business rules agents
    # propose. Owner and admin only (operator decision 2026-10-24), step-up, never delegable.
    # +1 setup:check (2026-11-05): Test and Test all re-check access and change nothing, so no
    # step-up (every Test opened "Confirm it's you"). Owner, admin and operator.
    # +1 repository:push (BOSSAPP-948, operator answer 1, 2026-11-09): pushing a branch to a
    # local project's repository. Owner, admin and operator; never its default branch.
    # +2 instance:read and instance:manage (BOSSAPP-872): running the install, apart from any
    # org's data. Owner and admin until the first instance admin is named
    # (identity/instance_admin.py); then only instance admins. Manage is step-up and critical.
    # +1 work_tracker:write (BOSSAPP-1047): import tickets as work items, start work from them and
    # write back to them. Owner, admin and operator; delegable (the planner, builder and operator
    # agent presets hold it).
    # +2 agent:invoke and agent:deploy (AP-P3, BOSSAPP-1054): run a deployed agent over its API
    # or MCP tool (owner, admin and operator; delegable — what a service account is given), and
    # deploy/promote/roll back an agent version and set its triggers (owner and admin, step-up).
    # +3 fleet:read, fleet:manage and fleet:host (P8a, BOSSAPP-1063): see the agent host fleet
    # (every human role; delegable), issue join tokens / cordon / revoke / reconcile it (owner
    # and admin, step-up), and act as an enrolled agent host (system_only: the new fixed role
    # system_host, held by sys_host alone).
    # +1 ticket:read (2026-11-15): look up, search and browse tickets — what every agent preset
    # holds instead of integration:read. Owner, admin, operator, viewer, auditor; delegable.
    # +2 docs:read and docs:publish (BOSSAPP-1384): search/read the org's Confluence (every human
    # role, delegable) and propose a page a person approves (owner, admin, operator; delegable).
    # +1 workflow:share (BOSSAPP-1296, design PR #287): share a project's workflow to the org-wide
    # Library. Org scope: owner and admin; a project operator publishes only in their project.
    # +1 run_hook:resume (BOSSAPP-1516): hand a run waiting on a hook its payload, when the hook
    # names a person or a service account. Owner, admin, operator; project scope; delegable.
    # +1 run_content:read (BOSSAPP-1522): open a run's sealed content (build files, step outputs,
    # run inputs, trace payloads). Owner, admin, operator; never viewer or auditor; delegable.
    # +4 Operation Vigil (BOSSAPP-1675): vigil:read (every human role, delegable: regions,
    # settings, the run index and a run's files through the API), vigil:manage (owner and admin,
    # org: regions, groups, rules, settings), vigil:restricted_read (owner and admin, org:
    # restricted region groups) and vigil:legal_hold (owner and admin, org, step-up, audited).
    assert len(Permission) == 220
    sizes = {role: len(perms) for role, perms in ROLE_PERMISSIONS.items()}
    assert sizes == {"owner": 212, "admin": 203, "operator": 105, "viewer": 53, "auditor": 67,
                     "system_worker": 3, "system_collector": 1, "system_scim": 1,
                     "system_self_installer": 2, "system_host": 1}


def test_operator_includes_publish_and_non_production_deploys():
    # Operator decision 3 (2026-10-06). Production keeps its own permission and approval gate.
    operator = ROLE_PERMISSIONS["operator"]
    assert {"workflow:publish", "deployment:create"} <= operator
    assert "deployment:production" not in operator


def test_what_agents_can_never_do_is_not_delegable():
    for key in NEVER_DELEGABLE:
        assert not PERMISSION_META[key].delegable, key
    for preset in PASSPORT_PRESETS.values():
        for key in preset.permissions:
            assert PERMISSION_META[key].delegable, (preset.key, key)


def test_owner_holds_everything_a_human_can_and_no_human_holds_system_permissions():
    human_held = {k for k, m in PERMISSION_META.items() if not m.system_only}
    assert ROLE_PERMISSIONS["owner"] == human_held
    for role in ("owner", "admin", "operator", "viewer", "auditor"):
        assert not {k for k in ROLE_PERMISSIONS[role] if PERMISSION_META[k].system_only}


def test_critical_permissions_need_step_up_and_never_reach_viewer_or_auditor():
    for key, m in PERMISSION_META.items():
        if m.critical:
            assert m.step_up and not m.delegable, key
            assert key not in ROLE_PERMISSIONS["viewer"] | ROLE_PERMISSIONS["auditor"], key


def _raw():
    return yaml.safe_load(source_path().read_text(encoding="utf-8"))


def _first_permission(raw):
    return raw["categories"][0]["permissions"][0]


@pytest.mark.parametrize("mutate, message", [
    (lambda r: _first_permission(r).update(key="directory:*"), "key must match"),
    (lambda r: _first_permission(r).update(key="Directory:read"), "key must match"),
    (lambda r: _first_permission(r).update(flags=["delegable", "critical", "step_up"]),
     "never delegable"),
    (lambda r: _first_permission(r).update(flags=["sudo"]), "unknown flags"),
    (lambda r: _first_permission(r).update(roles=["owner", "system_worker"]), "only system_only"),
    (lambda r: _first_permission(r).update(roles=["owner", "superuser"]), "unknown roles"),
    (lambda r: r["categories"][0]["permissions"].append(copy.deepcopy(_first_permission(r))),
     "duplicate key"),
    (lambda r: r["access_roles"].append({"key": "editor", "name": "Editor",
                                          "bindable_scopes": ["org"]}), "human access roles"),
    (lambda r: r["passport_presets"][0]["permissions"].append("decision:approve"),
     "not delegable"),
])
def test_a_catalogue_that_breaks_a_rule_is_refused(mutate, message):
    raw = _raw()
    mutate(raw)
    with pytest.raises(CatalogueError, match=message):
        parse(raw)


def test_the_source_loads():
    assert len(load().permissions) == 220
