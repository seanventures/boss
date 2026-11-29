"""`boss runs` speaks the API's JSON, previews before it acts and never guesses a confirmation
(BOSSAPP-1519).

Against a stand-in BOSS that records every request: list pages through the cursor with --all,
cancel/purge preview first and send back the preview's `selection`, a changed selection is
exit 3 with nothing done, no terminal and no --yes is exit 2, and the token travels in the
Authorization header only — read from stdin, never an argument.
"""
from __future__ import annotations

import importlib.util
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

REPO = Path(__file__).resolve().parents[2]
TOKEN = "boss_pat_test_only_not_a_real_token"


def _cli():
    spec = importlib.util.spec_from_file_location("boss_runs", REPO / "scripts/install/boss_runs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def boss():
    seen: list[dict] = []
    answers: dict[str, object] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _answer(self, method):
            url = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            seen.append({"method": method, "path": url.path, "query": parse_qs(url.query),
                         "body": body, "auth": self.headers.get("Authorization")})
            key = f"{method} {url.path}"
            reply = answers.get(key)
            if callable(reply):
                reply = reply(parse_qs(url.query), body)
            code, payload = reply if isinstance(reply, tuple) else (404, {"detail": "no"})
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._answer("GET")

        def do_POST(self):
            self._answer("POST")

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield {"url": f"http://127.0.0.1:{server.server_port}", "seen": seen, "answers": answers}
    server.shutdown()


def _main(boss, argv, monkeypatch, capsys):
    monkeypatch.setenv("BOSS_RUNS_API", boss["url"])
    monkeypatch.setenv("BOSS_RUNS_PROJECT", "proj")
    code = _cli().main(argv, stdin=io.StringIO(TOKEN + "\n"))
    return code, capsys.readouterr()


def _run(i, **extra):
    return {"id": f"wfr_{i}", "project_id": "proj", "status": "running", "workflow_key": "wf",
            "workflow_name": "WF", "title": f"run {i}", "tags": {"batch": "b1"}, **extra}


def test_list_pages_through_the_cursor_and_prints_the_apis_json(boss, monkeypatch, capsys):
    def page(query, _body):
        if query.get("cursor") == ["c2"]:
            return 200, {"project_id": "proj", "total": 3, "runs": [_run(3)], "next_cursor": None}
        return 200, {"project_id": "proj", "total": 3, "runs": [_run(1), _run(2)],
                     "next_cursor": "c2"}
    boss["answers"]["GET /v1/delivery-workflows/runs/search"] = page
    code, out = _main(boss, ["list", "--tag", "batch=b1", "--status", "running,failed",
                             "--all", "--json"], monkeypatch, capsys)
    assert code == 0
    body = json.loads(out.out)
    assert [r["id"] for r in body["runs"]] == ["wfr_1", "wfr_2", "wfr_3"]
    assert body["total"] == 3 and body["next_cursor"] is None
    first = boss["seen"][0]
    assert first["query"]["tag"] == ["batch=b1"]
    assert first["query"]["status"] == ["running", "failed"]
    assert first["query"]["project_id"] == ["proj"]
    assert all(r["auth"] == f"Bearer {TOKEN}" for r in boss["seen"])
    assert TOKEN not in out.out and TOKEN not in out.err


def _preview(count, **extra):
    return 200, {"action": "cancel", "matched": count, "count": count, "remaining": 0,
                 "run_ids": [f"wfr_{i}" for i in range(count)], "refused": [],
                 "selection": f"sel{count}", **extra}


def test_cancel_previews_then_acts_for_the_count_shown(boss, monkeypatch, capsys):
    boss["answers"]["POST /v1/delivery-workflows/runs/bulk/preview"] = _preview(20)
    boss["answers"]["POST /v1/delivery-workflows/runs/bulk/cancel"] = (
        200, {"action": "cancel", "cancelled": [f"wfr_{i}" for i in range(20)], "count": 20,
              "refused": [], "remaining": 0})
    code, out = _main(boss, ["cancel", "--tag", "batch=b1", "--yes", "--reason", "tidy",
                             "--json"], monkeypatch, capsys)
    assert code == 0
    preview, act = boss["seen"]
    assert preview["body"]["action"] == "cancel" and preview["body"]["tag"] == ["batch=b1"]
    assert act["path"].endswith("/bulk/cancel")
    assert act["body"]["selection"] == "sel20" and act["body"]["reason"] == "tidy"
    doc = json.loads(out.out)
    assert doc["preview"]["count"] == 20 and doc["result"]["count"] == 20


def test_without_a_terminal_or_yes_nothing_is_done(boss, monkeypatch, capsys):
    boss["answers"]["POST /v1/delivery-workflows/runs/bulk/preview"] = _preview(3)
    cli = _cli()
    monkeypatch.setattr(cli, "_confirm", lambda question: None)
    monkeypatch.setenv("BOSS_RUNS_API", boss["url"])
    monkeypatch.setenv("BOSS_RUNS_PROJECT", "proj")
    code = cli.main(["purge", "--tag", "batch=b1", "--reason", "tidy"],
                    stdin=io.StringIO(TOKEN + "\n"))
    assert code == cli.EXIT_CONFIRM
    assert [r["path"] for r in boss["seen"]] == ["/v1/delivery-workflows/runs/bulk/preview"]


def test_a_changed_selection_is_its_own_exit_and_does_nothing(boss, monkeypatch, capsys):
    boss["answers"]["POST /v1/delivery-workflows/runs/bulk/preview"] = _preview(10)
    boss["answers"]["POST /v1/delivery-workflows/runs/bulk/purge"] = (
        409, {"error": "selection_changed", "detail": "The selection changed",
              "preview": {"count": 9}})
    code, out = _main(boss, ["purge", "--tag", "batch=b1", "--reason", "tidy", "--yes",
                             "--json"], monkeypatch, capsys)
    assert code == 3
    assert json.loads(out.out)["preview"] == {"count": 9}


def test_dry_run_only_previews(boss, monkeypatch, capsys):
    boss["answers"]["POST /v1/delivery-workflows/runs/bulk/preview"] = _preview(4)
    code, out = _main(boss, ["cancel", "--status", "failed", "--dry-run"], monkeypatch, capsys)
    assert code == 0 and len(boss["seen"]) == 1
    assert "4 run(s) match" in out.out


def test_purge_needs_a_reason(boss, monkeypatch, capsys):
    with pytest.raises(SystemExit):
        _main(boss, ["purge", "--tag", "batch=b1"], monkeypatch, capsys)
    assert boss["seen"] == []


def test_follow_prints_each_change_until_the_run_is_over(boss, monkeypatch, capsys):
    states = iter([("running", "running"), ("running", "succeeded"), ("completed", "succeeded")])

    def run(_query, _body):
        run_status, step_status = next(states)
        return 200, {"id": "wfr_1", "status": run_status,
                     "steps": [{"step_id": "say", "iteration": 0, "status": step_status}]}
    boss["answers"]["GET /v1/workflow-runs/wfr_1"] = run
    cli = _cli()
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    monkeypatch.setenv("BOSS_RUNS_API", boss["url"])
    monkeypatch.setenv("BOSS_RUNS_PROJECT", "proj")
    code = cli.main(["follow", "wfr_1", "--json"], stdin=io.StringIO(TOKEN + "\n"))
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert code == 0
    assert lines == [{"step_id": "say", "status": "running"}, {"run": "wfr_1", "status": "running"},
                     {"step_id": "say", "status": "succeeded"},
                     {"run": "wfr_1", "status": "completed"}]
