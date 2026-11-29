import json
import subprocess
import sys
from pathlib import Path

from scripts.install.mcp_sync import summarize

SCRIPT = Path(__file__).resolve().parents[1] / "install/mcp_sync.py"


def test_claude_inventory_ignores_commands_and_secret_values(tmp_path):
    path = tmp_path / ".mcp.json"
    path.write_text(json.dumps({"mcpServers": {
        "tracker": {"type":"http","url":"https://jira.example/mcp","headers":{"Authorization":"Bearer private-value"}},
        "local": {"command": "should-never-run", "env":{"TOKEN":"private-value"}},
        "sse": {"type":"sse","url":"https://wiki.example/events"},
        "opaque": {"type":"http","url":"https://wiki.example/private-value"},
    }}))
    result = subprocess.check_output([sys.executable, SCRIPT, "claude", "--project","p","--config",path], text=True)
    assert "private-value" not in result and "should-never-run" not in result
    rows = json.loads(result)["entries"]
    assert [(r["name"],r["kind"]) for r in rows] == [
        ("tracker","https"), ("local","stdio"), ("sse","unsupported"), ("opaque","unsupported")]
    assert rows[0]["auth"] == "bearer"


def test_codex_uses_effective_transport_and_respects_disabled_flag():
    assert summarize("local", {"enabled": False, "transport":{"type":"stdio"}})["kind"] == "disabled"
    assert summarize("wiki", {"transport":{"type":"streamable_http", "url":"https://wiki.example/mcp",
        "bearer_token_env_var":"PERSONAL_TOKEN"}})["auth"] == "bearer"


def test_host_runtime_metadata_is_explicit_and_never_enables_disabled_sources(tmp_path):
    from scripts.install.mcp_sync import apply_runtimes
    rows = [{"name": "wiki", "kind": "stdio"}, {"name": "off", "kind": "disabled"}]
    profile = {"url": "https://host.example:8789/mcp", "read_tools": ["search"]}
    path = tmp_path / "runtimes.json"
    path.write_text(json.dumps({"wiki": profile, "off": profile}))
    apply_runtimes(rows, path)
    assert rows[0] == {"name":"wiki","kind":"stdio","url":profile["url"],"runtime_tools":["search"],"auth":"oauth"}
    assert rows[1] == {"name":"off","kind":"disabled"}
