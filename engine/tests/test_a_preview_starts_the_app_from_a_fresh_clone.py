"""A preview starts a built app from a fresh clone the way the build's app-start proof did.

Enterprise validation, ENT-CONC-01: three builds passed their app-start proof, then two of their
previews failed. CSV Quality Desk declared `.venv/bin/python app.py` and the preview died on a
missing `.venv/bin/python`; Recipe Box ran `next start` and died on a missing Next.js production
build. The proof ran in a copy of the build's workspace, where the agent's `.venv` and `.next`
already existed; the preview cloned the branch, where git keeps neither. Both now start the
command through one recipe (preview_service.start_recipe) that prepares what is missing.
"""
from __future__ import annotations

import json
from pathlib import Path

from boss_engine.services import preview_service as ps
from boss_engine.services.verification_target import NPM_INSTALL_CMD

SERVER = '''\
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"<html><body>CSV Quality Desk</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("0.0.0.0", int(os.environ["PORT"])), Handler).serve_forever()
'''


def _venv_app(root: Path, *, declared: str = ".venv/bin/python server.py") -> list[str]:
    """A fresh clone of a Python app that declared its venv interpreter: no .venv in it."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "server.py").write_text(SERVER)
    (root / "requirements.txt").write_text("")
    (root / "boss.preview.command").write_text(declared + "\n")
    return ["server.py", "requirements.txt", "boss.preview.command"]


def _next_app(root: Path, scripts: dict) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "package.json").write_text(json.dumps({
        "scripts": scripts, "dependencies": {"next": "14.2.5", "react": "18.3.1"}}))


def test_a_declared_venv_app_starts_from_a_clone_that_has_no_venv(tmp_path):
    files = _venv_app(tmp_path / "csv")
    assert not (tmp_path / "csv" / ".venv").exists()
    record = ps.prove_app_serves(tmp_path / "csv", files, timeout=60)
    assert record["ok"] and record["proven"], record
    assert "python3 -m venv .venv" in record["command"]


def test_the_venv_step_is_skipped_when_the_interpreter_is_there():
    command = ps.start_recipe(Path("/nonexistent"), ".venv/bin/python app.py")
    assert command.startswith("{ [ -x .venv/bin/python ] || { python3 -m venv .venv; }; } && ")
    assert command.endswith(".venv/bin/python app.py")


def test_the_venv_gets_the_apps_requirements(tmp_path):
    _venv_app(tmp_path)
    command = ps.start_recipe(tmp_path, ".venv/bin/python server.py")
    assert "python3 -m venv .venv && .venv/bin/python -m pip install" in command
    assert "-r requirements.txt" in command


def test_a_command_that_makes_its_own_venv_is_left_alone(tmp_path):
    _venv_app(tmp_path)
    declared = "python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/python server.py"
    assert ps.start_recipe(tmp_path, declared) == declared


def test_a_next_production_start_is_built_first(tmp_path):
    _next_app(tmp_path, {"build": "next build", "start": "next start"})
    for declared in ("npm start", "npm run start", 'next start -p "$PORT"'):
        command = ps.start_recipe(tmp_path, declared)
        assert command == (f"{NPM_INSTALL_CMD} && {{ [ -f .next/BUILD_ID ] || npm run build; }} "
                           f"&& {declared}"), command


def test_a_next_app_with_no_build_script_is_built_with_next(tmp_path):
    _next_app(tmp_path, {"start": "next start"})
    assert "{ [ -f .next/BUILD_ID ] || npx next build; }" in ps.start_recipe(tmp_path, "npm start")


def test_a_next_command_that_builds_or_runs_the_dev_server_is_not_built_again(tmp_path):
    _next_app(tmp_path, {"build": "next build", "start": "next start", "dev": "next dev"})
    for declared in ("npm run build && npm start", "next build && next start", "npm run dev"):
        assert "BUILD_ID" not in ps.start_recipe(tmp_path, declared), declared


def test_the_recipe_follows_a_leading_cd_into_the_app(tmp_path):
    _next_app(tmp_path / "web", {"build": "next build", "start": "next start"})
    command = ps.start_recipe(tmp_path, "cd web && npm start")
    assert command.startswith(f"cd web && {NPM_INSTALL_CMD} && {{ [ -f .next/BUILD_ID ]")


def test_a_procfile_web_command_is_prepared_the_same_way(tmp_path):
    (tmp_path / "server.py").write_text(SERVER)
    (tmp_path / "requirements.txt").write_text("")
    (tmp_path / "Procfile").write_text("web: .venv/bin/python server.py\n")
    command = ps._detect_command_in(tmp_path)
    assert command is not None and "python3 -m venv .venv" in command[2], command


def test_the_preview_and_the_proof_start_the_same_command(tmp_path):
    """One recipe: what the proof started is what the preview starts, declared or nested."""
    files = _venv_app(tmp_path / "flat")
    assert ps.local_preview_command(tmp_path / "flat", files) == \
        ps.how_app_runs(tmp_path / "flat", files).command
    _next_app(tmp_path / "repo" / "web", {"build": "next build", "start": "next start"})
    (tmp_path / "repo" / "web" / "boss.preview.command").write_text("npm start\n")
    nested = ["web/package.json", "web/boss.preview.command"]
    preview = ps.local_preview_command(tmp_path / "repo", nested)
    assert preview == ps.how_app_runs(tmp_path / "repo", nested).command
    assert "{ [ -f .next/BUILD_ID ] || npm run build; } && npm start" in preview[2]
