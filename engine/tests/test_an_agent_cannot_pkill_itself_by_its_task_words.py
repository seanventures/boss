"""No word of a task is on the coding agent's command line, so the agent cannot kill itself.

crun_292e6a16 (word-of-the-day, 2027-01-02 03:19): the implement agent restarted its own server
with `pkill -f "app.main"`. `pkill -f` matches every process's full command line, and the stage
prompt and the TASK CONTEXT (title, spec, criteria) rode on the `claude` command line: the regex
matched "app/main" in the spec, the SIGTERM went to the agent's own CLI, and the build failed with
"claude code agent exited 143" and a partial PR. Now the prompt goes on stdin and the TASK CONTEXT
is read from a file: a pattern from the task can match nothing in the argv.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from boss_engine.config import get_settings
from boss_engine.services import code_agent
from boss_engine.services import governed_code_task_service as g
from boss_engine.services.code_agent import ClaudeCodeAgent
from tests.test_a_build_fans_out_inside_its_sandbox import _Spawned, spawned_child

SPEC = ("Word of the Day: FastAPI in app/main.py, started with python3 -m app.main; "
        "favourites in data/favourites.db")
WORDS = ("app.main", "app/main", "favourites", "Word of the Day", "uvicorn")


def _launch(monkeypatch, tmp_path: Path, prompt: str, **kwargs) -> dict:
    seen: dict = {}
    monkeypatch.setattr(code_agent.owned_process, "popen",
                        lambda cmd, **kw: spawned_child(seen, cmd, kw))
    monkeypatch.setattr(code_agent, "register_seat", lambda *a, **k: None)
    monkeypatch.setenv("BOSS_CAPTURE_AGENT_TURNS", "0")
    from boss_engine.services import claude_credential
    monkeypatch.setattr(claude_credential, "resolve_claude_credential",
                        lambda settings, **_k: claude_credential.ClaudeCredential("none"))
    with pytest.raises(_Spawned):
        ClaudeCodeAgent(get_settings())._invoke(prompt, tmp_path, **kwargs)
    return seen


def _matches(pattern: str, argv: list[str]) -> bool:
    """What `pkill -f <pattern>` tests: an extended regex over the joined command line."""
    return re.search(pattern, " ".join(argv)) is not None


@pytest.mark.parametrize("read_only", [False, True])
def test_no_task_word_is_on_the_agents_command_line(monkeypatch, tmp_path, read_only):
    block = g._ctx_block("Word of the Day", SPEC, ["Show a word", "Save a favourite"])
    seen = _launch(monkeypatch, tmp_path, block + "Implement it: " + SPEC, read_only=read_only)
    for word in WORDS:
        assert not _matches(word, seen["cmd"]), (word, seen["cmd"])
    # The agent still gets every word: the prompt on stdin, the TASK CONTEXT from its file.
    assert "python3 -m app.main" in seen["prompt"]
    assert seen["system"] == block and "app/main.py" in seen["system"]


def test_a_resumed_session_keeps_the_task_off_its_command_line(monkeypatch, tmp_path):
    block = g._ctx_block("Word of the Day", SPEC, ["Show a word"])
    monkeypatch.setattr(code_agent, "_session_shared", lambda sid: block if sid == "sess-wotd" else "")
    seen = _launch(monkeypatch, tmp_path, "Fix app/main.py.", resume_session_id="sess-wotd")
    assert not any(_matches(w, seen["cmd"]) for w in WORDS)
    assert seen["prompt"].startswith("Fix app/main.py.") and seen["system"] == block


def test_the_task_context_file_is_removed_when_the_call_ends(monkeypatch, tmp_path):
    block = g._ctx_block("Word of the Day", SPEC, ["Show a word"])
    seen = _launch(monkeypatch, tmp_path, block + "Go.")
    path = seen["cmd"][seen["cmd"].index("--append-system-prompt-file") + 1]
    assert not os.path.exists(path)


def test_a_file_that_cannot_be_made_passes_the_context_inline(monkeypatch, tmp_path):
    """Never a failed build over this: no file, the old inline flag."""
    import tempfile

    def refuse(*_a, **_k):
        raise OSError("read-only")

    monkeypatch.setattr(tempfile, "mkstemp", refuse)
    block = g._ctx_block("Word of the Day", SPEC, ["Show a word"])
    seen = _launch(monkeypatch, tmp_path, block + "Go.")
    assert seen["cmd"][seen["cmd"].index("--append-system-prompt") + 1] == block


def test_a_writing_agent_is_told_to_stop_its_processes_by_pid():
    assert "Never `pkill -f`" in code_agent._WRITING_RULE


class _Ident:
    def __init__(self, run_dir: Path):
        self.run_dir = run_dir


def test_in_a_sandboxed_run_only_the_closed_run_directory_makes_it_readable(monkeypatch,
                                                                          tmp_path):
    """Inside a run directory no other uid can enter: readable by the run's uid ("other" to
    BOSS's file), never group- or world-writable. A run directory others could enter: no file."""
    import stat

    from boss_engine.services import sandbox_identity

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    os.chmod(run_dir, 0o770)
    monkeypatch.setattr(sandbox_identity, "current", lambda: _Ident(run_dir))
    token = code_agent._PROMPT_FILES.set([])
    try:
        path = code_agent._system_prompt_file("TASK CONTEXT: app/main.py")
        assert path and Path(path).read_text() == "TASK CONTEXT: app/main.py"
        assert Path(path).parent.parent == run_dir
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o604
        assert stat.S_IMODE(os.stat(Path(path).parent).st_mode) == 0o711
        code_agent._drop_prompt_file(path)
        assert not Path(path).parent.exists()
        os.chmod(run_dir, 0o775)
        assert code_agent._system_prompt_file("TASK CONTEXT") is None
        assert [p.name for p in run_dir.iterdir()] == []
    finally:
        code_agent._PROMPT_FILES.reset(token)
