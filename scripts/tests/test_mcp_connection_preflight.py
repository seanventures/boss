from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

SCRIPT = Path(__file__).resolve().parents[1] / "mcp_connection_preflight.py"
spec = importlib.util.spec_from_file_location("mcp_connection_preflight", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_browser_stdio_is_not_mistaken_for_remote_oauth():
    result = module.inspect_server({"command": "uvx", "args": [
        "mcp-atlassian", "--confluence-use-web-session"]})
    assert result["transport"] == "stdio"
    assert result["browser_session_requested"]
    assert not result["oauth_verified"]
    assert "interactive_host_session_required" in result["blockers"]


def test_inspection_never_serializes_configuration_values():
    result = module.inspect_server({
        "command": "private-command", "args": ["--env-file=/private/credential-file"],
        "env": {"JIRA_PERSONAL_TOKEN": "sensitive-example-value"},
        "url": "https://user:password@internal.example/mcp?token=private",
        "http_headers": {"Authorization": "Bearer private"},
    })
    encoded = json.dumps(result)
    for value in ("sensitive-example-value", "internal.example", "private", "password"):
        assert value not in encoded
    assert result["external_environment_file_present"]
    assert result["credential_environment_present"]
    assert not result["end_to_end_verified"]


def test_external_env_file_is_not_read_or_command_executed(tmp_path):
    marker = tmp_path / "must-not-exist"
    config = tmp_path / "config.toml"
    config.write_text('[mcp_servers.example]\ncommand = "touch"\n'
                      f'args = ["{marker}", "--env-file", "/not-readable"]\n')
    run = subprocess.run([sys.executable, str(SCRIPT), str(config), "--server", "example"],
                         capture_output=True, text=True)
    assert run.returncode == 0
    assert not marker.exists()
    assert json.loads(run.stdout)["connections"][0]["external_environment_file_present"]


def test_parse_errors_do_not_echo_private_configuration(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('secret = "sensitive-example-value"\nnot valid toml')
    run = subprocess.run([sys.executable, str(SCRIPT), str(config), "--server", "example"],
                         capture_output=True, text=True)
    assert run.returncode == 2
    assert "sensitive-example-value" not in run.stdout + run.stderr


def test_remote_and_disabled_connections_are_not_claimed_working():
    result = module.inspect_server({"url": "https://mcp.example.test", "enabled": False})
    assert result["transport"] == "http"
    assert not result["enabled"]
    assert not result["end_to_end_verified"]


def test_browser_environment_setting_is_detected():
    result = module.inspect_server({"command": "adapter", "env": {
        "JIRA_USE_WEB_SESSION": "true"}})
    assert result["browser_session_requested"]


def test_any_adapters_browser_session_switch_is_detected():
    # Not one product's flag names: any adapter's web-session switch needs a host session.
    assert module.inspect_server({"command": "adapter", "args": ["--wiki-use-web-session"]})["browser_session_requested"]
    assert module.inspect_server({"command": "adapter", "env": {"TRACKER_USE_WEB_SESSION": "1"}})["browser_session_requested"]
    assert not module.inspect_server({"command": "adapter", "env": {"TRACKER_USE_WEB_SESSION": "false"}})["browser_session_requested"]
