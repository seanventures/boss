"""A NEXT STAGE CONTINUES ITS PREDECESSOR'S SESSION — OR STARTS FRESH — ON EVERY ENGINE, AND A
REVIEWER NEVER INHERITS THE BUILDER'S (BOSSAPP-1513).

The engine contract (engine_contract.ContractedAgent.run_role) is the one place this is decided,
so it is asserted there, on the scripted conformance engine as the poorest engine (no sessions)
and the richest (native resume), and on a second engine handed the first one's session id:

  1. a writer's next stage (`resume_fallback="fresh"`) resumes natively where the engine can, and
     otherwise starts fresh on its own complete prompt — never a seeded "continuing" prompt;
  2. a read-only session never continues a writer's session, nor one this process cannot vouch
     for: independent review is a product rule, whatever the engine;
  3. a read-only session may continue a read-only one (a design part the joint session missed);
  4. a session id is only ever resumed on the engine that issued it;
  5. the start profile records every session: asked, first event, end, gap, resumed.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from boss_engine.services import engine_contract as ec
from boss_engine.services import scripted_engine, start_profile
from boss_engine.services.llm_telemetry import clear_llm_context, set_llm_context

POOREST: set[str] = set()
RICHEST = {"resume", "read_only", "turn_limit", "reports_cost", "streams_turns"}


@pytest.fixture(autouse=True)
def _context():
    scripted_engine.reset()
    set_llm_context(run_id="crun_conts_1")
    yield
    clear_llm_context()
    scripted_engine.reset()


def _agent(caps, name=None):
    inner = scripted_engine.ScriptedEngine(faults=set(), caps=caps, app_dir="")
    if name:
        inner.engine = name
    return ec.contracted(inner)


def _calls():
    return scripted_engine.run_state("crun_conts_1").calls


def _ask(agent, stage, cwd, **kw):
    set_llm_context(stage=stage)
    return agent.run_role(f"TASK for {stage}: build the slug service", cwd, **kw)


@pytest.mark.parametrize("caps", [POOREST, RICHEST], ids=["poorest", "richest"])
def test_a_writers_next_stage_resumes_natively_or_starts_fresh(tmp_path: Path, caps):
    agent = _agent(caps)
    first = _ask(agent, "implement", tmp_path)
    nxt = _ask(agent, "quality", tmp_path, resume_session_id=first["session_id"],
               resume_fallback="fresh")
    call = _calls()[-1]
    if "resume" in caps:
        assert call["resumed"] == first["session_id"] and nxt.get("session_continued")
    else:
        assert call["resumed"] is None and not nxt.get("session_continued")
        assert "CONTINUING AN EARLIER SESSION" not in call["full_prompt"], \
            "a next stage on an engine with no sessions starts fresh, not seeded"
    # The warm repair path keeps its seeded fallback.
    _ask(agent, "repair", tmp_path, resume_session_id=first["session_id"])
    if "resume" not in caps:
        assert "CONTINUING AN EARLIER SESSION" in _calls()[-1]["full_prompt"]


@pytest.mark.parametrize("caps", [POOREST, RICHEST], ids=["poorest", "richest"])
@pytest.mark.parametrize("fallback", ["fresh", "seed"])
def test_a_reviewer_never_inherits_the_builders_session(tmp_path: Path, caps, fallback):
    agent = _agent(caps)
    builder = _ask(agent, "implement", tmp_path)
    _ask(agent, "review_code", tmp_path, read_only=True,
         resume_session_id=builder["session_id"], resume_fallback=fallback)
    call = _calls()[-1]
    assert call["read_only"] and call["resumed"] is None
    assert "CONTINUING AN EARLIER SESSION" not in call["full_prompt"]
    # Nor a session this process cannot vouch for.
    _ask(agent, "review_code", tmp_path, read_only=True, resume_session_id="sess-from-elsewhere")
    assert _calls()[-1]["resumed"] is None


def test_a_reader_may_continue_a_readers_session(tmp_path: Path):
    agent = _agent(RICHEST)
    joint = _ask(agent, "design", tmp_path, read_only=True)
    _ask(agent, "spec", tmp_path, read_only=True, resume_session_id=joint["session_id"],
         resume_fallback="fresh")
    assert _calls()[-1]["resumed"] == joint["session_id"]


def test_a_session_is_resumed_only_on_the_engine_that_issued_it(tmp_path: Path):
    first = _ask(_agent(RICHEST), "implement", tmp_path)
    other = _agent(RICHEST, name="other_engine")
    _ask(other, "quality", tmp_path, resume_session_id=first["session_id"],
         resume_fallback="fresh")
    assert _calls()[-1]["resumed"] is None


@pytest.mark.parametrize("caps", [POOREST, RICHEST], ids=["poorest", "richest"])
def test_the_start_profile_records_every_session(tmp_path: Path, caps):
    start_profile.begin("crun_conts_1")
    try:
        agent = _agent(caps)
        start_profile.mark("workspace_ready", "crun_conts_1")
        first = _ask(agent, "implement", tmp_path)
        _ask(agent, "quality", tmp_path, resume_session_id=first["session_id"],
             resume_fallback="fresh")
        prof = start_profile.summary("crun_conts_1")
    finally:
        start_profile.finish(None, "crun_conts_1", None)
    assert prof["claimed_to_first_prompt"] is not None
    for p in ("claimed", "workspace_ready", "first_prompt", "engine_started", "first_event"):
        assert p in prof["points"], p
    s1, s2 = prof["sessions"]
    assert (s1["stage"], s2["stage"]) == ("implement", "quality")
    assert s1["to_first_event"] is not None and s1["seconds"] is not None
    assert s2["gap_from_previous"] is not None and s2["resumed"] == ("resume" in caps)
    assert start_profile.summary("crun_conts_1") is None, "forgotten once written"


@pytest.mark.parametrize("caps", [POOREST, {"resume"}, {"resume", "fork_session"}],
                         ids=["poorest", "resume", "resume+fork"])
def test_a_pass_that_may_be_reverted_never_writes_into_the_session_it_continues(tmp_path: Path, caps):
    """Review of PR #394: a reverted quality pass that resumed the implementer's session IN
    PLACE left its edits in the history every later fix round resumes. A fork is native only
    where the engine forks; anywhere else the pass starts fresh."""
    agent = _agent(caps)
    builder = _ask(agent, "implement", tmp_path)
    q = _ask(agent, "quality", tmp_path, resume_session_id=builder["session_id"],
             resume_fallback="fresh", fork_session=True)
    call = _calls()[-1]
    if "fork_session" in caps:
        assert call["resumed"] == builder["session_id"] and call["fork"]
        assert q.get("session_continued") and q["session_id"] != builder["session_id"]
    else:
        assert call["resumed"] is None and not call["fork"], \
            "resuming in place would write into the builder's session"
        assert "CONTINUING AN EARLIER SESSION" not in call["full_prompt"]


def test_the_quality_pass_forks_and_a_reverted_one_is_never_carried_on():
    import inspect

    from boss_engine.services import governed_code_task_service as gov

    src = inspect.getsource(gov._run_governed_code_task)
    at = src.index('set_llm_context(stage="quality")')
    block = src[at:at + 1800]
    assert "fork_session=True" in block and 'resume_fallback="fresh"' in block
    # Adopted only once the pass is kept (it is reverted when it fails the verify).
    assert block.index("if q_ok:") < block.index("impl_session_id = (_qr or {})")


class _SaysWhetherItResumed:
    """An engine that, like Codex, never resumes a read-only seat — and says so."""

    engine = "says_engine"
    capabilities = ec.EngineCapabilities(resume=True, read_only=True)

    def run_role(self, prompt, cwd, *, read_only=False, resume_session_id=None, **_):
        resumed = bool(resume_session_id) and not read_only
        return {"summary": "ok", "session_id": resume_session_id if resumed else "s-new",
                "resumed": resumed}


def test_continued_is_the_engines_word_not_the_request(tmp_path: Path):
    agent = ec.contracted(_SaysWhetherItResumed())
    start_profile.begin("crun_conts_1")
    try:
        set_llm_context(stage="design")
        first = agent.run_role("design it", tmp_path, read_only=True)
        set_llm_context(stage="spec")
        nxt = agent.run_role("spec it", tmp_path, read_only=True,
                             resume_session_id=first["session_id"], resume_fallback="fresh")
        prof = start_profile.summary("crun_conts_1")
    finally:
        start_profile.finish(None, "crun_conts_1", None)
    assert not nxt.get("session_continued"), "the engine started fresh: no reuse is claimed"
    assert [s["resumed"] for s in prof["sessions"]] == [False, False]
