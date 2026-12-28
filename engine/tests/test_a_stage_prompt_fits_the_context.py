"""Every stage prompt fits the model's context, and a full context is compacted, not a failure.

boss-dogfood, 2026-12-27: crun_d5cae457 (which shipped partial PR #630) and its fix round
crun_a5606fe4 both ended as `pipeline_exception` with

    claude code agent exited 1: success — Prompt is too long

The repair's existing suite stood as the oracle (4,833 test paths) and the implement prompt
inlined every path: a 332 KB first message. These pin the class: the carried material is
budgeted deterministically, and the engine's "context is full" leads to ONE compacted retry.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from boss_engine.services import code_agent, stage_prompt_budget as spb
from boss_engine.services import governed_code_task_service as g

OVERFLOW = "claude code agent exited 1: success — Prompt is too long"


def _repo_tests(n: int = 4833) -> list[str]:
    return [f"engine/tests/area_{i % 40}/test_case_{i:05d}_behaviour.py" for i in range(n)]


# -- the budget ------------------------------------------------------------------------------

def test_the_implement_prompt_names_a_huge_suite_instead_of_inlining_it():
    prompt = g._impl_prompt("Staged builds", "Make staged builds of any length work.",
                            _repo_tests(), "pytest -q", criteria=["stages run in order"])
    assert len(prompt) < 60_000, len(prompt)
    assert "4833 test files" in prompt
    assert "test_case_04000" not in prompt


def test_a_short_suite_is_still_named_file_by_file():
    files = ["tests/test_a.py", "tests/test_b.py"]
    prompt = g._impl_prompt("t", "i", files, "pytest -q")
    assert "tests/test_a.py, tests/test_b.py" in prompt


def test_an_oversized_carried_context_is_compacted_under_budget_deterministically():
    ctx = ("=== TASK CONTEXT (shared verbatim across all pipeline stages) ===\nTASK: x\n\n"
           + "REFINED SPEC:\n" + ("A long spec paragraph. " * 9000) + "\n\n"
           + "FINDINGS:\n" + "\n".join(f"- finding {i}: something is off" for i in range(3000))
           + "\n\nFILES: " + ", ".join(_repo_tests()) + "\n\n"
           + "You are a software engineer. Do NOT commit. End with a one-line summary.\n")
    limit = spb.budget_chars()
    assert len(ctx) > 2 * limit
    out, report = spb.fit(ctx)
    assert len(out) <= limit
    assert report["before_chars"] == len(ctx) and report["after_chars"] == len(out)
    assert spb.fit(ctx)[0] == out, "deterministic: same input, same output"
    # The stage's own rules (a small paragraph) survive; the bulk is what is cut, and says so.
    assert out.startswith("=== TASK CONTEXT")
    assert "Do NOT commit. End with a one-line summary." in out
    assert "omitted by BOSS to fit the model's context" in out
    assert "- finding 0:" in out and "- finding 2999:" in out and "- finding 1500:" not in out


def test_a_prompt_under_budget_is_byte_identical():
    text = "=== TASK CONTEXT ===\nsmall\n=== END TASK CONTEXT ===\n\nDo the thing.\n"
    assert spb.fit(text) == (text, {})


def test_carried_review_findings_and_evidence_are_capped():
    findings = "\n".join(f"- [major] file_{i}.py: issue {i}" for i in range(500))
    prompt = g._targeted_fix_prompt(findings, 1)
    assert len(prompt) < g.CARRIED_MATERIAL_CHARS + 2_000
    assert "more items omitted" in prompt
    evidence = "FAILED test_x - AssertionError\n" + ("E   long traceback line\n" * 20_000)
    assert len(g._repair_resume_prompt(evidence, 2)) < g.CARRIED_MATERIAL_CHARS + 2_000
    assert len(g._cross_run_resume_prompt(evidence, 1)) < g.CARRIED_MATERIAL_CHARS + 3_000
    assert len(g._repair_prompt("BASE", evidence, 1)) < g.CARRIED_MATERIAL_CHARS + 2_000


def test_the_budget_never_exceeds_half_the_context(monkeypatch):
    monkeypatch.setenv("BOSS_STAGE_PROMPT_BUDGET_TOKENS", "999999")
    assert spb.budget_tokens() == spb.MODEL_CONTEXT_TOKENS // 2
    monkeypatch.setenv("BOSS_STAGE_PROMPT_BUDGET_TOKENS", "nonsense")
    assert spb.budget_tokens() == spb.DEFAULT_STAGE_PROMPT_TOKENS


@pytest.mark.parametrize("detail,full", [
    ("success — Prompt is too long", True),
    ("prompt is too long: 213456 tokens > 200000 maximum", True),
    ("This model's maximum context length is exceeded", True),
    ("context_length_exceeded", True),
    ("overloaded", False),
    ("Not logged in · Please run /login", False),
])
def test_the_engines_context_full_words_are_recognised(detail, full):
    assert spb.is_context_overflow(detail) is full


# -- the compacted retry ----------------------------------------------------------------------

class _Agent(code_agent.ClaudeCodeAgent):
    """run_role over a scripted _invoke: each entry is a dict answer or an exception."""

    def __init__(self, script):  # noqa: D401 — no settings needed for the scripted engine
        self.script = list(script)
        self.calls: list[dict] = []
        self.settings = type("S", (), {"claude_cli_model": "claude-sonnet-5"})()
        self.engine = "claude_code"

    def _invoke(self, prompt, cwd, **kw):
        self.calls.append({"prompt": prompt, **kw})
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


@pytest.fixture(autouse=True)
def _quiet_ledger(monkeypatch):
    monkeypatch.setattr(code_agent, "record_llm_call", lambda **_k: None)
    monkeypatch.setattr(code_agent, "record_agent_turns", lambda *_a, **_k: None)
    monkeypatch.setattr(code_agent, "_remember_shared", lambda *_a, **_k: None)


def _ok(sid="sess-2"):
    return {"result": "done", "session_id": sid, "num_turns": 3, "usage": {}}


def test_prompt_is_too_long_leads_to_one_compacted_retry_not_a_failure(tmp_path: Path):
    agent = _Agent([code_agent.ContextOverflowError(OVERFLOW, session_id="sess-1"), _ok()])
    big = "RULES: do the work.\n\n" + ", ".join(_repo_tests()) + "\n\nEnd with a summary.\n"
    r = agent.run_role(big, tmp_path)
    assert r["summary"] == "done"
    assert len(agent.calls) == 2, "exactly one retry"
    first, retry = agent.calls
    assert len(first["prompt"]) <= spb.budget_chars()
    assert len(retry["prompt"]) <= spb.budget_chars(retry=True) + len(spb.retry_note())
    assert "ran out of context" in retry["prompt"]
    assert retry["resume_session_id"] is None


def test_a_second_overflow_is_the_verdict(tmp_path: Path):
    agent = _Agent([code_agent.ContextOverflowError(OVERFLOW),
                    code_agent.ContextOverflowError(OVERFLOW)])
    with pytest.raises(code_agent.ContextOverflowError):
        agent.run_role("small prompt", tmp_path)
    assert len(agent.calls) == 2


def test_a_resumed_session_is_compacted_by_the_engine_then_asked_again(tmp_path: Path):
    agent = _Agent([code_agent.ContextOverflowError(OVERFLOW, session_id="sess-1"),
                    {"result": "compacted", "session_id": "sess-1"},
                    _ok("sess-1")])
    r = agent.run_role("--- REPAIR ATTEMPT 1 ---\nfix it", tmp_path,
                       resume_session_id="sess-1")
    assert r["summary"] == "done"
    prompts = [c["prompt"] for c in agent.calls]
    assert prompts[1] == "/compact" and agent.calls[1]["resume_session_id"] == "sess-1"
    assert prompts[2] == prompts[0] and agent.calls[2]["resume_session_id"] == "sess-1"


def test_a_resumed_session_that_cannot_compact_raises_for_the_cold_fallback(tmp_path: Path):
    agent = _Agent([code_agent.ContextOverflowError(OVERFLOW), RuntimeError("no such session")])
    with pytest.raises(RuntimeError) as err:
        agent.run_role("fix it", tmp_path, resume_session_id="sess-1")
    assert isinstance(err.value, code_agent.ContextOverflowError)


def test_the_cli_reports_a_full_context_as_its_own_class(tmp_path: Path, monkeypatch):
    """The real `_invoke` exit handling: the CLI's result object for a full context is classed
    as ContextOverflowError, never a generic (harness-noted) failure."""
    import stat

    fake = tmp_path / "claude"
    fake.write_text("#!/usr/bin/env python3\nimport json, sys\n"
                    "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': True,"
                    " 'result': 'Prompt is too long', 'session_id': 'sess-x'}))\nsys.exit(1)\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    from boss_engine.config import get_settings

    noted: list[str] = []
    monkeypatch.setattr(code_agent.harness_failures, "note_engine_error",
                        lambda msg, **_k: noted.append(msg))
    monkeypatch.setenv("BOSS_CODE_AGENT_IDLE_TIMEOUT_SECONDS", "0")
    settings = get_settings().model_copy(update={"claude_cli_path": str(fake),
                                                 "claude_code_oauth_token": "test-only"})
    agent = code_agent.ClaudeCodeAgent(settings)
    tree = tmp_path / "tree"
    tree.mkdir()
    with pytest.raises(code_agent.ContextOverflowError) as err:
        agent._invoke("hello", tree)
    assert "Prompt is too long" in str(err.value)
    assert err.value.session_id == "sess-x"
    assert not noted, "a full context is not a harness failure"
