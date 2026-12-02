"""An engine that is not usable here never reaches a person as raw CLI output (laptop chain
wfr_a2053065 / wfr_b48aba1f, 2026-12-01).

ROOT CAUSE. The PR's review packet called the claude CLI through the chat adapter WHILE the build
was in progress on the same thread, so owned_process spawned it as the build's sandbox uid:
sandbox_identity.env drops a raw subscription login (BOSSAPP-1480) and points CLAUDE_CONFIG_DIR at
the sandbox's empty home, and the CLI said "Not logged in · Please run /login" — while the build's
own turns (shielded through the model proxy) worked. Then the PR printed the CLI's JSON as
"Model error (not a score): claude CLI exited 1: {…}" and the step log "A model call failed
(claude CLI exited 1)".
"""
from __future__ import annotations

import subprocess

import pytest

from boss_engine.services import claude_cli_adapter as cca
from boss_engine.services import codex_cli_adapter as codex
from boss_engine.services import model_failures, model_routing, owned_process
from boss_engine.services import software_factory as sf

RAW = ('claude CLI exited 1: {"type":"result","subtype":"success","is_error":true,'
       '"duration_ms":64,"result":"Not logged in · Please run /login","session_id":"x"}')


def test_a_chat_cli_call_runs_as_boss_never_as_the_builds_sandbox_uid(monkeypatch, tmp_path):
    seen = {}

    def fake_run(args, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(args, 0, '{"result":"ok","usage":{}}', "")

    monkeypatch.setattr(owned_process, "run", fake_run)
    adapter = cca.ClaudeCliAdapter.__new__(cca.ClaudeCliAdapter)
    adapter.settings, adapter.model_override = None, None
    monkeypatch.setattr(adapter, "_command", lambda *a, **k: (["claude"], False), raising=False)
    monkeypatch.setattr(adapter, "_child_env", lambda: {}, raising=False)
    monkeypatch.setattr(adapter, "_scratch_dir", lambda: str(tmp_path), raising=False)
    monkeypatch.setattr(adapter, "_timeouts", lambda: (5, 5), raising=False)
    adapter._invoke_once("hi")
    assert seen.get("sandboxed") is False
    assert cca.CliChatBrain.SPAWN == {"sandboxed": False}
    assert issubclass(codex.CodexCliAdapter, cca.CliChatBrain)
    import inspect
    assert "**self.SPAWN" in inspect.getsource(codex.CodexCliAdapter)
    assert inspect.getsource(cca.ClaudeCliAdapter).count("**self.SPAWN") >= 2


def test_a_workload_spawn_told_not_to_sandbox_keeps_its_environment():
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "x"}
    kwargs = {"env": dict(env)}
    owner = owned_process.Owner(kind="code_task", id="crun_x")
    sandbox, args = owned_process.workload_spawn(["claude"], owner, kwargs, sandboxed=False)
    assert sandbox is None and kwargs["env"] == env and args == ["claude"]


def test_the_raw_cli_json_becomes_one_plain_line_with_the_fix():
    line = model_failures.one_line(RAW, what="Review notes skipped")
    assert line.startswith("Review notes skipped: The Claude Code subscription login was rejected")
    assert "Setup" in line
    for raw in ('"type"', "{", "session_id", "exited 1", "the the"):
        assert raw not in line.lower(), raw
    other = model_failures.one_line('codex CLI exited 2: {"error": "boom"}')
    assert "{" not in other and other.startswith("The model call failed")


def test_the_pr_review_packet_never_prints_the_raw_error():
    text = sf.fallback_review_packet(title="T", summary="S", files=[], error=RAW)
    assert "Model error" not in text and "{" not in text and "session_id" not in text
    assert "Review notes skipped: The Claude Code subscription login was rejected" in text


class _Fails:
    def create_text_response(self, prompt, system_prompt=None, model=None):
        raise RuntimeError(RAW)


class _Answers:
    def create_text_response(self, prompt, system_prompt=None, model=None):
        return ("s", "review notes", {})


def test_an_optional_call_goes_to_another_configured_flat_rate_engine(monkeypatch):
    primary = _Fails()
    primary._boss_choice = model_routing.ModelChoice("claude_code", "x")
    monkeypatch.setattr(model_routing, "project_chat_adapter", lambda *a, **k: primary)
    monkeypatch.setattr(model_routing, "routed_settings", lambda c, s, p: s)
    from boss_engine.services import setup_service
    monkeypatch.setattr(setup_service, "connected_engines",
                        lambda c, s, p: {"claude_code": {}, "codex": {"source_id": "openai_codex_chatgpt"},
                                         "openrouter": {"source_id": "k"}})
    built = []
    monkeypatch.setattr(model_routing, "adapter_for",
                        lambda choice, *a, **k: built.append(choice.engine) or _Answers())
    adapter = model_routing.optional_call_adapter(None, object(), "p")
    assert adapter.create_text_response("x")[1] == "review notes"
    assert built == ["codex"]          # never a metered engine for an optional call


def test_with_no_other_engine_the_primary_alone(monkeypatch):
    primary = _Fails()
    monkeypatch.setattr(model_routing, "project_chat_adapter", lambda *a, **k: primary)
    from boss_engine.services import setup_service
    monkeypatch.setattr(setup_service, "connected_engines", lambda c, s, p: {})
    assert model_routing.optional_call_adapter(None, object(), "p") is primary
    with pytest.raises(RuntimeError):
        primary.create_text_response("x")


def test_the_step_log_row_of_a_failed_call_carries_the_plain_line():
    from boss_engine.services import activity_log

    item = activity_log._build_llm_call({"id": "llm_1", "ts": None, "raw": {
        "ok": False, "stage": "model_call", "error": RAW, "engine": "claude_code"}})
    said = item["data"]["said"]
    assert said.startswith("The Claude Code subscription login was rejected") and "{" not in said
    ok = activity_log._build_llm_call({"id": "llm_2", "ts": None, "raw": {"ok": True}})
    assert "said" not in ok["data"]
