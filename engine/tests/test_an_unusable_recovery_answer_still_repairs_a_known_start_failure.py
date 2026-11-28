"""An unusable recovery answer is kept, and a known start failure is still repaired.

Enterprise validation, November 27 replay: the Recipe Box preview failed on a missing Next.js
production build. The recovery agent "returned an unusable structured answer", BOSS handed the
step to a person without starting an app repair, and the model's own answer was not kept, so
nobody could say why it was refused. Now the answer is kept (redacted, capped) on the decision
and its event, and a cause BOSS knows how to repair — missing build output, missing virtualenv
or dependencies, the wrong port — is repaired on the app's branch instead of handed off.
"""
from __future__ import annotations

import shutil
import socket
import subprocess
from pathlib import Path

import pytest

from boss_engine.services import agent_decision as ad
from boss_engine.services import preview_service as ps
from boss_engine.services import step_recovery as sr

REPO = Path(__file__).resolve().parents[2]


def _exited(code: int, output: str) -> str:
    """The preview's own failure sentence for an app that exited (preview_service.start_preview)."""
    return f"the app exited (code {code}) before serving HTTP: " + ps.why_it_failed_text(output)


def _ran(argv: list[str], cwd: Path) -> tuple[int, str]:
    done = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=60)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def next_missing_build() -> str:
    """Next.js's own message for `next start` with no build, read from the installed package."""
    for source in REPO.glob("apps/web/node_modules/next/dist/esm/server/next-server.js"):
        text = source.read_text(errors="ignore")
        at = text.find("Could not find a production build")
        if at >= 0:
            message = text[at:text.find("`", at)].replace("${this.distDir}", ".next")
            return _exited(1, f"Error: {message}\n    at NextNodeServer.getBuildId\n")
    pytest.skip("Next.js is not installed beside the console")


def venv_missing(tmp_path: Path) -> str:
    """What sh says starting a declared `.venv/bin/python` in a clone that has no .venv."""
    code, output = _ran(["sh", "-c", ".venv/bin/python app.py"], tmp_path)
    assert code != 0
    return _exited(code, output)


def module_missing(tmp_path: Path) -> str:
    code, output = _ran(["python3", "-c", "import pandas_not_installed_here"], tmp_path)
    return _exited(code, output)


def node_module_missing(tmp_path: Path) -> str:
    if not shutil.which("node"):
        pytest.skip("no node on this host")
    code, output = _ran(["node", "-e", "require('express_not_installed_here')"], tmp_path)
    return _exited(code, output)


def wrong_port_from_the_proof(tmp_path: Path) -> str:
    """The app-start proof's own failure for a server that ignores $PORT."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        fixed = sock.getsockname()[1]
    (tmp_path / "server.py").write_text(
        "from http.server import HTTPServer, SimpleHTTPRequestHandler\n"
        f"print('Serving on http://0.0.0.0:{fixed}', flush=True)\n"
        f"HTTPServer(('0.0.0.0', {fixed}), SimpleHTTPRequestHandler).serve_forever()\n")
    (tmp_path / "boss.preview.command").write_text("python3 server.py\n")
    record = ps.prove_app_serves(tmp_path, ["server.py", "boss.preview.command"], timeout=30)
    assert record.get("wrong_port") == fixed, record
    return str(record["error"])


SECRET = "sk-" + "abcdefghijklmnopqrstuvwxyz0123456789ABCD"
UNUSABLE = f'I would repair it. {{"action": "fix the app", "note": "use {SECRET}"'


def _preview_failure(why: str) -> dict:
    return {"build_run_id": "crun_1", "preview_id": "prev_1", "headline": why, "why": why,
            "phase": "preview", "status": "failed", "reason_code": "boot_crash"}


@pytest.fixture
def offline(monkeypatch):
    """decide() with no database: its budget, read tools and event are the seams."""
    events: list[dict] = []
    monkeypatch.setattr(sr, "limits", lambda *_a, **_k: {"budget_usd_micros": 1_000_000})
    monkeypatch.setattr(sr, "budget_left", lambda *_a, **_k: (True, ""))
    monkeypatch.setattr(sr, "spent", lambda *_a, **_k: 0)
    monkeypatch.setattr(sr, "_read_tools", lambda *_a, **_k: (None, None))
    monkeypatch.setattr(sr, "emit_event", lambda *a, **_k: events.append(a[-1]) or "evt")
    monkeypatch.setattr(sr, "recovery_threshold", lambda *_a, **_k: 0.7)
    return events


def _unusable(*_a, **_k):
    return {"decision": None, "refused": "not the JSON object asked for",
            "answered": ad.answered_text(UNUSABLE), "cost_usd_micros": 12, "turns": 3,
            "by": {"engine": "codex", "model": "stub", "source": "routed"}}


def _decide(why: str, *, state: dict | None = None) -> dict:
    return sr.decide(object(), object(), project_id="p", run_id="wfr_1", step_id="preview",
                     kind="preview", evidence={"failure": _preview_failure(why)},
                     state=state if state is not None else {},
                     agent={"name": "Helm", "role": "engineer"}, adapter=object())


def test_a_missing_next_build_is_repaired_when_the_answer_is_unusable(monkeypatch, offline):
    monkeypatch.setattr(sr, "ask_model", _unusable)
    entry = _decide(next_missing_build())
    assert entry["action"] == sr.FIX_APP, entry
    assert entry["known_cause"] == "missing_build_output"
    assert "next build" in entry["note"]
    assert entry["by"]["source"] == "known start failure"
    assert "unusable" in entry["reasoning"]


def test_the_models_unusable_answer_is_kept_redacted_on_the_decision(monkeypatch, offline):
    monkeypatch.setattr(sr, "ask_model", _unusable)
    entry = _decide(next_missing_build())
    assert "I would repair it" in entry["model_answer"]
    assert SECRET not in entry["model_answer"]
    assert "I would repair it" in offline[-1]["model_answer"]
    assert SECRET not in offline[-1]["model_answer"]


def test_a_boss_fix_for_an_app_side_preview_ends_in_an_app_repair(monkeypatch, offline):
    """#386's guard first: an action outside the allowed set is refused (an app-side preview
    never reaches fix_boss); the refusal then gets the known repair, never FIX_BOSS."""
    def says_fix_boss(*_a, **_k):
        return {"decision": {"action": sr.FIX_BOSS, "cause": "BOSS's launcher", "confidence": 0.95,
                             "reasoning": "it is BOSS's fault", "evidence": ["x"],
                             "boss_fix": {"title": "patch the launcher"}},
                "cost_usd_micros": 5, "by": {"engine": "codex", "model": "stub"}}

    monkeypatch.setattr(sr, "ask_model", says_fix_boss)
    entry = _decide(next_missing_build())
    assert entry["action"] == sr.FIX_APP, entry
    assert entry["action"] != sr.FIX_BOSS
    assert "not allowed" in str(entry["by"].get("model_said"))


def test_an_unknown_cause_still_goes_to_a_person_and_says_why(monkeypatch, offline):
    monkeypatch.setattr(sr, "ask_model", _unusable)
    entry = _decide(_exited(1, "TypeError: Cannot read properties of undefined (reading 'x')"))
    assert entry["action"] == sr.ASK_PERSON
    assert "unusable" in entry["question"] and "changed nothing" in entry["question"]
    assert "I would repair it" in entry["model_answer"]


def test_a_known_repair_that_did_not_hold_is_not_tried_again(monkeypatch, offline):
    monkeypatch.setattr(sr, "ask_model", _unusable)
    state: dict = {}
    first = _decide(next_missing_build(), state=state)
    assert first["action"] == sr.FIX_APP
    again = _decide(next_missing_build(), state=state)
    assert again["action"] == sr.ASK_PERSON, again


def test_the_fallback_never_alternates_with_the_model_in_one_window(monkeypatch, offline):
    """fix_app → the model's own retry → unusable again: the second unusable answer is a
    person's question, not a second fallback fix_app."""
    state: dict = sr.open_window({})
    monkeypatch.setattr(sr, "ask_model", _unusable)
    assert _decide(next_missing_build(), state=state)["action"] == sr.FIX_APP

    def says_retry(*_a, **_k):
        return {"decision": {"action": sr.RETRY, "cause": "try again", "confidence": 0.9,
                             "reasoning": "transient", "evidence": ["x"], "backoff_seconds": 0},
                "cost_usd_micros": 5, "by": {"engine": "codex", "model": "stub"}}

    monkeypatch.setattr(sr, "ask_model", says_retry)
    assert _decide(next_missing_build(), state=state)["action"] == sr.RETRY
    monkeypatch.setattr(sr, "ask_model", _unusable)
    third = _decide(next_missing_build(), state=state)
    assert third["action"] == sr.ASK_PERSON, third
    # A new window (a person's Retry) may try the known repair again.
    state = sr.open_window(state, why="a person pressed Retry")
    assert _decide(next_missing_build(), state=state)["action"] == sr.FIX_APP


def _repair_for(why: str):
    failure = _preview_failure(why)
    signature, _pattern = sr.cause_signature("preview", failure)
    return sr.known_start_repair("preview", failure, allowed=sr.KINDS["preview"], last={},
                                 signature=signature)


@pytest.mark.parametrize("produce,cause", [
    (lambda tmp: next_missing_build(), "missing_build_output"),
    (venv_missing, "missing_dependencies"),
    (module_missing, "missing_dependencies"),
    (node_module_missing, "missing_dependencies"),
    (lambda tmp: ps.wrong_port_note(5000, 41234), "wrong_port"),
    (wrong_port_from_the_proof, "wrong_port"),
])
def test_each_known_start_failure_is_read_from_what_really_produces_it(tmp_path, produce, cause):
    got = _repair_for(produce(tmp_path))
    assert got and got["action"] == sr.FIX_APP and got["known_cause"] == cause, got
    assert got["note"]


def test_anything_else_is_not_repaired_on_a_pattern(tmp_path):
    if shutil.which("node"):
        (tmp_path / "x.js").write_text("require('./routes/missing')\n")
        code, output = _ran(["node", "x.js"], tmp_path)
        assert _repair_for(_exited(code, output)) is None   # the app's own code: the model's call
    # The deploy's "nothing is listening on 8000" is a stale port on the TARGET, not the app's
    # code: no app repair is chosen for it.
    from boss_engine.services.deployment_connectors import SSHContainerConnector

    stale = SSHContainerConnector._why_unreachable(
        object.__new__(SSHContainerConnector),
        {"required_resources": [{"kind": "app_port", "name": "3020"}]}, None,
        probed_url="http://203.0.113.7:8000/")
    assert "nothing is listening on 8000" in stale
    assert _repair_for(stale) is None
    for why in ("the app needs a secret only you can set: PAYMENTS_API_KEY",
                "getaddrinfo EAI_AGAIN res-db"):
        assert _repair_for(why) is None, why


def test_no_fix_is_chosen_where_fixing_the_app_is_not_allowed():
    failure = _preview_failure(next_missing_build())
    signature, _ = sr.cause_signature("preview", failure)
    assert sr.known_start_repair("preview", failure, allowed=(sr.RETRY, sr.ASK_PERSON),
                                 last={}, signature=signature) is None


def test_the_kept_answer_passes_the_shape_based_net_too():
    """answered_text runs redact_secrets AND the net everything a model is shown passes
    (deploy_repair._scrub / agent_baseline.redact_for_agent)."""
    from boss_engine.services.agent_baseline import redact_for_agent

    said = "token ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8" + " and password=hunter2hunter2"
    kept = ad.answered_text(said)
    assert kept == redact_for_agent(kept)
    assert "ghp_A1b2" not in kept and "hunter2hunter2" not in kept


class _Garbage:
    """A model that never answers with the JSON object, through either decision path."""

    def __init__(self):
        self.calls = 0

    def create_text_response(self, prompt, system_prompt=None):
        self.calls += 1
        return UNUSABLE + " " + "x" * 9000

    def create_chat_completion(self, messages, tools=None, **_k):
        self.calls += 1
        return {"role": "assistant", "content": UNUSABLE + " " + "x" * 9000}, {"model": "stub"}


def test_the_decision_keeps_the_refused_answer_capped_on_both_paths(monkeypatch):
    candidates = [ad.Candidate("fix_app", "repair the app"), ad.Candidate("ask_person", "ask")]
    model = _Garbage()
    got = ad.decide(None, object(), "p", situation="a preview failed", message="decide",
                    candidates=candidates, check=lambda answer, corpus: "", adapter=model,
                    min_confidence=0.0)
    assert got.status == ad.NO_MODEL and got.refused
    assert got.answered.startswith("I would repair it") and SECRET not in got.answered
    assert len(got.answered) <= ad.ANSWERED_CAP + 10
    assert got.to_dict()["answered"] == got.answered
    for kernel in ("1", "0"):
        monkeypatch.setenv("BOSS_KERNEL_DECISIONS", kernel)
        read = ad.ReadPhase(tools=[], run=None, max_turns=3, max_usd_micros=100_000,
                            result_chars=2000, reserve_format_retry=True)
        got = ad.decide(None, object(), "p", situation="a preview failed", message="decide",
                        candidates=candidates, check=lambda answer, corpus: "", adapter=_Garbage(),
                        min_confidence=0.0, read=read)
        assert got.status == ad.NO_MODEL, (kernel, got)
        assert got.answered.startswith("I would repair it"), (kernel, got.answered[:80])
        assert SECRET not in got.answered
