# Personal MCP connections

The host companion now has an optional browser authorization-code flow described
in [Host companion sign-in](HOST_COMPANION_SIGN_IN.md). It uses BOSS's existing
per-person MCP OAuth support; upstream adapter SSO must still be verified separately.

An opt-in loopback prototype and the production requirements are described in
[Personal MCP bridge design](PERSONAL_MCP_BRIDGE_DESIGN.md). It is not yet a
host/container bridge deployment or a completed enterprise integration.

Signing into BOSS and authorizing an external MCP server are different operations.
An existing identity-provider browser session may avoid another password prompt,
but BOSS must obtain authorization accepted by the selected server. Do not reuse
BOSS ID tokens as external MCP access tokens.

## Inspect before importing

For a TOML client configuration, run with Python 3.11 or newer:

```sh
python3 scripts/mcp_connection_preflight.py /path/to/config.toml --server example
```

Repeat `--server` to inspect multiple entries. Results follow selection order.
This offline diagnostic prints only fixed capability fields, not server names,
URLs, arguments, environment values, headers or file contents. It never starts
commands, reads referenced environment files, imports credentials or registers
connections. Successful inspection is not successful authentication.

## Choose the execution path

- Remote HTTP: use BOSS's existing MCP OAuth discovery and Sign in flow where the
  server supports it. Verify network access, TLS, registration, scopes and the
  external account before granting agent tools.
- Local stdio: provide a reviewed container image and launch template. A laptop's
  command, browser, credential cache and network access do not automatically exist
  inside BOSS's containers. Never mount the entire home directory to solve this.
- Interactive browser adapters: require a dedicated host-side session and an
  authenticated, per-user bridge before a containerized BOSS can use them. This
  diagnostic does not implement that bridge. Do not expose an unauthenticated
  HTTP adapter on the network or enable the test-only unsandboxed runtime.

For a host-side bridge, keep the session on the host, bind access to the verified
BOSS person, isolate users, and require a fresh explicit pairing. Allow only
reviewed read tools initially. Enforce transport authentication and destination
restrictions. Expiry must produce a sign-in action, not repeated silent retries.
Do not copy another client's token cache or include session state in PR artifacts.

## End-to-end acceptance

An integration is ready only after a real BOSS request authenticates as the intended
person, lists the allowed tools, reads an explicitly selected permitted resource,
rejects another person's credentials and ungranted writes, and shows a reconnect
action when authorization expires. Mock transport tests alone do not prove this.
