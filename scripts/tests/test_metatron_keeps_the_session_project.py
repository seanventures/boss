"""A Metatron session keeps its project on every command (2026-12-05, laptop).

One-off commands (`--exec`) are separate processes. The project chosen with `/project` lived
only in the process that ran it, so the next command fell back to the launch default
(`boss metatron` fills BOSS_PROJECT_ID with the install's default, boss-dogfood) and a press
offered while working in Northgate created a production target in boss-dogfood. These tests
drive `main()` as the one-off commands did, against a fake API, with a temp state file."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any
from urllib.error import URLError

import pytest

ROOT = Path(__file__).resolve().parents[2]
SECRET = "sk-test-never-print-this-key"


def _load():
    spec = importlib.util.spec_from_file_location("metatron_tui", ROOT / "scripts" / "metatron_tui.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tui = _load()


class _Response:
    def __init__(self, payload: Any):
        self.status = 200
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class FakeApi:
    """Answers each request from a route table and records what was sent."""

    def __init__(self, routes: dict[tuple[str, str], Any]):
        self.routes = routes
        self.calls: list[dict[str, Any]] = []

    def __call__(self, request, timeout=None):
        body = json.loads(request.data.decode("utf-8")) if request.data else None
        path = request.full_url.split("://", 1)[1].split("/", 1)[1]
        route = "/" + path.split("?", 1)[0]
        self.calls.append({"method": request.get_method(), "path": "/" + path, "body": body})
        key = (request.get_method(), route)
        if key not in self.routes:
            raise URLError(f"no fake route for {key}")
        answer = self.routes[key]
        return _Response(answer(body, "/" + path) if callable(answer) else answer)

    def sent(self, method: str, route: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["method"] == method and c["path"].split("?")[0] == route]


OFFER = {"id": "act_1", "tool": "create_config_target", "label": "Add the production target",
         "args": {"app_name": "Northgate gateway config", "environment": "production"}}


def _thread_for(body, path):
    project = (body or {}).get("project_id")
    return {"thread_id": f"athr_{project}"}


def _messages(body, path):
    return {"proposed_actions": [OFFER], "next_steps": []}


def _turn(body, path):
    return {"thread_id": f"athr_{body['project_id']}", "reply": "Here is the plan.",
            "proposed_actions": [OFFER]}


@pytest.fixture
def api(monkeypatch, tmp_path):
    fake = FakeApi({
        ("POST", "/v1/metatron/session"): _turn,
        ("POST", "/v1/agent/threads/ensure"): _thread_for,
        ("GET", "/v1/agent/threads/athr_northgate-gateway/messages"): _messages,
        ("GET", "/v1/agent/threads/athr_boss-dogfood/messages"): _messages,
        ("POST", "/v1/engine/agent/action"): {"ok": True, "result": {"status": "created"}},
    })
    monkeypatch.setattr(tui, "urlopen", fake)
    monkeypatch.setenv("BOSS_API_URL", "https://boss-api.test")
    monkeypatch.setenv("BOSS_API_KEY", SECRET)
    monkeypatch.setenv("BOSS_METATRON_STATE", str(tmp_path / "metatron-session.json"))
    monkeypatch.setenv("BOSS_METATRON_PLAIN", "1")
    monkeypatch.delenv("BOSS_PROJECT_ID", raising=False)
    return fake


def test_a_second_command_in_the_session_still_targets_the_sessions_project(api, monkeypatch, capsys, tmp_path):
    # `boss metatron` launches every command with the install's default project in the env.
    monkeypatch.setenv("BOSS_PROJECT_ID", "boss-dogfood")

    assert tui.main(["--exec", "/project northgate-gateway"]) == 0
    assert tui.main(["--exec", "add the production config target"]) == 0
    assert tui.main(["--exec", "/pick 1"]) == 0

    turns = api.sent("POST", "/v1/metatron/session")
    assert [t["body"]["project_id"] for t in turns] == ["northgate-gateway"]
    presses = api.sent("POST", "/v1/engine/agent/action")
    assert len(presses) == 1
    assert presses[0]["body"]["project_id"] == "northgate-gateway"
    assert presses[0]["body"]["tool"] == "create_config_target"
    # Nothing at all went to the launch default.
    assert not [c for c in api.calls if "boss-dogfood" in json.dumps(c)]
    # The key is never written to the state file.
    assert SECRET not in (tmp_path / "metatron-session.json").read_text()
    # Saying so, rather than silently overriding the env.
    assert "continuing in project northgate-gateway" in capsys.readouterr().err


def test_project_flag_selects_and_later_commands_keep_it(api):
    assert tui.main(["--project", "northgate-gateway", "--exec", "hello"]) == 0
    assert tui.main(["--exec", "and again"]) == 0
    turns = api.sent("POST", "/v1/metatron/session")
    assert [t["body"]["project_id"] for t in turns] == ["northgate-gateway", "northgate-gateway"]


def test_a_write_with_no_known_project_asks_instead_of_using_a_default(api, capsys):
    # No BOSS_PROJECT_ID, nothing chosen in this session.
    assert tui.main(["--exec", "/pick 1"]) == 2
    assert tui.main(["--exec", "create a production target"]) == 2
    assert tui.main(["--exec", "/watch"]) == 2
    err = capsys.readouterr().err
    assert "no project is selected" in err and "/project ID" in err
    assert api.calls == []  # nothing was sent anywhere, least of all to boss-dogfood


def test_a_typed_operation_with_no_project_is_not_given_one(api):
    client = tui.MetatronClient(tui.Config("https://boss-api.test", SECRET, ""), urlopen=api)
    client._records = lambda: [{
        "operation_id": "create_target", "method": "POST", "path": "/v1/deployment-targets",
        "addressable": True, "limitation": "", "parameters": [
            {"name": "project_id", "in": "query", "required": True}],
        "request_body": {"required": True},
    }]
    result = client.dispatch(tui.Command(kind="op", message="create_target",
                                         body={"body": {"app_name": "x"}}))
    assert result.get("__command_error__") and "no project is selected" in result["message"]
    assert api.calls == []


def test_there_is_no_built_in_default_project():
    config = tui.load_config({"BOSS_API_URL": "https://boss-api.test", "BOSS_API_KEY": SECRET})
    assert config.project_id == ""
    assert SECRET not in tui.format_banner(config)
