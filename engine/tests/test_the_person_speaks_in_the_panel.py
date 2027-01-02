"""The person's part in a panel, as rules with no database (services/meeting_discussion.py).

The HTTP flow on the real database is apps/api/tests/test_a_person_takes_part_in_the_panel.py.
Here: when a discussing panel pauses, what every seat of the next phase is told about the
person's points, how the PRD says what they said (its readiness line kept last), which seat
answers, and that the scripted conformance engine plays a whole panel through the engine
contract's text call.
"""
from __future__ import annotations

from boss_engine.services import meeting_discussion as d
from boss_engine.services.meeting_service import READINESS_READY, panel_build_readiness

SEATS = [{"key": "product_manager", "title": "Product Manager", "lens": "user value and scope"},
         {"key": "engineer", "title": "Engineer / Architect",
          "lens": "technical feasibility and architecture, anything technically risky"},
         {"key": "ux_designer", "title": "UX Designer", "lens": "users, flows and accessibility"}]

TURNS = [{"label": "P1", "seq": 1, "kind": "pushback", "after_phase": "round1",
          "body": "Drop the PDF export, a summary on screen is enough.",
          "reply_seat": "Product Manager", "reply_body": "Agreed, the export goes."},
         {"label": "P2", "seq": 2, "kind": "question", "after_phase": "round2",
          "body": "What about mobile?", "reply_seat": None, "reply_body": None}]


def _run(pacing=None, meeting_type="prd_panel"):
    c = {"meeting_type": meeting_type}
    if pacing:
        c["pacing"] = pacing
    return {"id": "mrun_1", "project_id": "p", "constraints": c}


def test_only_a_discussing_prd_panel_pauses_and_only_between_debating_phases():
    talk = _run("discuss")
    assert [p for p in ("research", "round1", "round2", "synthesis", "draft")
            if d.pauses_after(talk, p, "x")] == ["round1", "round2", "synthesis"]
    assert not d.pauses_after(talk, "synthesis", "finalize")
    assert not d.pauses_after(_run(), "round1", "round2")            # nobody said to wait
    assert not d.pauses_after(_run("run"), "round1", "round2")
    assert not d.pauses_after(_run("discuss", "standup"), "round1", "round2")
    assert d.pacing_of({"pacing": "DISCUSS"}) == "discuss"
    assert d.pacing_of({"pacing": "later"}) == "run" and d.pacing_of(None) == "run"


def test_the_person_may_speak_while_the_panel_debates_or_waits_for_them():
    assert d.speakable("running", "round2") and d.speakable("awaiting_person", "round2")
    assert d.speakable("awaiting_person", "draft")       # paused after the synthesis
    assert not d.speakable("running", "draft")           # the PRD is being written
    assert not d.speakable("completed", "done") and not d.speakable("failed", "round1")


def test_every_seat_is_told_each_point_and_to_answer_it_by_name():
    block = d.person_block(TURNS, "round2")
    assert d.PERSON_MARK in block
    assert 'P1 (pushback, after the opening views): "Drop the PDF export' in block
    assert 'Answered by Product Manager: "Agreed, the export goes."' in block
    assert 'On P<n>' in block and "constraints win" in block
    assert "[from you: P<n>]" in d.person_block(TURNS, "synthesis")
    assert "Decisions from you" in d.person_block(TURNS, "draft")
    assert d.person_block([], "round2") == ""


def test_the_prd_says_what_the_person_said_and_keeps_its_readiness_line_last():
    prd = "# PRD\n\nThe feature.\n\nBUILD READINESS: READY"
    out = d.with_person_section(prd, TURNS)
    assert d.PRD_SECTION in out and "**P1** (pushback) [from you]: Drop the PDF export" in out
    assert "  - Product Manager: Agreed, the export goes." in out
    assert out.rstrip().splitlines()[-1] == "BUILD READINESS: READY"
    assert panel_build_readiness(out)[1] == READINESS_READY
    assert d.with_person_section(out, TURNS) == out          # never twice
    assert d.with_person_section(prd, []) == prd


def test_the_seat_the_facilitator_names_answers_else_the_product_seat():
    assert d.pick_seat("SEAT: engineer", SEATS)["key"] == "engineer"
    assert d.pick_seat("**SEAT:** UX Designer", SEATS)["key"] == "ux_designer"
    assert d.pick_seat("I think the engineer", SEATS)["key"] == "product_manager"
    assert d.pick_seat("SEAT: nobody", SEATS[1:])["key"] == "engineer"


def test_the_prompts_carry_the_persons_words_and_ask_for_a_direct_answer():
    turn = {**TURNS[1], "label": "P2"}
    route = d.route_prompt(turn, SEATS)
    assert d.ROUTE_MARK in route and '"What about mobile?"' in route and "SEAT: <key>" in route
    reply = d.reply_prompt("DIRECTIVE: x\n", turn, [TURNS[0]], "--- PM ---\nkeep it small")
    assert d.REPLY_MARK in reply and "answer it in your first sentence" in reply
    assert "P1:" in reply and "answered by Product Manager" in reply


def test_the_scripted_engine_plays_the_whole_discussion_through_the_text_call():
    """The engine contract's text call is create_text_response(prompt, system_prompt=...)."""
    from boss_engine.services.scripted_engine import ScriptedChatAdapter

    a = ScriptedChatAdapter()
    _r, seat, _u = a.create_text_response(
        d.route_prompt(TURNS[1] | {"body": "Is it technically risky?"}, SEATS),
        system_prompt="You are the Facilitator / Chief of Staff.")
    assert seat == "SEAT: engineer"
    _r, answer, _u = a.create_text_response(
        d.reply_prompt("", TURNS[1], [], ""),
        system_prompt="You are the UX Designer in a cross-functional product meeting at BOSS.")
    assert answer.startswith("Direct answer:") and "What about mobile?" in answer
    _r, turn, _u = a.create_text_response(
        "DIRECTIVE: x\n" + d.person_block(TURNS, "round2"),
        system_prompt="You are the UX Designer in a cross-functional product meeting at BOSS.")
    assert "On P1 (Drop the PDF export" in turn and "On P2 (What about mobile?)" in turn
    _r, synth, _u = a.create_text_response(
        d.person_block(TURNS, "synthesis") + "\nProduce the meeting's CONVERGED OUTPUT",
        system_prompt="You are the Facilitator / Chief of Staff.")
    assert "[from you: P1]" in synth
    # A prompt that is not a panel's is still the generic review packet.
    _r, other, _u = a.create_text_response("Summarise this build", system_prompt="")
    assert other.startswith("## Implementation summary")


def test_the_boundary_holds_ids_to_their_shape_before_any_lookup_and_cleans_the_words():
    class _NoQuery:
        def execute(self, *_a, **_k):
            raise AssertionError("a malformed id must never be looked up")

    for project, run in (("../../etc", "mrun_abc"), ("p", "../mrun_abc"), ("p", "crun_abc"),
                         ("p" * 200, "mrun_abc"), (None, "mrun_abc"), ("p", 7)):
        assert d.known_run(_NoQuery(), project, run) is None
    assert d.normalize_body("  Keep\x00 it\x07 short\r\n\x1b[31mplease  ") == "Keep it short\n[31mplease"
    assert d.normalize_body("x" * 5000) == "x" * d.MAX_BODY
    assert d.normalize_body(None) == "" and d.normalize_body(42) == ""
    assert d.normalize_kind("PushBack") == "pushback" and d.normalize_kind("<script>") == "note"
    assert d.normalize_pacing(" Discuss ") == "discuss" and d.normalize_pacing("later") is None
