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
import subprocess
from pathlib import Path

import pytest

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


def _sh(cwd: Path, command: str) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", "-c", command], cwd=cwd, capture_output=True, text=True,
                          timeout=120)


def test_the_venv_is_ready_only_once_its_install_succeeded(tmp_path):
    """A .venv a failed pip install left behind is installed into again, never trusted."""
    (tmp_path / "requirements.txt").write_text("this is not a requirement\n")
    recipe = ps.start_recipe(tmp_path, ".venv/bin/python -c 'print(1)' || echo rescued")
    failed = _sh(tmp_path, recipe)
    # The failed install stops the start: the command's own `|| echo rescued` never hides it.
    assert failed.returncode != 0 and "rescued" not in failed.stdout, failed
    assert (tmp_path / ".venv" / "bin" / "python").exists()
    assert not (tmp_path / ".venv" / ps.VENV_READY_MARKER).exists()
    (tmp_path / "requirements.txt").write_text("")
    again = _sh(tmp_path, ps.start_recipe(tmp_path, ".venv/bin/python -c 'print(1)'"))
    assert again.returncode == 0 and again.stdout.strip() == "1", again
    assert (tmp_path / ".venv" / ps.VENV_READY_MARKER).exists()


@pytest.mark.parametrize("declared,expect_out,expect_code", [
    (".venv/bin/python -c 'import sys; sys.exit(3)' || echo rescued", "rescued", 0),
    (".venv/bin/python -c 'print(1)'; echo after", "1\nafter", 0),
    (".venv/bin/python -c 'import time; time.sleep(0.3)' & echo foreground; wait", "foreground", 0),
    (".venv/bin/python -c 'import sys; sys.exit(4)'", "", 4),
])
def test_the_command_keeps_its_own_operators(tmp_path, declared, expect_out, expect_code):
    (tmp_path / "requirements.txt").write_text("")
    recipe = ps.start_recipe(tmp_path, declared)
    assert recipe.endswith("{\n" + declared + "\n}"), recipe
    done = _sh(tmp_path, recipe)
    assert done.returncode == expect_code, done
    assert done.stdout.strip() == expect_out, done


def test_the_venv_gets_the_apps_requirements(tmp_path):
    _venv_app(tmp_path)
    command = ps.start_recipe(tmp_path, ".venv/bin/python server.py")
    assert "python3 -m venv .venv && .venv/bin/python -m pip install" in command
    assert "-r requirements.txt" in command
    assert command.endswith("{\n.venv/bin/python server.py\n}")


def test_a_venv_in_an_app_directory_installs_that_apps_requirements(tmp_path):
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "requirements.txt").write_text("")
    command = ps.start_recipe(tmp_path, "api/.venv/bin/python api/server.py")
    assert "python3 -m venv api/.venv" in command
    assert "-r api/requirements.txt" in command
    assert f"touch api/.venv/{ps.VENV_READY_MARKER}" in command


def test_a_command_that_makes_its_own_venv_is_left_alone(tmp_path):
    _venv_app(tmp_path)
    declared = "python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/python server.py"
    assert ps.start_recipe(tmp_path, declared) == declared


def test_a_next_production_start_is_built_first(tmp_path):
    _next_app(tmp_path, {"build": "next build", "start": "next start"})
    for declared in ("npm start", "npm run start", 'next start -p "$PORT"'):
        command = ps.start_recipe(tmp_path, declared)
        assert command == (f"{NPM_INSTALL_CMD} && {{ [ -f .next/BUILD_ID ] || npm run build; }} "
                           f"&& {{\n{declared}\n}}"), command


def test_a_next_app_with_no_build_script_is_built_with_next(tmp_path):
    _next_app(tmp_path, {"start": "next start"})
    assert "{ [ -f .next/BUILD_ID ] || npx next build; }" in ps.start_recipe(tmp_path, "npm start")


def test_a_next_command_or_start_script_that_builds_is_not_built_again(tmp_path):
    _next_app(tmp_path, {"build": "next build", "start": "next start", "dev": "next dev"})
    for declared in ("npm run build && npm start", "next build && next start", "npm run dev"):
        assert "BUILD_ID" not in ps.start_recipe(tmp_path, declared), declared
    _next_app(tmp_path / "self", {"build": "next build", "start": "next build && next start"})
    assert "BUILD_ID" not in ps.start_recipe(tmp_path / "self", "npm start")


@pytest.mark.parametrize("lock,manager", [("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn")])
def test_the_apps_lockfile_names_its_package_manager(tmp_path, lock, manager):
    _next_app(tmp_path, {"build": "next build", "start": "next start"})
    (tmp_path / lock).write_text("")
    command = ps.start_recipe(tmp_path, f"{manager} start")
    assert f"NODE_ENV=development {manager} install" in command, command
    assert f"{manager} run build" in command and "npm run build" in command  # npm without it
    assert NPM_INSTALL_CMD in command


@pytest.mark.parametrize("declared", ["cd web && npm start", "cd web; npm start",
                                      "cd 'web' && npm start", 'cd "web" && npm start',
                                      "cd ./web/ && npm start"])
def test_the_recipe_follows_a_leading_cd_into_the_app(tmp_path, declared):
    _next_app(tmp_path / "web", {"build": "next build", "start": "next start"})
    command = ps.start_recipe(tmp_path, declared)
    assert command.startswith(f"cd web && {NPM_INSTALL_CMD} && {{ [ -f .next/BUILD_ID ]"), command
    assert command.endswith("{\nnpm start\n}")


@pytest.mark.parametrize("declared", ["cd $(touch x) && npm start", "cd ../web && npm start",
                                      "cd 'we b' && npm start", "cd /web && npm start"])
def test_a_directory_that_is_not_a_plain_path_is_never_entered(tmp_path, declared):
    _next_app(tmp_path / "web", {"build": "next build", "start": "next start"})
    # Not entered: the root has no app to prepare, so the command is left exactly as written.
    assert ps.start_recipe(tmp_path, declared) == declared


def test_a_venv_path_that_is_not_plain_is_not_prepared(tmp_path):
    for declared in ("../.venv/bin/python app.py", "$(x)/.venv/bin/python app.py"):
        assert ps.start_recipe(tmp_path, declared) == declared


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
    assert "{ [ -f .next/BUILD_ID ] || npm run build; } && {\nnpm start\n}" in preview[2]


# --- A bare Python start gets its declared dependencies (2027-01-01) ---------------------------
# A FastAPI app declared `python3 -m app.main` beside requirements.txt AND a stub package.json
# (scripts only, "true"). The recipe ran `npm install` ("up to date") and installed nothing for
# Python; the preview died on `ModuleNotFoundError: No module named 'prometheus_client'`.

STUB_PACKAGE_JSON = {"name": "api", "private": True, "scripts": {
    "build": "true", "typecheck": "true", "lint": "true",
    "test": "pip install -q -r requirements.txt && pytest -q"}}


def _python_app(root: Path, *, stub_package_json: bool) -> None:
    (root / "app").mkdir(parents=True, exist_ok=True)
    (root / "app" / "__init__.py").write_text("")
    (root / "app" / "main.py").write_text("import sys\nprint(sys.prefix)\n")
    (root / "requirements.txt").write_text("")
    if stub_package_json:
        (root / "package.json").write_text(json.dumps(STUB_PACKAGE_JSON))


@pytest.mark.parametrize("stub_package_json", [True, False])
def test_a_bare_python_start_installs_the_requirements_beside_it(tmp_path, stub_package_json):
    _python_app(tmp_path, stub_package_json=stub_package_json)
    recipe = ps.start_recipe(tmp_path, "python3 -m app.main")
    assert "python3 -m venv --system-site-packages .venv" in recipe, recipe
    assert "-r requirements.txt" in recipe and f"touch .venv/{ps.VENV_READY_MARKER}" in recipe
    # A stub package.json with nothing to install is not what this app needs prepared.
    assert NPM_INSTALL_CMD not in recipe
    assert recipe.endswith("{\npython3 -m app.main\n}")
    done = _sh(tmp_path, recipe)
    # The command's python3 is the venv's: its dependencies are the ones that import.
    assert done.returncode == 0, done
    assert Path(done.stdout.strip()).resolve() == (tmp_path / ".venv").resolve(), done
    assert (tmp_path / ".venv" / ps.VENV_READY_MARKER).exists()


@pytest.mark.parametrize("declared", ["uvicorn app.main:app --port $PORT",
                                      "exec gunicorn app.main:app", "python app/main.py",
                                      "cd api && python3 -m app.main"])
def test_every_python_launcher_gets_the_dependencies(tmp_path, declared):
    _python_app(tmp_path, stub_package_json=True)
    _python_app(tmp_path / "api", stub_package_json=False)
    assert "-r requirements.txt" in ps.start_recipe(tmp_path, declared), declared


def test_a_node_app_with_dependencies_is_still_installed(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps(
        {"scripts": {"start": "node server.js"}, "dependencies": {"express": "4.19.2"}}))
    (tmp_path / "requirements.txt").write_text("")       # a Python tool beside it
    recipe = ps.start_recipe(tmp_path, "npm start")
    assert recipe.startswith(NPM_INSTALL_CMD) and "venv" not in recipe, recipe


def test_python_with_nothing_declared_or_its_own_install_is_left_alone(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")
    assert ps.start_recipe(tmp_path, "python3 server.py") == "python3 server.py"
    (tmp_path / "requirements.txt").write_text("")
    own = "pip install -r requirements.txt && python3 server.py"
    assert ps.start_recipe(tmp_path, own) == own


def test_a_declared_py_entry_gets_the_same_dependencies(tmp_path):
    """boss.preview.app = py:app/main.py goes through the same preparation as a declared command."""
    _python_app(tmp_path, stub_package_json=True)
    command = ps.command_for_entry(tmp_path, "py", "app/main.py")
    assert command[:2] == ["sh", "-lc"] and "-r requirements.txt" in command[2], command
    done = _sh(tmp_path, command[2])
    assert done.returncode == 0, done
    assert Path(done.stdout.strip()).resolve() == (tmp_path / ".venv").resolve(), done
