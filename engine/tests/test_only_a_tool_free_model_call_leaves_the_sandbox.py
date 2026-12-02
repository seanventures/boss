"""ONLY A MODEL CALL WITH PROVABLY NO TOOLS RUNS OUTSIDE THE SANDBOX (PR #437 review, BLOCKING).

A chat CLI spawned while a build runs would otherwise run as the build's sandbox uid (no
login). Running it as BOSS is safe only when the model can do nothing but answer: review and
panel prompts carry repository content, and Codex's `exec --sandbox read-only` still runs shell
reads (an injected `cat ~/boss/.env` would read BOSS's files). The decision is tool_free_spawn's,
from the real argv and cwd; every chat-CLI spawn goes through it."""
import ast
import inspect
import subprocess
from pathlib import Path

from boss_engine.services import claude_cli_adapter as cca
from boss_engine.services import codex_cli_adapter as codex
from boss_engine.services import owned_process
from boss_engine.services.tool_free_spawn import spawn_kwargs, tool_free

NO_TOOLS = list(cca.ClaudeCliAdapter._NO_BUILTIN_TOOLS)


def test_claude_with_every_no_tools_switch_in_an_empty_dir_may_run_as_boss(tmp_path):
    argv = ["nice", "-n", "10", "/usr/local/bin/claude", "-p", "x", *NO_TOOLS]
    assert spawn_kwargs(argv, str(tmp_path)) == {"sandboxed": False}


def test_a_claude_spawn_missing_any_switch_stays_sandboxed(tmp_path):
    for drop in ("--strict-mcp-config", "--disable-slash-commands"):
        argv = ["claude", "-p", "x", *[a for a in NO_TOOLS if a != drop]]
        assert spawn_kwargs(argv, str(tmp_path)) == {}, drop
    assert spawn_kwargs(["claude", "-p", "x", "--strict-mcp-config",
                         "--disable-slash-commands", "--tools", "Bash"], str(tmp_path)) == {}
    for widen in (["--mcp-config", "m.json"], ["--allowedTools", "Bash"],
                  ["--dangerously-skip-permissions"], ["--add-dir", "/"]):
        assert spawn_kwargs(["claude", "-p", "x", *NO_TOOLS, *widen], str(tmp_path)) == {}


def test_a_working_directory_with_project_files_or_none_stays_sandboxed(tmp_path):
    (tmp_path / ".mcp.json").write_text("{}")
    assert not tool_free(["claude", *NO_TOOLS], str(tmp_path))
    assert not tool_free(["claude", *NO_TOOLS], None)


def test_codex_and_any_other_engine_stay_sandboxed(tmp_path):
    argv = ["codex", "exec", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
            "--sandbox", "read-only", "--json", "-"]
    assert spawn_kwargs(argv, str(tmp_path)) == {}
    assert spawn_kwargs(["gemini", "-p", "x", *NO_TOOLS], str(tmp_path)) == {}


def test_the_codex_adapter_spawns_sandboxed(monkeypatch, tmp_path):
    seen = {}

    def fake_run(args, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(owned_process, "run", fake_run)
    adapter = codex.CodexCliAdapter.__new__(codex.CodexCliAdapter)
    adapter.settings, adapter.model_override = None, None
    monkeypatch.setattr(adapter, "_codex_bin", lambda: "codex", raising=False)
    monkeypatch.setattr(adapter, "_child_env", lambda: {}, raising=False)
    monkeypatch.setattr(adapter, "_scratch_dir", lambda: str(tmp_path), raising=False)
    try:
        adapter._invoke("hi")
    except Exception:  # noqa: BLE001 — no final message from the fake; the spawn is what counts
        pass
    assert "sandboxed" not in seen or seen["sandboxed"] is not False


def test_no_chat_adapter_leaves_the_sandbox_but_through_the_one_decision():
    """Any spawn in a chat-adapter module that passes `sandboxed` passes it from
    spawn_kwargs — never a literal — so a new adapter with tools cannot opt out by itself."""
    for mod in (cca, codex):
        tree = ast.parse(Path(inspect.getsourcefile(mod)).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "sandboxed":
                raise AssertionError(f"{mod.__name__}: a literal sandboxed= on a spawn")
            if isinstance(node, ast.Dict):
                keys = [k.value for k in node.keys if isinstance(k, ast.Constant)]
                assert "sandboxed" not in keys, f"{mod.__name__}: a sandboxed dict literal"
        assert not hasattr(mod, "SPAWN")
    assert not hasattr(cca.CliChatBrain, "SPAWN")


def test_the_claude_adapters_real_commands_are_tool_free(tmp_path, monkeypatch):
    from types import SimpleNamespace

    adapter = cca.ClaudeCliAdapter.__new__(cca.ClaudeCliAdapter)
    adapter.settings = SimpleNamespace(claude_cli_model=None)
    adapter.model_override = None
    monkeypatch.setattr(adapter, "_claude_bin", lambda: "claude", raising=False)
    for system in (None, "answer"):
        cmd, _stdin = adapter._command("hi", system)
        assert tool_free(cmd, str(tmp_path)), cmd


def test_an_optional_call_tries_a_tool_free_engine_before_one_with_tools(monkeypatch):
    from boss_engine.services import model_routing as mr
    from boss_engine.services import setup_service

    class Primary:
        _boss_choice = mr.ModelChoice("ollama", "x")

    monkeypatch.setattr(mr, "project_chat_adapter", lambda *a, **k: Primary())
    monkeypatch.setattr(mr, "routed_settings", lambda c, s, p: s)
    monkeypatch.setattr(setup_service, "connected_engines",
                        lambda *a, **k: {"codex": {}, "claude_code": {}})
    built = []
    monkeypatch.setattr(mr, "adapter_for", lambda choice, *a, **k: built.append(choice.engine)
                        or choice.engine)
    mr.optional_call_adapter(None, None, "p")
    assert built[0] == "claude_code"
