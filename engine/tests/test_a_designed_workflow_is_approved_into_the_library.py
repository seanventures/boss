"""A PERSON APPROVES A WORKFLOW BOSS DESIGNED INTO THE LIBRARY, OR REJECTS IT (BOSSAPP-1572, T9;
docs/design/DYNAMIC_WORKFLOW_DESIGN.md §3.3, §4.1, §6.2). On Postgres, on T8's scripted model.

* the design meeting's finalize raises ONE card for the draft, behind the switch;
* an agent cannot approve it (on the card, or by a setting); a member without workflow_manage
  cannot either;
* a person approves it: version 1, the definition joins the library, ONE provenance row (brief,
  meeting, prompt version, decision, approver), the project's seed says so;
* a double approve publishes once (the draft is locked and moved from pending exactly once);
* an edit that drops a gate is refused; one that adds a step is published, and its diff against
  the meeting's draft is on the provenance;
* a rejection needs a reason, keeps it, publishes nothing, and the standard keeps running;
* the read model: steps with who proposed them, the meeting's transcript, the fit with reasons.
"""
from __future__ import annotations

import copy
import json
import uuid

import pytest
from sqlalchemy import text

from boss_engine.services import workflow_design_review as review
from boss_engine.services.decisions import DecisionService, InvalidDecisionTransitionError

from . import test_a_workflow_is_designed_when_none_fits as t8

# T8's fixtures and helpers (a committed project with the cast, the scripted meeting).
pg_engine, settings, project = t8.pg_engine, t8.settings, t8.project
_draft_row, _drafted = t8._draft_row, t8._drafted


@pytest.fixture()
def members(pg_engine, settings, project):
    from boss_engine.services.members import MemberDirectoryService

    with pg_engine.begin() as conn:
        MemberDirectoryService(settings).seed_default_members(conn, project)
        # A person who may answer cards but not manage workflows.
        conn.execute(text(
            "INSERT INTO project_members (id, project_id, member_id, display_name, member_type, "
            "role_keys, permissions, status) VALUES (:i, :p, 'reviewer', 'Reviewer', 'human', "
            "'[]'::jsonb, CAST(:perms AS JSONB), 'active')"),
            {"i": f"pm_{uuid.uuid4().hex[:10]}", "p": project,
             "perms": json.dumps(["decision_resolve"])})
    return project


def _draft(pg_engine, settings, project, monkeypatch):
    row = _drafted(pg_engine, settings, project, monkeypatch)
    assert row["status"] == "pending" and row["decision_id"], row
    return row


def _answer(pg_engine, settings, decision_id, action, actor, note=None, **kw):
    with pg_engine.begin() as conn:
        return DecisionService(settings).transition(conn, decision_id, action=action,
                                                    actor=actor, note=note, **kw)


def _versions(pg_engine, definition_id):
    with pg_engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM workflow_versions "
                                 "WHERE workflow_definition_id = :d"),
                            {"d": definition_id}).scalar()


def _provenance(pg_engine, definition_id):
    with pg_engine.connect() as conn:
        return [dict(r) for r in conn.execute(text(
            "SELECT p.* FROM workflow_version_provenance p JOIN workflow_versions v "
            "ON v.id = p.workflow_version_id WHERE v.workflow_definition_id = :d"),
            {"d": definition_id}).mappings().all()]


def test_finalize_raises_one_card_that_waits_for_a_person(pg_engine, settings, members,
                                                         monkeypatch):
    from boss_engine.services import autonomy_gate

    row = _draft(pg_engine, settings, members, monkeypatch)
    with pg_engine.begin() as conn:
        again = review.raise_card(conn, settings, members, row["id"])
        card = dict(conn.execute(text("SELECT * FROM decisions WHERE id = :d"),
                                 {"d": row["decision_id"]}).mappings().one())
        found = autonomy_gate.route(conn, card)
    assert again == row["decision_id"]
    assert card["status"] == "pending" and card["question"].startswith("New workflow: ")
    assert card["recommendation"]["action"] == review.ACTION
    assert card["recommendation"]["draft_id"] == row["id"]
    assert not found.acts and found.cls == autonomy_gate.EXPLICIT_STOP


def test_an_agent_and_a_setting_cannot_approve(pg_engine, settings, members, monkeypatch):
    from boss_engine.services.decisions import approve_by_policy

    row = _draft(pg_engine, settings, members, monkeypatch)
    for who in ("pm", "agent:pm", "boss"):
        with pytest.raises(InvalidDecisionTransitionError):
            _answer(pg_engine, settings, row["decision_id"], "approve", who)
    with pg_engine.begin() as conn:
        assert approve_by_policy(conn, row["decision_id"], project_id=members,
                                 actor="autonomy:full_auto", note="policy") is False
    # A person without workflow_manage cannot either; nothing was published.
    with pytest.raises(InvalidDecisionTransitionError):
        _answer(pg_engine, settings, row["decision_id"], "approve", "reviewer")
    assert _versions(pg_engine, row["workflow_definition_id"]) == 0
    assert _draft_row(pg_engine, row["id"])["status"] == "pending"


def test_a_person_approves_it_into_the_library_once(pg_engine, settings, members, monkeypatch):
    row = _draft(pg_engine, settings, members, monkeypatch)
    card = _answer(pg_engine, settings, row["decision_id"], "approve", "ceo", note="good")
    assert card["status"] == "approved" and card["approved_by"] == "ceo"
    done = _draft_row(pg_engine, row["id"])
    assert done["status"] == "approved" and done["decided_by"] == "ceo"
    assert done["published_version_id"]
    with pg_engine.connect() as conn:
        definition = conn.execute(text("SELECT status, active_version_id FROM "
                                       "workflow_definitions WHERE id = :d"),
                                  {"d": row["workflow_definition_id"]}).mappings().one()
        picks = conn.execute(text("SELECT picks FROM project_seeds WHERE project_id = :p"),
                             {"p": members}).scalar()
    assert definition["status"] == "active"
    assert definition["active_version_id"] == done["published_version_id"]
    assert picks["designed_workflow"]["status"] == "approved"
    [prov] = _provenance(pg_engine, row["workflow_definition_id"])
    assert prov["brief"] == row["brief"] and prov["meeting_run_id"] == row["meeting_run_id"]
    assert prov["prompt_version"] == row["prompt_version"] and prov["approved_by"] == "ceo"
    assert prov["decision_id"] == row["decision_id"] and prov["edited"] is False

    # A second approve: the card is closed, and the follow-on itself publishes nothing more.
    with pytest.raises(InvalidDecisionTransitionError):
        _answer(pg_engine, settings, row["decision_id"], "approve", "ceo")
    with pg_engine.begin() as conn:
        card_row = dict(conn.execute(text("SELECT * FROM decisions WHERE id = :d"),
                                     {"d": row["decision_id"]}).mappings().one())
        again = review.on_approved(conn, settings, card_row, "ceo")
    assert again["already"] is True and again["version_id"] == done["published_version_id"]
    assert _versions(pg_engine, row["workflow_definition_id"]) == 1
    assert len(_provenance(pg_engine, row["workflow_definition_id"])) == 1


def test_the_door_refuses_without_the_approved_card(pg_engine, settings, members, monkeypatch):
    from boss_engine.services import workflow_design as wd

    row = _draft(pg_engine, settings, members, monkeypatch)
    with pg_engine.begin() as conn:
        with pytest.raises(wd.ApprovalRefused):   # the card is still pending
            wd.publish_approved_draft(conn, members, row["workflow_definition_id"],
                                      actor="ceo", decision_id=row["decision_id"])
        with pytest.raises(wd.ApprovalRefused):   # some other card
            wd.publish_approved_draft(conn, members, row["workflow_definition_id"],
                                      actor="ceo", decision_id="dec_not_this_one")


def _with_document_step(spec):
    edited = copy.deepcopy(spec)
    steps = edited["steps"]
    at = next(i for i, s in enumerate(steps) if s["id"] == "report")
    report = steps[at]
    added = copy.deepcopy(report)
    added["id"] = "document"
    added.setdefault("binding", {})["capability"] = "document"
    added["next"] = list(report.get("next") or [])
    report["next"] = ["document"]
    steps.insert(at + 1, added)
    return edited


def test_an_edit_that_drops_a_gate_is_refused(pg_engine, settings, members, monkeypatch):
    row = _draft(pg_engine, settings, members, monkeypatch)
    dropped = copy.deepcopy(row["spec"])
    dropped["steps"] = [s for s in dropped["steps"] if s["id"] != "release_approval"]
    for s in dropped["steps"]:
        s["next"] = [n for n in s.get("next") or [] if n != "release_approval"]
    with pg_engine.begin() as conn:
        checked = review.check_edit(conn, members, row, dropped)
    assert any("your edit removes the release_approval gate" in p["detail"].lower()
               for p in checked["problems"]), checked["problems"]
    # Through the card: refused, nothing recorded or published.
    with pytest.raises(InvalidDecisionTransitionError):
        with review.approving_with(row["id"], actor="ceo", spec=dropped):
            _answer(pg_engine, settings, row["decision_id"], "approve", "ceo")
    assert _versions(pg_engine, row["workflow_definition_id"]) == 0


def test_an_edit_is_published_with_its_diff_on_the_provenance(pg_engine, settings, members,
                                                             monkeypatch):
    row = _draft(pg_engine, settings, members, monkeypatch)
    edited = _with_document_step(row["spec"])
    with review.approving_with(row["id"], actor="ceo", spec=edited):
        _answer(pg_engine, settings, row["decision_id"], "approve", "ceo")
    [prov] = _provenance(pg_engine, row["workflow_definition_id"])
    assert prov["edited"] is True
    assert prov["edit_diff"]["added"] == ["document"] and prov["edit_diff"]["edited_by"] == "ceo"
    with pg_engine.connect() as conn:
        spec = conn.execute(text("SELECT spec FROM workflow_versions WHERE id = :v"),
                            {"v": prov["workflow_version_id"]}).scalar()
    assert "document" in [s["id"] for s in spec["steps"]]
    assert spec.get("designed_by_boss")   # the gates stay judged as BOSS's


def test_an_edit_for_another_person_is_not_applied(pg_engine, settings, members, monkeypatch):
    row = _draft(pg_engine, settings, members, monkeypatch)
    with review.approving_with(row["id"], actor="cto", spec=_with_document_step(row["spec"])):
        _answer(pg_engine, settings, row["decision_id"], "approve", "ceo")
    [prov] = _provenance(pg_engine, row["workflow_definition_id"])
    assert prov["edited"] is False


def test_a_rejection_keeps_its_reason_and_the_standard_runs(pg_engine, settings, members,
                                                            monkeypatch):
    row = _draft(pg_engine, settings, members, monkeypatch)
    with pytest.raises(InvalidDecisionTransitionError):
        _answer(pg_engine, settings, row["decision_id"], "reject", "ceo", note="  ")
    assert _draft_row(pg_engine, row["id"])["status"] == "pending"
    _answer(pg_engine, settings, row["decision_id"], "reject", "ceo",
            note="A standard would do this.")
    done = _draft_row(pg_engine, row["id"])
    assert done["status"] == "rejected" and done["reject_reason"] == "A standard would do this."
    assert done["decided_by"] == "ceo" and _versions(pg_engine, row["workflow_definition_id"]) == 0
    with pg_engine.connect() as conn:
        picks = conn.execute(text("SELECT picks FROM project_seeds WHERE project_id = :p"),
                             {"p": members}).scalar()
    status = picks["designed_workflow"]
    assert status["status"] == "rejected" and status["fallback"] == row["fallback_workflow"]
    with pg_engine.begin() as conn:   # a second rejection is a no-op
        assert review.reject(conn, members, row["id"], actor="ceo",
                             reason="again")["already"] is True


def test_with_the_switch_off_no_card_is_raised(pg_engine, settings, members, monkeypatch):
    from boss_engine.services import workflow_design as wd

    row = _draft(pg_engine, settings, members, monkeypatch)
    with pg_engine.begin() as conn:
        conn.execute(text("UPDATE workflow_design_drafts SET decision_id = NULL WHERE id = :i"),
                     {"i": row["id"]})
    monkeypatch.setattr(wd, "enabled", lambda *a, **k: False)
    with pg_engine.begin() as conn:
        assert review.raise_card(conn, settings, members, row["id"]) is None


def test_the_review_screen_reads_steps_transcript_and_fit(pg_engine, settings, members,
                                                         monkeypatch):
    row = _draft(pg_engine, settings, members, monkeypatch)
    with pg_engine.connect() as conn:
        listed = review.list_drafts(conn, members)
        shown = review.get_draft(conn, members, row["id"])
    assert [d["id"] for d in listed] == [row["id"]] and listed[0]["status"] == "pending"
    assert [s["id"] for s in shown["step_list"]] == [s["id"] for s in row["spec"]["steps"]]
    assert all(s["proposed_by"] for s in shown["step_list"])
    assert shown["meeting"]["transcript"]["rounds"]
    assert shown["fit"] and shown["fit"][0]["words"] and "because" in shown["fit"][0]
    assert {a["action"] for a in shown["decision"]["actions"]} >= {"approve", "reject"}
