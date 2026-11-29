# Personal MCP access for enterprise deployments

Implementation update: [Host companion sign-in](HOST_COMPANION_SIGN_IN.md)
documents the optional TLS authorization-code/PKCE flow for a single operator.
It replaces manual bridge-token entry in that mode, but does not complete the
multi-user pairing, sandbox, audit and unattended-operation requirements below.

Status: review draft with a local, single-person transport prototype. Not a
production-ready enterprise connector. A local pilot still requires user-session
pairing and tool-call acceptance before it can be considered end-to-end verified.

## Problem and goals

An enterprise may provide personal API credentials or workstation MCP adapters
without providing a shared service account or accepting a new OAuth client.
BOSS should use a supported personal authorization mechanism, not require a
shared account, impersonate users, or bypass the enterprise's application policy.
Personal access is not an exemption from data-handling or application approval
requirements. An enterprise may prohibit this integration entirely.

Goals:
- Generic support independent of enterprise names, URLs, identity providers or
  package registries. Keep enterprise configuration out of public patches.
- A person explicitly chooses the server, external account, project, allowed
  tools and session duration.
- Agents receive tool results, never credentials or browser state.
- Authentication expiry and failures stop bounded work and create actionable
  reconnect requirements rather than unattended retry loops.
- Preserve BOSS authorization, audit, sandbox and production approval boundaries.

Non-goals: automatic access to all company systems, extracting another client's
credentials, unattended MFA, autonomous production changes, and using BOSS login
tokens with unrelated audiences.

## Three supported design paths

| Path | Authorization | Where credentials live | Suitable for |
|---|---|---|---|
| Remote MCP OAuth | Fresh authorization accepted by that MCP server | Per-person BOSS vault | Interactive or explicitly delegated background work |
| Personal API token | User-created token accepted by the target application | Per-person vault or host credential store | APIs where personal integration is permitted |
| Host browser adapter | Explicit login in a dedicated host session | Host adapter's private session directory | Interactive, supervised investigation |

The first two use existing BOSS facilities where compatible. The third is the
focus of this prototype. A browser adapter can internally use cookies to call its
application; that must be reviewed and permitted. BOSS does not import the browser
state. Do not imply that any browser login is an OAuth grant.

SSO provides reusable browser authentication, not universal authorization. The
same identity provider may suppress another password prompt while each service
still issues or accepts its own credentials. Registering a client may be dynamic,
preconfigured, manually approved, or unsupported; inspect rather than assume.

## Architecture

```text
Authenticated BOSS person
  -> BOSS project permission and explicit tool grant
  -> per-person connection credential (no shared fallback)
  -> authenticated private bridge transport
  -> one reviewed local MCP adapter, one dedicated session
  -> target service checks that person's permissions
```

The bridge key authenticates BOSS to this bridge only. It is not an enterprise
access token and is never passed to the adapter or upstream application. External
credentials remain with the selected adapter. Tool arguments cannot select a new
process, environment, credential, identity or MCP destination.

## Implemented prototype

`tools/mcp_personal_bridge.py` is an explicit operator-run executable, not a
background service installed by default. It uses FastAPI and uvicorn, already
available in the BOSS API environment. Python 3.11+ and POSIX are required.

- Binds only to `127.0.0.1`; no public bind option.
- Supports TLS using `--tls-cert` and `--tls-key`. Explicit `allowed_hosts`
  aliases require TLS; wildcards are refused. This permits a local VM's host
  loopback mapping without exposing a LAN listener. Keep certificate chain and
  hostname validation enabled on the BOSS side.
- Requires a randomly generated bridge bearer key, written exclusively to a new
  mode-0600 file. Never prints the key. Removes it on orderly shutdown.
- Grants expire in 30 minutes by default; maximum one hour. Expiry rejects new
  requests. An already-running request finishes within its bounded timeout.
- Rejects browser Origin headers and unexpected Host headers; no CORS, UI or docs
  endpoints. Does not accept query-string credentials.
- Starts only the local operator's configured absolute executable, without a
  shell. No HTTP endpoint can configure or execute arbitrary commands.
- Uses a fresh mode-0700 temporary home, explicit environment variable names, and
  no automatic import of PATs, browser cookies or client caches.
- Relays only legacy MCP initialize, tools/list and explicitly granted tools/call.
  Unsupported methods, roots, sampling and elicitation are not forwarded.
- Filters the tool list to exact reviewed names and enforces that same allowlist
  when called. Tool names or read-only annotations are not proof of safe behavior;
  the operator must review the adapter and the granted tools.
- Serializes adapter calls, rejects concurrent work instead of queuing, and bounds
  request size, response size, request-read time and adapter-call duration.
- Does not forward caller metadata or authorization headers to the adapter.
- Redacts adapter errors and stderr. A timeout or protocol fault closes
  the adapter. The next authorized request can reconnect. An upstream tool error
  returns a sanitized failure for that call and preserves the personal grant.
- Stops the adapter process group on shutdown/failure and removes the temporary
  home on orderly shutdown. A crashing host can leave private state on disk.

The prototype does not implement production principal pairing, an OS sandbox,
upstream egress enforcement, production audit receipts, or reconnect UI. A local
adapter executes with its operator's OS privileges; changing HOME is isolation
of normal storage locations, not a filesystem sandbox. Use only reviewed adapters.
An adapter could ignore HOME, read other files or write outside its directory.
Do not run untrusted adapters or arbitrary shell-based tools.

## Local prototype operation

Create a private config outside the checkout and PR directories. Example:

```json
{
  "command": ["/absolute/path/to/reviewed-adapter", "--read-only"],
  "read_tools": ["read_ticket"],
  "env_names": ["PATH", "SSL_CERT_FILE"],
  "ttl": 1800,
  "timeout": 120
}
```

Use actual reviewed tool names and launch arguments. The example is illustrative,
not an install recipe for a specific adapter. Never place passwords, PATs or
cookies in command arguments. Environment forwarding is explicit; granting
sensitive environment names requires the user's intentional authorization.

From a host environment with the dependencies installed:

```sh
python -m tools.mcp_personal_bridge \
  --config /private/operator/bridge.json \
  --key-file /private/operator/new-bridge.key
```

The key-file parent must be private to the operator. A stale key file prevents
startup rather than being overwritten. Delete a stale file only after confirming
that the old bridge has stopped. Restart creates a new grant and a fresh session.
The upstream adapter may open its own browser on first tool use; the user completes
SSO/MFA. This is separate from logging into BOSS.

For a BOSS instance on the same host, the MCP URL is
`http://127.0.0.1:8789/mcp`. Register the key as the person's **own** credential,
not the shared server credential, and set `credential_policy=per_user`. Tool grants
still require BOSS review. A bearer key is possession-based; the prototype cannot
independently prove the BOSS principal, so it must not be shared across users.

In the MCP server drawer, select **Each person**, enter the key under **Your
connection token**, and choose **Save & test my connection**. This uses the existing
own-credential endpoint, which requires an authenticated person and does not
accept a background run as that person. The form clears the typed key after
submission. Do not put the key in the shared server token field. Saving a key is
not proof of upstream authentication; verify the connection and a permitted read
before granting scoped agent access.

Container localhost is not laptop localhost. Do not expose the bridge by changing
its bind address or mounting a personal home into BOSS. A local VM that maps its
host alias to laptop loopback can use the prototype's TLS listener and a matching
certificate, explicitly trusted by that BOSS installation. Configure the exact
alias in `allowed_hosts`. Only public certificates enter BOSS trust; private keys
and browser state stay on the laptop. Record certificate expiry and rollback the
local trust addition when the pilot ends. This is a single-person local pilot,
not the production pairing/transport described below.

## Production pairing and transport (required next phase)

1. The authenticated BOSS person creates a short-lived, single-use pairing request
   for one organization, project and server. Never accept an agent-supplied email
   or user ID as evidence of identity.
2. The host companion validates the BOSS origin/certificate, displays the requesting
   identity, tool grants, duration and data-use notice, then asks for explicit consent.
3. Store an auditable grant bound to the verified principal, project, server, host,
   adapter version and allowed tools. Use the existing encrypted credential store;
   never a shared-token fallback. Reject cross-project/principal replay.
4. Prefer an outbound authenticated TLS connection from host to BOSS, with scoped
   request envelopes and replay protection. This works across Colima without a
   public laptop listener. Alternatively use an approved mutually authenticated
   private tunnel; transport setup must not weaken certificate validation.
5. The host accepts only requests matching the paired grant. It must not trust
   caller-supplied identity headers. Rotate and revoke credentials; stop grants
   when the person disconnects, loses membership or revokes delegation.
6. Gate every agent call with BOSS permissions plus the personal grant. Background
   jobs must carry an explicit authorized principal and allowed task scope. A
   webhook's author does not authorize impersonating that author.

The bridge cannot make an unauthorized app authorized. If the target or enterprise
policy rejects the client or mechanism, surface that restriction rather than
falling back to browser-session extraction or a different user's credential.

## Lifecycle and UX contract

Proposed states: Disconnected -> Pairing -> Sign-in required -> Ready -> Busy.
Ready can transition to Expired, Revoked, Host offline, Adapter failed or Policy
blocked. Show the external account only after verifying it with an approved
identity/read endpoint; do not infer it from the BOSS email.

Every blocking state needs a human action: Pair host, Sign in, Reconnect, Renew
token, Start companion, or Contact administrator. Display what failed and whether
any operation ran. Retry only an explicitly retryable read, at most once after a
new successful authentication. Never automatically retry a mutation after an
ambiguous transport failure. No perpetual auth/recovery loops.

## Security and data controls

- Store browser state in an OS-protected, per-person/per-server directory, ideally
  using the enterprise's approved credential facility; cleanup on disconnect.
- Pin/review adapter versions and tool schemas. New or changed capabilities require
  reapproval. Run adapters in an OS-enforced sandbox with reviewed filesystem and
  network access; destinations and redirects must remain on allowed service/IdP
  hosts. Reject arbitrary URL-fetch and shell tools in the read-only profile.
- Keep TLS verification enabled; configure approved trust bundles locally.
- Log principal, grant, project, tool, timing, result class and trace ID. Do not log
  keys, cookies, request arguments or document/ticket bodies by default. Redact
  errors; expose safe diagnostics without dumping raw authentication responses.
- Treat tool results as untrusted content, not instructions. Reading an internal
  document does not authorize writes or expanding grants.
- Explain that retrieved data can be sent to the selected model provider. Local
  BOSS does not mean all processing stays local. Enforce approved model routing,
  retention and data classification before enabling internal tools.
- A user's read rights do not authorize organization-wide caching/indexing.
  Preserve source ACLs, principal isolation, retention and deletion on revocation.
- Production writes require separate scoped approval and audit. Read-only prototype
  does not enable incident remediation or ticket updates.

## Validation and rollout gates

Implemented tests cover missing/wrong keys, expiry, browser-origin and Host
rejection, allowlist enforcement, missing tools, fresh private home, environment
isolation, oversized requests, error redaction, fail-closed timeout and unsafe
configuration rejection. BOSS's real MCPClient is exercised through HTTP to a
real stdio fixture. Fixture success is not enterprise Jira/Confluence success.

Required before live pilot: reviewed adapter, approved data flow, secure host/
container transport, verified person pairing, read-only tool list and a deliberate
user sign-in. Validate one permitted resource and one denied resource, cross-user
and cross-project isolation, revoked/expired sessions, host loss and no retries.

Required before wider rollout: security review; load/budget tests; process-tree and
crash cleanup; keyring storage; schema-change review; revocation propagation; audit
export; reconnect UX and retention controls. Rollback disables grants and stops
the companion; it does not remove existing BOSS projects or change source data.

## Open decisions for maintainers

- Outbound companion protocol versus an enterprise-managed tunnel.
- Supported operating systems and host sandbox technology.
- Identity binding for background runs and organization policy administration.
- Adapter supply-chain approval, minimum protocol version and pagination support.
- Safe authentication-expiry classification without exposing adapter diagnostics.

Reference: [MCP security best practices](https://modelcontextprotocol.io/specification/2025-11-25/basic/security_best_practices).
