"""Reasoning effort is the ENGINE CONTRACT's, not one engine's (ent review should-fix 3).

BOSS is model-agnostic: a caller asks for low / medium / high; each chat adapter maps it onto
its own setting (Codex: model_reasoning_effort; Claude Code: its thinking budget) and an adapter
with no such setting ignores it WITH A NOTE, never silently."""
from __future__ import annotations

from types import SimpleNamespace

from boss_engine.services.claude_cli_adapter import ClaudeCliAdapter
from boss_engine.services.codex_cli_adapter import CodexCliAdapter
from boss_engine.services.engine_contract import apply_reasoning_effort


def _bare(cls):
    adapter = cls.__new__(cls)
    adapter.settings = SimpleNamespace()
    return adapter


def test_codex_maps_it_to_its_reasoning_effort():
    codex = _bare(CodexCliAdapter)
    got = apply_reasoning_effort(codex, "medium", engine="codex")
    assert got["applied"] and codex.reasoning_effort == "medium"
    assert "model_reasoning_effort=medium" in got["note"]


def test_claude_maps_it_to_its_thinking_budget(monkeypatch):
    claude = _bare(ClaudeCliAdapter)
    got = apply_reasoning_effort(claude, "high", engine="claude_code")
    assert got["applied"] and claude.reasoning_effort == "high"
    cred = SimpleNamespace(billing="subscription", apply=lambda env: dict(env))
    monkeypatch.setattr("boss_engine.services.claude_credential.resolve_for_pick",
                        lambda *_a, **_k: cred)
    claude.model_override = None
    assert claude._child_env()["MAX_THINKING_TOKENS"] == str(ClaudeCliAdapter.THINKING_TOKENS["high"])


def test_an_engine_without_it_ignores_it_with_a_note():
    plain = SimpleNamespace()
    got = apply_reasoning_effort(plain, "high", engine="openai")
    assert got == {"asked": "high", "applied": False, "note": got["note"]}
    assert "openai has no reasoning-effort setting" in got["note"]
    assert plain.reasoning_effort_note == got["note"]


def test_nothing_asked_changes_nothing():
    plain = SimpleNamespace()
    assert apply_reasoning_effort(plain, None)["asked"] is None
    assert apply_reasoning_effort(plain, "extreme")["applied"] is False
    assert not hasattr(plain, "reasoning_effort_note")
