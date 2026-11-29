"""Inspect MCP connection portability without executing commands or importing secrets."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tomllib
from typing import Any


def inspect_server(config: dict[str, Any]) -> dict[str, Any]:
    args = config.get("args", [])
    if not isinstance(args, list):
        args = []
    flags = {arg.split("=", 1)[0] for arg in args if isinstance(arg, str)}
    env = config.get("env", {})
    if not isinstance(env, dict):
        env = {}
    # Any adapter's "reuse my browser session" switch, not one product's flag names.
    browser = any(flag.endswith("-web-session") for flag in flags if isinstance(flag, str))
    browser = browser or any(
        str(key).upper().endswith("_USE_WEB_SESSION") and str(value).lower() in {"true", "1", "yes"}
        for key, value in env.items()
    )
    explicit_credential = any(
        marker in str(key).upper()
        for key in env
        for marker in ("TOKEN", "PASSWORD", "SECRET", "COOKIE", "API_KEY")
    )
    file_config = "--env-file" in flags
    transport = "http" if config.get("url") else "stdio" if config.get("command") else "unknown"
    blockers = []
    if browser:
        blockers.append("interactive_host_session_required")
    if explicit_credential:
        blockers.append("personal_credential_must_be_connected_separately")
    if file_config:
        blockers.append("external_environment_file_not_inspected")
    if transport == "stdio":
        blockers.append("container_launch_recipe_required")
    elif transport == "http":
        blockers.append("server_authorization_and_network_access_unverified")
    else:
        blockers.append("missing_transport")
    return {
        "transport": transport,
        "enabled": config.get("enabled", True) is not False,
        "browser_session_requested": browser,
        "credential_environment_present": explicit_credential,
        "external_environment_file_present": file_config,
        "oauth_verified": False,
        "end_to_end_verified": False,
        "blockers": blockers,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--server", action="append", required=True)
    options = parser.parse_args()
    try:
        with options.config.open("rb") as source:
            servers = tomllib.load(source).get("mcp_servers", {})
        if not isinstance(servers, dict):
            raise ValueError
        selected = [servers[name] for name in options.server]
        if not all(isinstance(server, dict) for server in selected):
            raise ValueError
    except (OSError, ValueError, KeyError):
        print(json.dumps({"error": "Cannot read the selected MCP configuration."}))
        return 2
    print(json.dumps({"connections": [inspect_server(server) for server in selected]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
