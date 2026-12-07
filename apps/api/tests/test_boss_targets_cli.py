"""`boss targets` lists and adds deploy targets through the console's own routes.

Against a stand-in BOSS that records every request: `add config` POSTs the config target to
/v1/projects/{project}/config-targets with the token in the Authorization header only (read from
stdin, never an argument); a refusal prints the API's headline and next step and exits 1; a
relative --dir is refused before any request. No database.
"""
from __future__ import annotations

import importlib.util
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
TOKEN = "boss_pat_test_only_not_a_real_token"


def _cli():
    spec = importlib.util.spec_from_file_location(
        "boss_targets", REPO / "scripts/install/boss_targets.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def boss(monkeypatch):
    seen: list[dict] = []
    answers: dict[str, tuple[int, object]] = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _answer(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            seen.append({"method": self.command, "path": self.path, "body": body,
                         "auth": self.headers.get("Authorization")})
            code, out = answers.get(self.path.split("?")[0], (404, {"detail": "no"}))
            data = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _answer

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("BOSS_RUNS_API", f"http://127.0.0.1:{server.server_port}")
    yield seen, answers
    server.shutdown()


def test_add_config_posts_the_target_with_the_token_in_the_header(boss, capsys):
    seen, answers = boss
    answers["/v1/projects/prj_1/config-targets"] = (
        201, {"ok": True, "target_id": "deptgt_x", "resumed": ["step:wfs_1"]})
    code = _cli().main(["add", "config", "--project", "prj_1", "--app", "Northgate Gateway",
                        "--env", "production", "--dir", "/srv/gw/tenants",
                        "--health-url", "http://gw/readyz", "--reload-command", "make reload"],
                       stdin=io.StringIO(TOKEN + "\n"))
    assert code == 0
    assert seen[0]["method"] == "POST" and seen[0]["auth"] == f"Bearer {TOKEN}"
    assert seen[0]["body"] == {"app_name": "Northgate Gateway", "environment": "production",
                               "directory": "/srv/gw/tenants", "health_url": "http://gw/readyz",
                               "reload_command": "make reload"}
    out = capsys.readouterr().out
    assert "deptgt_x" in out and "Resumed 1" in out and TOKEN not in out


def test_a_refusal_prints_the_headline_and_next_step(boss, capsys):
    seen, answers = boss
    answers["/v1/projects/prj_1/config-targets"] = (
        422, {"detail": {"headline": "That directory is outside the allowed roots.",
                         "action": "Set BOSS_CONFIG_DEPLOY_ROOTS.",
                         "message": "That directory is outside the allowed roots. "
                                    "Set BOSS_CONFIG_DEPLOY_ROOTS."}})
    code = _cli().main(["add", "config", "--project", "prj_1", "--app", "A", "--env", "staging",
                        "--dir", "/etc/x", "--health-url", "http://a/readyz"],
                       stdin=io.StringIO(TOKEN + "\n"))
    assert code == 1
    err = capsys.readouterr().err
    assert "outside the allowed roots" in err and "BOSS_CONFIG_DEPLOY_ROOTS" in err


def test_a_relative_dir_is_refused_before_any_request(boss):
    seen, _ = boss
    code = _cli().main(["add", "config", "--project", "prj_1", "--app", "A", "--env", "staging",
                        "--dir", "tenants", "--health-url", "http://a/readyz"],
                       stdin=io.StringIO(TOKEN + "\n"))
    assert code == 1 and seen == []


def test_list_reads_the_projects_targets(boss, capsys):
    seen, answers = boss
    answers["/v1/deployment-targets"] = (200, {"items": [
        {"id": "deptgt_s", "app_name": "Gw", "environment": "staging",
         "target_kind": "config_dir", "status": "active"},
        {"id": "deptgt_r", "app_name": "Old", "environment": "staging",
         "target_kind": "config_dir", "status": "retired"}]})
    assert _cli().main(["list", "--project", "prj_1"], stdin=io.StringIO(TOKEN + "\n")) == 0
    assert "project_id=prj_1" in seen[0]["path"]
    out = capsys.readouterr().out
    assert "deptgt_s" in out and "deptgt_r" not in out


# ── BOSSAPP-1593: the CLI needed a host id the console never showed ──────────────────────────

HOSTS = {"hosts": [
    {"id": "dh_stg", "name": "gw-staging", "address": "192.0.2.10", "status": "verified"},
    {"id": "dh_prd", "name": "gw-prod", "address": "192.0.2.20", "status": "verified"},
    {"id": "dh_dup1", "name": "edge", "address": "192.0.2.30", "status": "verified"},
    {"id": "dh_dup2", "name": "edge", "address": "192.0.2.31", "status": "verified"}]}


def test_hosts_lists_every_machine_with_its_host_id(boss, capsys):
    seen, answers = boss
    answers["/v1/deployment-hosts"] = (200, HOSTS)
    assert _cli().main(["hosts", "--project", "prj_1"], stdin=io.StringIO(TOKEN + "\n")) == 0
    assert seen[0]["path"].startswith("/v1/deployment-hosts?") and "project_id=prj_1" in seen[0]["path"]
    out = capsys.readouterr().out
    assert "dh_stg\tgw-staging\t192.0.2.10" in out and "dh_prd" in out


@pytest.mark.parametrize("given,host_id", [("gw-staging", "dh_stg"), ("192.0.2.20", "dh_prd"),
                                           ("dh_any", "dh_any")])
def test_add_config_takes_a_host_by_id_name_or_address(boss, given, host_id):
    seen, answers = boss
    answers["/v1/deployment-hosts"] = (200, HOSTS)
    answers["/v1/projects/prj_1/config-targets"] = (201, {"ok": True, "target_id": "deptgt_x"})
    code = _cli().main(["add", "config", "--project", "prj_1", "--app", "Gw", "--env", "staging",
                        "--dir", "/srv/gw/staging", "--health-url", "https://192.0.2.10/readyz",
                        "--reload-url", "https://192.0.2.10/-/reload", "--host", given],
                       stdin=io.StringIO(TOKEN + "\n"))
    assert code == 0
    post = [s for s in seen if s["method"] == "POST"][0]
    assert post["body"]["host_id"] == host_id
    assert post["body"]["reload_url"] == "https://192.0.2.10/-/reload"


def test_an_unknown_or_ambiguous_host_is_refused_before_the_target_is_posted(boss, capsys):
    seen, answers = boss
    answers["/v1/deployment-hosts"] = (200, HOSTS)
    for given, words in (("nowhere", "boss targets hosts"), ("edge", "dh_dup1, dh_dup2")):
        code = _cli().main(["add", "config", "--project", "prj_1", "--app", "Gw", "--env",
                            "staging", "--dir", "/srv/gw/s", "--health-url", "https://h/readyz",
                            "--host", given], stdin=io.StringIO(TOKEN + "\n"))
        assert code == 1 and words in capsys.readouterr().err
    assert not [s for s in seen if s["method"] == "POST"]
