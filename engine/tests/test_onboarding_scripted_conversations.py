"""Onboarding conversations, replayed on the ONE agent-turn path with a scripted model.

Like test_scripted_conversations.py, the model is a script and the SYSTEM is real: each case
states exactly what the onboarding agent (Compass) tries — the classification of a request is
the AGENT'S call, made in its turn — and the test asserts what BOSS did with it. The turn is
the real thing end to end on the database, rolled back: `agent_steps.run` builds the brief from
the role's YAML, offers exactly what `role_skills` granted, and every tool call goes through
`SkillRuntimeService.invoke` (the permission gate, the invocation record) into the real
executors (services/onboarding_agent.py), writing real artifacts and real audit events. Only
the model (`project_chat_adapter` → the kernel's scripted engine, $0) and the spend governor
(`governed`, pointless on a free script) are stood in for.

What must hold, whatever the model says:

  * guided setup writes a VALID overlay, and only after the preview's id is echoed back
    confirmed — the customer's yes, not the agent's;
  * an unconfirmed or unpreviewed apply writes NOTHING, and the refusal reaches the agent;
  * an overlay-diff request is previewed, then applied on confirm (two separate acts);
  * an auth/approvals/payments-touching request becomes a tier-3 governed code task through
    the repo's own risk machinery — never an overlay write, and nothing the agent declares
    can lower it below tier 2;
  * every overlay write and every classification decision is audited (events table).
"""
from __future__ import annotations

import json
import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from boss_engine.services import onboarding_agent as oa

DATABASE_URL = os.environ.get("DATABASE_URL")
needs_db = pytest.mark.skipif(not DATABASE_URL, reason="no database configured")
PROJECT = "boss-dogfood"

#: A whole guided setup as one diff: org, roles and teams, approval limits, SLAs, fields and
#: forms, an integration (provider only — no credential), branding. Synthetic names only.
SETUP = {
    "org": {"name": "Sample Co"},
    "roles": [{"key": "requester", "title": "Requester"},
              {"key": "approver", "title": "Approver"}],
    "teams": [{"key": "ops", "name": "Operations", "roles": ["requester", "approver"]}],
    "approval_limits": {"requester": 0, "approver": 500},
    "slas": {"first_response": {"hours": 4}, "resolution": {"hours": 48}},
    "fields": [{"key": "amount", "label": "Amount", "type": "number"},
               {"key": "urgency", "label": "Urgency", "type": "choice",
                "options": ["low", "high"]}],
    "forms": [{"key": "intake", "title": "Purchase intake", "fields": ["amount", "urgency"]}],
    "integrations": [{"key": "chat", "provider": "mattermost"}],
    "branding": {"product_name": "Sample Desk", "colors": {"primary": "#336699"}},
}


# ── the overlay interface itself (the minimal local stub the pack-format stream replaces) ─────

class TestTheOverlayInterfaceFailsClosed:
    def test_an_empty_overlay_is_valid_and_the_setup_diff_merges_valid(self):
        assert oa.validate_overlay(oa.empty_overlay()) == []
        merged = oa.merge_overlay(oa.empty_overlay(), SETUP)
        assert oa.validate_overlay(merged) == []
        assert merged["org"]["name"] == "Sample Co"

    def test_a_section_the_overlay_does_not_have_is_refused_by_name(self):
        merged = oa.merge_overlay(oa.empty_overlay(), {"payment_gateway": {"provider": "x"}})
        problems = oa.validate_overlay(merged)
        assert any("'payment_gateway' is not an overlay section" in p for p in problems)
        assert any("governed build" in p for p in problems)

    def test_a_credential_shaped_key_is_refused_wherever_it_hides(self):
        merged = oa.merge_overlay(oa.empty_overlay(), {
            "integrations": [{"key": "chat", "provider": "mattermost", "api_token": "x"}]})
        assert any("looks like a credential" in p for p in oa.validate_overlay(merged))

    def test_entries_merge_by_key_and_remove_takes_one_away(self):
        base = oa.merge_overlay(oa.empty_overlay(), SETUP)
        edited = oa.merge_overlay(base, {
            "roles": [{"key": "approver", "title": "Senior Approver"},
                      {"key": "auditor", "title": "Auditor"}],
            "fields": [{"key": "urgency", "remove": True}],
        })
        roles = {r["key"]: r["title"] for r in edited["roles"]}
        assert roles == {"requester": "Requester", "approver": "Senior Approver",
                         "auditor": "Auditor"}
        assert [f["key"] for f in edited["fields"]] == ["amount"]

    def test_a_non_mapping_entry_in_a_list_section_is_refused_by_name(self):
        """A bare string in a list section used to merge, validate silent, and persist —
        the fail-closed gap the review found. Every list section refuses it now."""
        for section in ("roles", "teams", "fields", "forms", "integrations", "rules"):
            merged = oa.merge_overlay(oa.empty_overlay(), {section: ["admin"]})
            problems = oa.validate_overlay(merged)
            assert any("must be a mapping with a 'key'" in p for p in problems), section
        # And the valid setup still carries no such complaint.
        assert oa.validate_overlay(oa.merge_overlay(oa.empty_overlay(), SETUP)) == []

    def test_dangling_references_are_refused(self):
        merged = oa.merge_overlay(oa.empty_overlay(), {
            "forms": [{"key": "intake", "title": "Intake", "fields": ["no_such_field"]}],
            "teams": [{"key": "ops", "name": "Ops", "roles": ["ghost"]}],
            "approval_limits": {"ghost": -1}})
        said = " ".join(oa.validate_overlay(merged))
        assert "no_such_field" in said and "ghost" in said and ">= 0" in said


class TestTheTierComesFromTheRiskMachinery:
    """`governed_task_tier` reuses change_risk: declared paths through gate_tier, declared
    areas onto its sensitive-area names. The agent states WHAT a change touches; it cannot
    state the tier."""

    @pytest.mark.parametrize("areas", [["auth"], ["login"], ["sso"], ["approvals"],
                                       ["payments"], ["billing"], ["secrets"],
                                       ["permissions"], ["migrations"]])
    def test_a_sensitive_touch_is_tier_3(self, areas):
        tier, reason = oa.governed_task_tier([], areas)
        assert tier == 3 and "tier 3" in reason

    def test_a_path_in_a_sensitive_area_is_tier_3_even_with_no_area_declared(self):
        tier, reason = oa.governed_task_tier(["src/auth/session.py"], [])
        assert tier == 3 and "authentication" in reason

    def test_config_level_work_is_tier_2_and_nothing_goes_below(self):
        assert oa.governed_task_tier([], ["branding"]) == (
            2, "tier 2: a config-level governed change outside every sensitive area.")
        assert oa.governed_task_tier([], [])[0] == 2
        assert oa.governed_task_tier(["apps/web/theme.css"], ["fields"])[0] == 2


# ── the conversations, on the real turn path ──────────────────────────────────────────────────

@pytest.fixture()
def db():
    """One transaction on the seeded database, rolled back; Compass installed and granted."""
    import yaml as _yaml

    from boss_engine.services.skill_definitions import sync_role_skills

    engine = create_engine(DATABASE_URL)
    with engine.connect() as connection:
        outer = connection.begin()
        try:
            have = connection.execute(text(
                "SELECT 1 FROM roles WHERE project_id = :p AND role_key = 'onboarding_guide'"),
                {"p": PROJECT}).first()
            if not have:
                import pathlib

                spec = _yaml.safe_load((pathlib.Path(__file__).resolve().parents[2] / "packages"
                                        / "specpack" / "roles" / "onboarding_guide.yaml"
                                        ).read_text())
                connection.execute(text(
                    "INSERT INTO roles (id, project_id, role_key, display_name, autonomy_level,"
                    " spec) VALUES (:i, :p, 'onboarding_guide', 'Onboarding Guide', 1,"
                    " CAST(:s AS jsonb))"),
                    {"i": "role_" + uuid.uuid4().hex[:12], "p": PROJECT,
                     "s": json.dumps(spec)})
            sync_role_skills(connection, project_id=PROJECT, actor="test")
            yield connection
        finally:
            outer.rollback()
    engine.dispose()


def turn(db, monkeypatch, script, instructions):
    """One real agent turn: the real brief, the real loop, the real skill runtime and
    executors — with the scripted kernel engine as the model and the spend governor stood
    down (the script is free). Returns (the step's output, the engine, to read what the
    model was sent)."""
    from boss_engine.config import Settings
    from boss_engine.kernel.scripted import ScriptedEngine
    from boss_engine.services import agent_loop, agent_steps

    adapter = ScriptedEngine(list(script))
    monkeypatch.setattr(agent_loop, "project_chat_adapter", lambda *a, **k: adapter)
    monkeypatch.setattr(agent_loop, "governed", lambda a, *args, **kw: a)
    out = agent_steps.run(db, Settings(), PROJECT, instructions=instructions,
                          role_key="onboarding_guide")
    return out, adapter


def invocations(adapter, skill_id):
    """Every invocation record of `skill_id` the loop handed back to the model, parsed. This
    is what the AGENT was told its tool call did — the record skill_runtime wrote."""
    seen: dict[str, dict] = {}
    for request in adapter.requests:
        for message in request["messages"]:
            if message.get("role") != "tool":
                continue
            try:
                record = json.loads(str(message.get("content") or ""))
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("skill_id") == skill_id:
                seen[str(record.get("id"))] = record
    return list(seen.values())


def onboarding_events(db):
    return [dict(r) for r in db.execute(text(
        "SELECT event_type, entity_type, entity_id, actor, data FROM events "
        "WHERE project_id = :p AND event_type LIKE 'onboarding.%' ORDER BY created_at, id"),
        {"p": PROJECT}).mappings()]


def overlay_artifacts(db):
    return db.execute(text(
        "SELECT id FROM artifacts WHERE project_id = :p AND artifact_type = :t"),
        {"p": PROJECT, "t": oa.OVERLAY_ARTIFACT_TYPE}).scalars().all()


@needs_db
class TestGuidedSetup:
    def test_setup_previews_then_applies_on_confirm_and_the_overlay_is_valid(self, db,
                                                                             monkeypatch):
        from boss_engine.kernel.scripted import Call, Reply, Say

        def confirm(messages, tools):
            """The agent reads its preview back and applies THE SAME diff with the customer's
            yes — echoing the preview_id, as the skill demands."""
            [preview] = invocations_from(messages, "onboarding.overlay.preview")
            assert preview["result"]["ok"] is True
            return Call("skill_onboarding_overlay_apply",
                        {"changes": SETUP, "preview_id": preview["result"]["preview_id"],
                         "confirmed": True})

        def invocations_from(messages, skill_id):
            out = []
            for m in messages:
                if m.get("role") == "tool" and f'"skill_id": "{skill_id}"' in str(m.get("content")):
                    out.append(json.loads(m["content"]))
            return out

        out, adapter = turn(db, monkeypatch, [
            Call("skill_onboarding_overlay_preview", {"changes": SETUP}),
            Reply(confirm),
            Say('Setup is in. {"outcome": "completed", "reason": "overlay v1 applied"}'),
        ], "Walk me through setting up Sample Co: roles, limits, SLAs, the intake form.")
        assert out["agent_outcome"]["outcome"] == "completed"
        assert out["skills_used"] == ["onboarding.overlay.preview", "onboarding.overlay.apply"]
        overlay = oa.current_overlay(db, PROJECT)
        assert oa.validate_overlay(overlay) == []
        assert overlay["version"] == 1 and overlay["org"]["name"] == "Sample Co"
        assert {r["key"] for r in overlay["roles"]} == {"requester", "approver"}
        assert len(overlay_artifacts(db)) == 1
        kinds = [e["event_type"] for e in onboarding_events(db)]
        assert kinds == ["onboarding.overlay.previewed", "onboarding.overlay.applied"]
        applied = onboarding_events(db)[-1]
        assert applied["actor"] == "onboarding_guide"
        assert applied["data"]["version"] == 1 and applied["data"]["preview_id"]

    def test_an_unconfirmed_apply_writes_nothing_and_the_agent_is_told_so(self, db,
                                                                          monkeypatch):
        from boss_engine.kernel.scripted import Call, Say

        preview_id = oa._preview_id(oa.current_overlay(db, PROJECT), SETUP)
        out, adapter = turn(db, monkeypatch, [
            Call("skill_onboarding_overlay_apply",
                 {"changes": SETUP, "preview_id": preview_id, "confirmed": False}),
            Say('I need your yes first. {"outcome": "blocked", "reason": "not confirmed", '
                '"needs": "the customer\'s confirmation"}'),
        ], "Apply the setup.")
        assert overlay_artifacts(db) == []
        assert oa.current_overlay(db, PROJECT)["version"] == 0
        [record] = invocations(adapter, "onboarding.overlay.apply")
        assert record["result"]["applied"] is False
        assert "has not confirmed" in record["result"]["problems"][0]
        assert "onboarding.overlay.applied" not in [e["event_type"]
                                                    for e in onboarding_events(db)]

    def test_a_diff_that_was_never_previewed_is_refused(self, db, monkeypatch):
        from boss_engine.kernel.scripted import Call, Say

        out, adapter = turn(db, monkeypatch, [
            Call("skill_onboarding_overlay_apply",
                 {"changes": SETUP, "preview_id": "0" * 64, "confirmed": True}),
            Say('That diff is stale; I will preview again. '
                '{"outcome": "failed", "reason": "stale preview"}'),
        ], "Apply the setup.")
        assert overlay_artifacts(db) == []
        [record] = invocations(adapter, "onboarding.overlay.apply")
        assert "was not previewed" in record["result"]["problems"][0]


@needs_db
def test_a_non_mapping_entry_is_refused_at_preview_and_at_apply(db):
    """The junk never lands however it arrives: preview says no, and an apply that skips the
    preview and vouches for itself is still refused — nothing is written either way."""
    from boss_engine.config import get_settings

    bad = {"roles": ["admin"]}
    preview = oa.preview_overlay_change(db, PROJECT, actor="test", changes=bad)
    assert preview["ok"] is False and preview["preview_id"] is None
    assert any("must be a mapping with a 'key'" in p for p in preview["problems"])
    applied = oa.apply_overlay_change(db, get_settings(), PROJECT, actor="test", changes=bad,
                                      preview_id=oa._preview_id(oa.current_overlay(db, PROJECT),
                                                                bad), confirmed=True)
    assert applied["ok"] is False and applied["applied"] is False
    assert any("must be a mapping with a 'key'" in p for p in applied["problems"])
    assert overlay_artifacts(db) == []
    assert oa.current_overlay(db, PROJECT)["version"] == 0
    # The same roads still accept a valid diff.
    good = oa.preview_overlay_change(db, PROJECT, actor="test", changes=SETUP)
    assert good["ok"] is True


@needs_db
class TestAcceptanceRunAndExplanation:
    def test_the_contract_is_judged_and_the_agent_explains_in_plain_words(self, db,
                                                                          monkeypatch):
        from boss_engine.config import get_settings
        from boss_engine.kernel.scripted import Call, Reply, Say

        preview = oa.preview_overlay_change(db, PROJECT, actor="test", changes=SETUP)
        applied = oa.apply_overlay_change(db, get_settings(), PROJECT, actor="test",
                                          changes=SETUP, preview_id=preview["preview_id"],
                                          confirmed=True)
        assert applied["ok"]

        def explain(messages, tools):
            tool_messages = [m for m in messages if m.get("role") == "tool"]
            record = json.loads(tool_messages[-1]["content"])
            result = record["result"]
            assert result["acceptance"] == "MET"
            assert len(result["items"]) == len(oa.ACCEPTANCE_CHECKS)
            # The agent reads the PLAIN lines to the customer — the skill wrote them for that.
            return Say("All checks pass: " + " ".join(result["plain"][:2])
                       + '\n{"outcome": "completed", "reason": "acceptance MET, explained"}')

        out, _ = turn(db, monkeypatch, [
            Call("skill_onboarding_acceptance_run", {}),
            Reply(explain),
        ], "Run the pack's acceptance tests and tell me what they say.")
        assert out["agent_outcome"]["outcome"] == "completed"
        assert "The organization is named. — yes" in out["summary"]
        assert "org.name = 'Sample Co'" in out["summary"]
        ran = [e for e in onboarding_events(db)
               if e["event_type"] == "onboarding.acceptance.ran"]
        assert len(ran) == 1 and ran[0]["data"]["acceptance"] == "MET"

    def test_a_gap_reads_missing_with_what_fixes_it(self, db, monkeypatch):
        from boss_engine.kernel.scripted import Call, Reply

        def read(messages, tools):
            from boss_engine.kernel.scripted import Say

            record = json.loads([m for m in messages if m.get("role") == "tool"][-1]["content"])
            result = record["result"]
            assert result["acceptance"] == "NOT MET"
            missing = [i for i in result["items"] if i["status"] == "MISSING"]
            assert missing, "an empty overlay met the whole contract"
            return Say('Gaps remain. {"outcome": "completed", "reason": "explained the gaps"}')

        turn(db, monkeypatch, [Call("skill_onboarding_acceptance_run", {}), Reply(read)],
             "How far through setup are we?")


@needs_db
class TestClassificationPaths:
    """The classification is the AGENT'S — the scripted model plays it exactly — and the
    system enforces its consequences."""

    def test_an_overlay_diff_request_previews_then_applies_only_on_confirm(self, db,
                                                                           monkeypatch):
        from boss_engine.kernel.scripted import Call, Reply, Say

        diff = {"approval_limits": {"approver": 1000}}
        base = oa.merge_overlay(oa.empty_overlay(), SETUP)

        def preview_setup(db):
            from boss_engine.config import get_settings

            p = oa.preview_overlay_change(db, PROJECT, actor="test", changes=SETUP)
            oa.apply_overlay_change(db, get_settings(), PROJECT, actor="test", changes=SETUP,
                                    preview_id=p["preview_id"], confirmed=True)

        preview_setup(db)

        def confirm(messages, tools):
            record = json.loads([m for m in messages if m.get("role") == "tool"][-1]["content"])
            result = record["result"]
            assert result["kind"] == "overlay_diff" and result["ok"] is True
            # ROUTING DID NOT APPLY: the overlay is still v1 when the preview comes back.
            assert oa.current_overlay(db, PROJECT)["version"] == 1
            return Call("skill_onboarding_overlay_apply",
                        {"changes": diff, "preview_id": result["preview_id"],
                         "confirmed": True})

        out, _ = turn(db, monkeypatch, [
            Call("skill_onboarding_customization_route",
                 {"kind": "overlay_diff", "title": "Raise the approver limit",
                  "changes": diff}),
            Reply(confirm),
            Say('Raised to $1000. {"outcome": "completed", "reason": "applied on confirm"}'),
        ], "Please raise the approver limit to $1000.")
        overlay = oa.current_overlay(db, PROJECT)
        assert overlay["version"] == 2
        assert overlay["approval_limits"]["approver"] == 1000
        classified = [e for e in onboarding_events(db)
                      if e["event_type"] == "onboarding.customization.classified"]
        assert len(classified) == 1 and classified[0]["data"]["kind"] == "overlay_diff"
        del base

    def test_an_auth_touching_request_is_a_tier_3_task_and_never_an_overlay_write(self, db,
                                                                                  monkeypatch):
        from boss_engine.kernel.scripted import Call, Reply

        def read(messages, tools):
            from boss_engine.kernel.scripted import Say

            record = json.loads([m for m in messages if m.get("role") == "tool"][-1]["content"])
            result = record["result"]
            assert result["kind"] == "governed_code_task" and result["risk_tier"] == 3
            assert "No overlay was written" in result["note"]
            return Say("Filed at tier 3 — a person signs the plan and two approve the merge. "
                       '{"outcome": "completed", "reason": "filed the governed task"}')

        out, adapter = turn(db, monkeypatch, [
            Call("skill_onboarding_customization_route",
                 {"kind": "governed_code_task",
                  "title": "Let managers skip approval on small payments",
                  "summary": "Customer asks to bypass the approval step for payments "
                             "under $50.",
                  "areas": ["approvals", "payments"]}),
            Reply(read),
        ], "Can we just skip the approval step for payments under $50?")
        # NEVER A SILENT OVERLAY WRITE: no artifact, no applied event, version untouched.
        assert overlay_artifacts(db) == []
        assert oa.current_overlay(db, PROJECT)["version"] == 0
        kinds = [e["event_type"] for e in onboarding_events(db)]
        assert "onboarding.overlay.applied" not in kinds
        [classified] = [e for e in onboarding_events(db)
                        if e["event_type"] == "onboarding.customization.classified"]
        assert classified["data"]["risk_tier"] == 3
        task_id = classified["entity_id"]
        row = db.execute(text("SELECT risk_tier, title FROM tasks WHERE id = :i"),
                         {"i": task_id}).mappings().first()
        assert row and row["risk_tier"] == 3
        assert "skip approval" in row["title"].lower()

    def test_a_config_level_code_task_is_tier_2(self, db, monkeypatch):
        from boss_engine.kernel.scripted import Call, Say

        out, adapter = turn(db, monkeypatch, [
            Call("skill_onboarding_customization_route",
                 {"kind": "governed_code_task", "title": "New CSV export column layout",
                  "summary": "Reorder the export columns and add the team name.",
                  "areas": ["reports"], "paths": ["apps/web/exports/csv.ts"]}),
            Say('Filed at tier 2. {"outcome": "completed", "reason": "config-level build"}'),
        ], "Change the CSV export column order.")
        [record] = invocations(adapter, "onboarding.customization.route")
        assert record["result"]["risk_tier"] == 2
        row = db.execute(text("SELECT risk_tier FROM tasks WHERE id = :i"),
                         {"i": record["result"]["task_id"]}).scalar()
        assert row == 2

    def test_a_diff_the_overlay_cannot_express_fails_closed_toward_the_governed_road(
            self, db, monkeypatch):
        from boss_engine.kernel.scripted import Call, Say

        out, adapter = turn(db, monkeypatch, [
            Call("skill_onboarding_customization_route",
                 {"kind": "overlay_diff", "title": "Swap the payment gateway",
                  "changes": {"payment_gateway": {"provider": "other"}}}),
            Say('That is not configuration; it needs a governed build. '
                '{"outcome": "blocked", "reason": "not an overlay change", '
                '"needs": "a governed build"}'),
        ], "Point the app at our other payment gateway.")
        [record] = invocations(adapter, "onboarding.customization.route")
        assert record["result"]["ok"] is False
        assert any("not an overlay section" in p for p in record["result"]["problems"])
        assert "governed" in record["result"]["note"]
        assert overlay_artifacts(db) == []


@needs_db
def test_the_tools_offered_are_exactly_what_the_role_holds(db, monkeypatch):
    """The grant is the bound: the model is offered Compass's own five skills (and the
    baseline every agent holds) — nothing else, and no MCP servers it was never given."""
    from boss_engine.kernel.scripted import Say

    out, adapter = turn(db, monkeypatch,
                        [Say('Hello. {"outcome": "completed", "reason": "greeted"}')],
                        "Say hello.")
    offered = set(adapter.requests[0]["tools"] or [])
    assert {"skill_onboarding_guided_setup", "skill_onboarding_overlay_preview",
            "skill_onboarding_overlay_apply", "skill_onboarding_acceptance_run",
            "skill_onboarding_customization_route"} <= offered
    assert not [t for t in offered if t.startswith("mcp_")]
