"""Export portable MCP inventory from a workstation without launching its adapters."""
import argparse
import hashlib
import plistlib
import shutil
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import sys
from urllib.parse import urlsplit

NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}")
# Some providers embed credentials in paths. Export only conventional MCP paths.
PATHS = {"", "/", "/mcp", "/api/mcp", "/v1/mcp", "/mcp/v1"}


def endpoint(value):
    if not isinstance(value, str) or not value.isascii() or re.search(r"[\s\\$%?#]", value):
        return None
    try:
        u = urlsplit(value)
        if (u.scheme == "https" and u.hostname and not u.username and "@" not in u.netloc
                and u.path.rstrip("/") in PATHS and u.port != 0
                and re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]+)?", u.netloc)):
            return value
    except ValueError:
        pass
    return None


def summarize(name, spec):
    if not NAME.fullmatch(name) or not isinstance(spec, dict):
        raise ValueError("Invalid server name or definition.")
    transport = spec.get("transport", spec)
    if not isinstance(transport, dict):
        raise ValueError("Invalid transport.")
    kind = transport.get("type", "stdio" if "command" in transport else "")
    row = {"name": name, "kind": "unsupported"}
    if spec.get("enabled") is False or spec.get("disabled") is True:
        row["kind"] = "disabled"
    elif kind == "stdio":
        row["kind"] = "stdio"
    elif kind in {"http", "streamable_http", "streamable-http"}:
        url = endpoint(transport.get("url"))
        headers = {}
        for key in ("headers", "http_headers", "env_http_headers"):
            headers.update({k.lower(): v for k, v in (transport.get(key) or {}).items()})
        if url and not transport.get("headersHelper") and not (headers.keys() - {"authorization"}):
            auth = "bearer" if transport.get("bearer_token_env_var") else "oauth"
            if "authorization" in headers:
                if not str(headers["authorization"]).lower().startswith("bearer "):
                    return row
                auth = "bearer"
            row.update(kind="https", url=url, auth=auth)
    return row


# Only recognized launcher families appear in the shared inventory. Arguments,
# environment values and filesystem paths stay with the source client.
LAUNCHERS = {"uvx", "uv", "npx", "node", "node_repl", "python", "python3", "docker", "bash", "sh"}


def with_launcher(row, spec):
    transport = spec.get("transport", spec)
    launcher = Path(str(transport.get("command") or "")).name
    if launcher in LAUNCHERS:
        row["launcher"] = launcher
    return row


def apply_runtimes(rows, path):
    """Map stdio sources to explicitly provisioned, personal HTTPS MCP endpoints."""
    profiles = json.loads(path.read_text()) if path.is_file() else {}
    if not isinstance(profiles, dict):
        raise ValueError("Expected a map of connector names to runtimes.")
    for row in rows:
        descriptor = path.with_suffix("") / (row["name"] + ".json")
        profile = json.loads(descriptor.read_text()) if descriptor.is_file() else profiles.get(row["name"])
        if profile is None or row["kind"] != "stdio":
            continue
        url = endpoint(profile.get("url"))
        tools = profile.get("read_tools", [])
        if (not url or not isinstance(tools, list) or len(tools) > 256 or
                not all(isinstance(tool, str) and NAME.fullmatch(tool) for tool in tools)):
            raise ValueError("Invalid personal MCP runtime profile.")
        writes = profile.get("write_tools", [])
        if (not isinstance(writes, list) or len(writes) > 256
                or not all(isinstance(name, str) and NAME.fullmatch(name) for name in writes)
                or set(writes).intersection(tools)):
            raise ValueError("Invalid personal MCP write tool profile.")
        row.update(url=url, auth="oauth", runtime_tools=sorted(set(tools)))
        if writes:
            row["runtime_writes"] = sorted(set(writes))


def inventory(source, config):
    if source == "codex" and config is None:
        try:
            proc = subprocess.run(["codex", "mcp", "list", "--json"], capture_output=True, timeout=35)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError("Cannot list Codex MCP servers. Check the local Codex CLI.") from error
        if proc.returncode:
            raise ValueError("Codex MCP discovery failed.")
        return [with_launcher(summarize(item["name"], item), item) for item in json.loads(proc.stdout)]
    if source == "codex":
        import tomllib
        with config.open("rb") as f:
            servers = tomllib.load(f)["mcp_servers"]
    else:
        # For Claude, default to personal configuration. A project/managed file is explicit.
        file = config or Path.home() / ".claude.json"
        servers = json.loads(file.read_bytes()).get("mcpServers", {})
    return [with_launcher(summarize(name, spec), spec) for name, spec in servers.items()]


def link_snapshot(args, remove=False):
    """Schedule only this user's sanitized export. The job receives no BOSS credential."""
    if sys.platform != "darwin":
        raise ValueError("Use --watch with a user service on this operating system.")
    install = Path(os.environ["BOSS_INSTALL_DIR"]).resolve()
    digest = hashlib.sha256(f"{install}:{args.project}:{args.source}".encode()).hexdigest()[:16]
    label = "org.boss.mcp-inventory." + digest
    domain = "gui/" + str(os.getuid())
    directory = Path.home() / "Library/LaunchAgents"
    directory.mkdir(parents=True, exist_ok=True)
    plist = directory / (label + ".plist")
    if remove:
        if plist.exists():
            subprocess.run(["launchctl", "bootout", domain + "/" + label], capture_output=True)
            plist.unlink()
        (install / ".boss/mcp-inventory" / f"{args.project}--{args.source}.json").unlink(missing_ok=True)
        print("Unlinked the workstation snapshot. Existing BOSS registrations are preserved.")
        return
    export(args)
    cmd = [sys.executable, str(Path(__file__).resolve()), args.source, "--project", args.project, "--publish"]
    if args.config:
        cmd.extend(["--config", str(args.config.resolve())])
    for binding in args.bind:
        cmd.extend(["--bind", binding])
    provider = shutil.which("codex") if args.source == "codex" else None
    env = {"BOSS_INSTALL_DIR": str(install), "HOME": str(Path.home()),
           "PATH": (str(Path(provider).parent) + ":" if provider else "") + "/usr/bin:/bin"}
    if args.source == "codex" and os.environ.get("CODEX_HOME"):
        env["CODEX_HOME"] = os.environ["CODEX_HOME"]
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as f:
        try:
            plistlib.dump({"Label": label, "ProgramArguments": cmd, "EnvironmentVariables": env,
                           "StartInterval": 60, "ProcessType": "Background"}, f)
            f.flush()
            os.replace(f.name, plist)
        finally:
            Path(f.name).unlink(missing_ok=True)
    subprocess.run(["launchctl", "bootout", domain + "/" + label], capture_output=True)
    if subprocess.run(["launchctl", "bootstrap", domain, str(plist)], capture_output=True).returncode:
        raise ValueError("Snapshot saved. Could not enable the user LaunchAgent. Use --watch instead.")
    print("Workstation linked. Inventory refreshes every minute while you are logged in.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", choices=["codex", "claude", "other"])
    p.add_argument("--config", type=Path, help="Explicit Codex TOML or mcpServers JSON file")
    p.add_argument("--bind", action="append", default=[], metavar="SOURCE_NAME=BOSS_NAME",
                   help="Reuse an existing personal BOSS registration")
    p.add_argument("--project", required=True)
    p.add_argument("--apply", action="store_true", help="Publish inventory and register eligible servers")
    out = p.add_mutually_exclusive_group()
    out.add_argument("--publish", action="store_true", help="Publish a snapshot for the Sync MCP button")
    out.add_argument("--watch", action="store_true", help="Keep the snapshot current every 60 seconds")
    out.add_argument("--link", action="store_true", help="Link this workstation and refresh its inventory on macOS")
    out.add_argument("--unlink", action="store_true", help="Remove this project's macOS inventory publisher")
    args = p.parse_args()
    if not NAME.fullmatch(args.project):
        p.error("Invalid project.")
    if args.link or args.unlink:
        if args.apply:
            p.error("Choose one operation.")
        if sys.platform != "darwin":
            p.error("Use --watch with a user service on this operating system.")
        try:
            link_snapshot(args, args.unlink)
        except (ValueError, OSError, TypeError, KeyError, AttributeError):
            p.exit(2, "Cannot link the workstation publisher. Verify local discovery and the logged-in LaunchAgent domain, or use --watch.\n")
        return 0
    if args.apply and (args.publish or args.watch):
        p.error("Choose --apply, --publish or --watch.")
    while True:
        try:
            export(args)
        except (ValueError, OSError, KeyError, TypeError, AttributeError):
            print("Could not export MCP inventory. Check the client, file format, project and bindings.", file=sys.stderr)
            if not args.watch:
                return 2
        if not args.watch:
            return 0
        time.sleep(60)


def export(args):
    if args.source == "other" and not args.config:
        raise ValueError("Provide --config for this client.")
    rows = inventory(args.source, args.config)
    install = os.environ.get("BOSS_INSTALL_DIR")
    if install:
        apply_runtimes(rows, Path(install) / ".boss/mcp-runtimes" / f"{args.project}--{args.source}.json")
    indexed = {row["name"]: row for row in rows}
    for binding in args.bind:
        name, sep, target = binding.partition("=")
        if name not in indexed or not sep or not NAME.fullmatch(target):
            raise ValueError("Bind a listed source to an existing BOSS server name.")
        indexed[name]["bind"] = target
    if not NAME.fullmatch(args.project) or len(rows) > 256:
        raise ValueError("Invalid project or more than 256 servers.")
    snapshot = {"project_id": args.project, "source": args.source, "entries": rows}
    companion = Path(install) / ".boss/mcp-runtimes" / f"{args.project}--companion.json" if install else None
    if companion is not None and companion.is_file():
        published = json.loads(companion.read_text())
        url, owner = published.get("url"), published.get("owner")
        if isinstance(url, str) and re.fullmatch(r"https://(localhost|127\.0\.0\.1):[0-9]{1,5}/", url):
            snapshot["companion_url"] = url
        if isinstance(owner, str) and re.fullmatch(r"[^\s<>\"']{1,320}", owner):
            snapshot["owner"] = owner  # whose workstation this is (the companion's boss_user)
    data = json.dumps(snapshot, indent=2)
    if not (args.publish or args.watch or args.link):
        print(data)
        return
    write_snapshot(Path(os.environ["BOSS_INSTALL_DIR"]), args.project, args.source, data)
    if not args.watch:
        print(f"Published {len(rows)} entries for {args.project}. Open Skills & MCP → Library → MCP → Sync MCP.")


def write_snapshot(install, project, source, data):
    directory = install / ".boss" / "mcp-inventory"
    directory.mkdir(exist_ok=True, parents=True)
    directory.chmod(0o711)  # The API may run as a different UID.
    target = directory / f"{project}--{source}.json"
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as f:
        try:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), 0o644)  # Container API reads only this sanitized directory.
            os.replace(f.name, target)
        finally:
            Path(f.name).unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
