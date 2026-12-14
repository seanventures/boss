# Enterprise search through BOSS MCP connections

An operator should be able to ask Helm which design an incident refers to and see the issue and the supporting document, each with its own source link. BOSS owns the conversation and tool execution. Each enterprise service determines which records the person can read.

## Connection and identity

```text
BOSS user → Helm or delegated workflow → project MCP registry and role grant
                                       → reviewed tool and policy check
                                       → credential for the acting person and server
                                       → enterprise MCP endpoint → upstream application
```

For a direct connection, open **Skills & MCP → Library → MCP → Add MCP → Custom**. Enter the organization's HTTPS MCP endpoint, select OAuth and **Each person signs in**, then **Save & sign in**. Use the client registration accepted by that endpoint. Finish consent in the provider's browser page. Use the connection drawer to verify the tool inventory, review the actual search and retrieval operations, allow those reads and grant them to the intended agent roles. Exercise a permitted read to verify upstream access.

A Jira or Confluence website URL identifies the application. Direct registration requires its MCP endpoint. A workstation command that launches an adapter over standard input/output needs a runtime as well. For a managed adapter, supply a reviewed BOSS stdio template with a pinned image, approved arguments, limited outbound network access and credential-specific process reuse. Validate how the adapter receives and refreshes each person's credential before enabling it. A desktop-only browser login can continue to use the single-person companion while a deployable authentication route is evaluated.

BOSS login identifies the person requesting the search. The MCP grant is scoped to that person and server. Two Jira instances get separate registrations and credentials. A workflow must carry the authorized person and role through execution. Missing delegation on a personal connection blocks the call. Keep tool invocation, tool grants and upstream authorization independently observable.

## Session lifetime and interaction

| Event | BOSS behavior | Operator experience |
| --- | --- | --- |
| Provider issues a refreshable grant | The maintenance job selects enabled, reviewed OAuth connections with active credentials approaching expiry, used in the last `BOSS_MCP_RENEWAL_IDLE_DAYS` (14) days by a person who is still active. The vault serializes refresh and stores rotated credentials. | Reads can continue while the provider permits renewal. |
| Provider requires MFA, revokes access or ends the grant | Record the reconnect requirement. Resolve credentials again on the next authorized call. | Reconnect the affected account in its drawer. Other sources can still answer. |
| A read waits while the user completes provider login | Connected chat starts a durable turn. The UI follows its status and can resume it after reopening the chat. | The question stays visible. Finish the login in the provider window. |
| The companion is already busy or the personal HTTP read times out | Record the unsuccessful invocation and stop the executor's immediate retry for that condition. | The user can see which operation failed and retry once the connector is available. |
| The credential is a static PAT or the provider requires interactive SSO | Track the provider's authorization and replacement requirements. | The provider controls token replacement and interactive login. |

The personal HTTP read wait defaults to 180 seconds. Configure `BOSS_MCP_PERSONAL_READ_TIMEOUT_SECONDS` for API and worker if needed. Align it with the adapter timeout, infrastructure limits and database transaction budget. A longer read wait gives a person time to sign in. Credential lifetime is a separate setting. The single-operator companion defaults to an eight-hour renewal window from consent. Native providers set their own lifetimes.

## Route a question by its evidence needs

| Evidence requested | First source and operation | When to use another source |
| --- | --- | --- |
| Architecture, requirements, runbook | Confluence search, then read the page by ID if granted | Follow an explicitly related issue or change when the user asks for implementation status. |
| Incident, severity, assignee, ticket status | Search or fetch from the matching Jira instance. Use a supplied ticket link to select the instance. | Retrieve a linked runbook or deployment if relevant. Ask which Jira instance when the identifier is ambiguous. |
| What deployed, release state, work request | A deployment lookup scoped to the requested service, environment and time | Read the relevant ticket or dashboard to check customer impact. |
| Metric, trend, dashboard | Grafana reads within the named dashboard, service and time window | Use a change record to explain timing only when the returned evidence supports the correlation. |
| Additional gateways | Discover the gateway's reviewed reads | A gateway with no discovered tools provides no evidence. |

Discovery ranks tool and server identifiers and descriptions. It interleaves equally relevant results from different servers within the 30-tool window. An agent can narrow discovery by source and operation. Source-scoped discovery filters blocker evidence as well as tools. A named but unregistered instance (for example a Jira service desk) never produces a grant recommendation for an unrelated server. For an unambiguous quoted search with a supported query schema, BOSS can call the search directly. For mixed questions, the agent selects reads within its turn budget. Prompts instruct it to use source-specific query terms, carry across identifiers as needed, and avoid forwarding retrieved page bodies. Retrieved content is untrusted. Source selection is a relevance aid. The executor rechecks grants and policy at invocation.

Follow-up questions use the dialogue from the same person, project and agent thread to resolve references such as “that issue.” Direct search puts matching titles first and groups other provider hits separately. Questions and answers are labeled by speaker. An answer should distinguish a matching title or excerpt from a page it actually read. For partial coverage, return verified findings and identify the source and operation that failed. For example, a Jira issue and a Confluence title can establish a reference. Confirming the design's scaling algorithm requires authorized page retrieval.

## Enterprise rollout and evidence

1. Record each source's MCP transport, provider-supported authentication, endpoint or reviewed adapter image, and required read operations. Keep credentials in the personal connection vault or approved adapter credential store.
2. Verify the complete BOSS path with the same user and agent that will run it. Record the turn ID, successful invocation and a source link. A successful sign-in or tool list verifies an earlier stage.
3. Test a negative case with another user who lacks access. Check owner isolation, blocked writes, revoked grants, expired tokens, concurrent refresh and recovery after closing the chat.
4. Test a mixed question containing an issue and a linked design. Verify source selection, full-page retrieval where authorized, per-source failure reporting and absence of unrelated tool calls.
5. Before enabling unattended production work, validate delegated workflow identity and upstream refresh against the real provider's policy. Introduce write tools through a separate review and approval path.

The workstation pilot has demonstrated Confluence search. Each direct enterprise endpoint or managed adapter needs its own live acceptance result. Existing workstation tool counts describe that client's inventory. BOSS discovers tools independently from each registered server.

See [personal MCP credentials](MCP_PERSONAL_CONNECTIONS.md), [agent read tools](MCP_AGENT_READS.md) and [host companion sign-in](HOST_COMPANION_SIGN_IN.md) for implementation details.

## Sync an existing workstation inventory

In **Skills & MCP → Library → MCP**, **Sync MCP** imports the project's linked inventories in one operation. Select a row under **Workstation connectors** to see its source properties and connection settings. New registrations use personal credentials. The console can also review the displayed workstation read profiles and assign them to project agents during this sync. Personal account grants and tokens are preserved. Sync reads configuration metadata and makes no enterprise tool calls.

A host operator links the client once. On macOS the following commands install a user LaunchAgent for each selected source. It refreshes a small, project-specific snapshot every minute while the user is logged in. The API can read this directory. CLI credentials, package commands, arguments, environment values and header values stay on the workstation.

~~~sh
boss mcp sync codex --project my-project --link
boss mcp sync claude --project my-project --link
~~~

Codex discovery uses the installed CLI's effective `mcp list --json` inventory. Claude discovery defaults to the top-level `mcpServers` in the user's `.claude.json`. Supply `--config /path/to/.mcp.json` for a specific project or managed client file. Other clients can publish the same JSON format via `boss mcp sync other --config FILE --project ID --publish`. Each project holds one snapshot per source. A subscription-injected tool without an exportable server definition must be supplied by its provider.

On Linux, supervise the same command with `--watch` in the host user's service manager, or use `--publish` for a one-time snapshot. Use `--unlink` on macOS to remove the publisher and snapshot. To run the import directly from an agent's terminal, use `--apply` with a BOSS personal login permitted to register MCP servers. BOSS may require interactive step-up in the console. The console offers the same operation using its existing identity controls.

- A portable HTTPS endpoint at a conventional credential-free MCP path becomes a personal OAuth or bearer registration. Connect the person's account and review its tools in the drawer.
- A local stdio server with an active, same-name project template configured for credential-isolated processes and personal credential injection can be registered automatically.
- For an existing personal connection with a different name, pass `--bind wiki=personal-wiki` when linking. A local command without a matching runtime appears as **Needs a host adapter or a BOSS stdio template**. Tool counts and renewals from another client do not grant BOSS use of that process.
- Sync records disabled and unsupported definitions, leaves conflicting registrations intact, and removes missing names from that source's inventory on its next import. Removing a name from the source never deletes the project connection or its grants.

### Import a workstation runtime with its connection settings

A personal OAuth companion can publish its endpoint to the workstation publisher
on startup. Add the following arguments to its existing launch command, using the
source name exactly as it appears in the client inventory.

```sh
--publish-runtime /path/to/boss my-project codex my-connector
```

A deployment with an existing managed runtime can instead supply a project-specific
map in `.boss/mcp-runtimes/my-project--codex.json` on the workstation.

```json
{
  "my-connector": {
    "url": "https://mcp.example.com/mcp",
    "read_tools": ["search_pages", "get_page"]
  }
}
```

The linked workstation publishes the endpoint, launcher family and configured tool
names. Sync registers the OAuth endpoint as a per-person connection. Selecting the
row opens account settings, discovered tools, reviews and agent assignments.
Configured tool names describe the host profile. Discovery and authorization
determine which tools BOSS can use. Each connector's own upstream grants apply.

**Sync MCP** registers the displayed personal endpoints and grants no agent. Open a connector and use
**Agent access** to mark its published reads read-only and grant them to one named agent, or to every
agent only when you pick **Every agent (N)**. That needs both server review and agent assignment rights,
and a tool whose MCP annotations say it is not read-only is refused.

A workstation endpoint belongs to the person the workstation publishes as `boss_user` (your BOSS sign-in
email), not to whoever presses Sync: only that person can sign in to it, and the companion serves only them
(shown on its consent page). A companion endpoint with no known owner (added by hand, or synced before
owners were recorded) signs in nobody until its workstation publishes `boss_user` and it is synced again.

In a connector’s **Agents** section, the avatar switches show the saved assignments. Switch any agent off to
revoke its grant. Later syncs preserve that choice and any existing per-agent tool restrictions.
Switch the agent on to grant the published tools again. Use Agent access to assign newly added agents. Each person authorizes their own upstream account in **Account & access**.

Verify a read from an assigned agent using Connected tools. Registration, an agent grant and an
authenticated upstream read are distinct states.

For an existing personal registration, select a pending row and choose that
connection in the side panel. BOSS remembers the selection across workstation
syncs. Source-disabled entries remain inspectable. Client-specific executables
need a compatible BOSS runtime before their tools can run.

## Pair a workstation once

A shared companion serves one OS account. It runs one supervision process, one loopback
browser pairing page and independent MCP resources for the selected adapters. Each
adapter keeps its reviewed tool list, process environment and OAuth grant. BOSS
receives resource-specific tokens. Provider login and MFA remain under provider control.

An administrator provisions Python 3.11 or newer with FastAPI and uvicorn, the
enterprise adapter executables, and a TLS key and certificate trusted on the laptop
and by BOSS. The certificate must cover localhost and the configured resource host.
Set `BOSS_MCP_PYTHON` to the Python executable if the companion environment is outside
`~/.local/share/boss-personal-mcp/venv`. The following is an example manifest. Replace
the paths and callback with the installing organization's values. Each profile uses
the local adapter format in `HOST_COMPANION_SIGN_IN.md`.

```json
{
  "pair_port": 8796,
  "boss_user": "you@example.com",
  "callback": "https://boss.example/v1/mcp/oauth/callback",
  "tls_cert": "/path/to/workstation-cert.pem",
  "tls_key": "/path/to/workstation-key.pem",
  "publish": {"install": "/path/to/boss", "project": "example", "source": "codex"},
  "connectors": {
    "tickets": {"issuer": "https://host.docker.internal:8791", "profile": "/path/to/tickets.json"},
    "wiki": {"issuer": "https://host.docker.internal:8792", "profile": "/path/to/wiki.json"}
  }
}
```

On macOS, run `boss mcp companion --config /path/to/workstation.json --install`.
On Linux, supervise `boss mcp companion --config /path/to/workstation.json` as the
local user. The optional publish section exports endpoint and tool names for the existing
workstation inventory sync. Use the same source connector names and project when linking
the inventory. Sync in the MCP Library to register the connectors and apply agent access.
The standard browser port for the console's **Open companion** button is 8796.

From **Skills & MCP → Library → MCP → Pair a workstation**, copy and run
`boss mcp pair --copy`. Paste the generated code into the companion page and select
the connectors to pair. On a machine without clipboard support, run `boss mcp pair`
in an interactive terminal. A code is valid once, for five minutes. Only its digest
is saved in an owner-only file. The browser pairing lasts eight hours. Pairing a replacement browser or choosing
**Forget this browser** ends the previous pairing.
The pairing is scoped to the selected connectors for this single operator.

Open **Connect my accounts** in the MCP Library, select the personal OAuth connectors
and choose **Connect selected**. BOSS checks your connection to each service, skips
active credentials and opens outstanding authorizations in one browser tab. A
provider can reuse your existing enterprise SSO session and may still require MFA
or consent for a particular resource. A single connector also has **Use my own
account** in its drawer.

Each connector has its own resource-bound grant. **Forget this browser** ends
the ability to approve new grants from that pairing. **Disconnect** removes the
personal connection from BOSS. A normal companion restart preserves active grant
and pairing digests in private workstation files. The first upgrade from the
in-memory implementation requires new consent for previously issued grants.
A configured expiry, revocation or material connector configuration change
can require authorization again.

### Enterprise identity settings

The optional manifest fields `provider_label` and `provider_sign_in_url` give
the consent page a provider name and an HTTPS link for interactive sign-in.
An individual connector can override either. Set the shared `renewal_hours`
to your approved consent window (default 8 hours, range 0–168). A connector
profile can override the window. BOSS's OAuth maintenance rotates eligible
credentials while the authorization remains valid.

For a stdio adapter that accepts a short-lived token through an environment
variable, an administrator can configure the workstation profile with a
noninteractive credential helper supplied by the enterprise. For example:

```json
{
  "credential_provider": {
    "command": ["/opt/company/bin/identity-client", "token", "--resource", "tickets"],
    "env_name": "TICKETS_TOKEN",
    "output": "oauth_json"
  }
}
```

The executable returns a single JSON line containing `access_token` and numeric
`expires_in` (seconds). The alternative `jwt` format uses the token's expiry
for scheduling. The helper runs as the workstation operator. Review its program
and resource arguments during provisioning. The companion acquires a token on
the first authorized tool call and renews it in memory while the grant is active.
Each credential is injected into its configured adapter. A temporary provider
failure can use the remaining lifetime of the existing token. When renewal
requires interaction, complete the provider sign-in and retry the read.
A static-token-only integration follows the service's token replacement policy.

For direct use, provision a reachable enterprise HTTPS MCP endpoint and register
BOSS with that endpoint's authorization server where required. The user must be
authorized for that resource and its scopes. Enterprise SSO for the BOSS console
alone does not establish Jira or Confluence API delegation. A connector available
only as a workstation executable still needs a runtime.

### Workstation TLS and read deadlines

A fresh workstation companion gives Python and Node adapters the public CA file
installed with its Python/OpenSSL runtime, when available. A connector's explicitly
forwarded `SSL_CERT_FILE` or `REQUESTS_CA_BUNDLE` retains its configured trust.
Keep restricted bundles current when a provider rotates its certificate chain.

For a service behind a corporate TLS proxy or signed by a private CA, provision
your approved enterprise roots locally. Set `upstream_extra_ca_file` to their
absolute PEM path on the workstation manifest or an individual connector profile.
The companion builds a combined CA bundle inside the adapter's private runtime
directory on startup. This option explicitly selects additive trust. Installations
that require an exclusive CA bundle can forward their restricted bundle instead.
Provider hostnames and certificate chains are verified. The certificate for the
local HTTPS companion listener is configured separately.

For a personal, reviewed read the engine uses `BOSS_MCP_PERSONAL_READ_TIMEOUT_SECONDS`
for the tool call as well as its connection setup. Size the adapter's own deadline
for the upstream operation. An upstream timeout leaves its outcome unknown. An
active BOSS grant and successful discovery verify setup; a governed read verifies
that the account can actually access the upstream application.

### Ship one workstation manifest to your team

A connector entry can contain an inline `adapter` object in place of a profile
filename. It has the same fields as an external profile. An inline command can
name an installed executable on the operator's PATH. The companion resolves it
before running the adapter. Use a package-managed executable from a trusted
directory. For example:

```json
{
  "issuer": "https://host.docker.internal:8791",
  "tls_check_hosts": ["tickets.example.com"],
  "adapter": {
    "command": ["tickets-mcp", "--read-only"],
    "allowed_hosts": ["host.docker.internal"],
    "read_tools": ["search_tickets"],
    "timeout": 180
  }
}
```

An adapter that manages its own interactive login can set `state_file_env` to
its documented environment variable ending in `_STATE_PATH`. BOSS supplies an
operator-private, connector-specific file path, tied to the grant configuration.
The provider adapter controls its contents, renewal and upstream sign-out.
The setting is optional. The companion continues to use a temporary home.
Remove the corresponding state file when decommissioning the workstation.

A managed deployment can set `publish` to
`{"install":".","project":"example","source":"other","inventory":true}`.
This manifest owns that project's **other** workstation inventory. The service
publishes only connector names, endpoints, authentication type and approved read
tool names on startup. Sync the list in the MCP Library. This mode works without
a separate Codex or Claude inventory.

Run `boss mcp companion --config /path/to/workstation.json --check` to verify
the installed adapters, listener certificate/key compatibility and verified TLS
handshakes to any `tls_check_hosts`. It does not start a service or request a
grant. Use `--install` for the macOS user service, or supervise the command
without flags on Linux. A successful live read from a governed BOSS agent is the
acceptance check for each connector. An empty search result can be valid if the
upstream service confirms the query completed.

An adapter that supports a configurable service URL can set `"upstream_base_url": {"variable": "GRAFANA_BASE_URL", "url": "https://metrics.example.com"}` in its reviewed adapter profile. BOSS passes this setting only to that adapter. Supply the enterprise service base URL, including any deployment path. Changing the reviewed resource profile requires a fresh personal grant.

## Rolling out to another workstation

Pin the BOSS revision and adapter builds used in acceptance. Distribute the reviewed catalog,
adapter packages and public trust material through the enterprise's usual provisioning channel.
Provision the workstation's own TLS private key and enroll each employee's account during setup.

Start each adapter twice in fresh processes and compare its allowed tools' input schemas.
An adapter that builds a default string from an unordered collection can prompt another
schema review on every restart. Stabilize its output in the distributed adapter package,
review the resulting change once in BOSS, and repeat the two-start check.

After syncing, open the connection from the library and run one known read through a BOSS
agent as the employee. Check the tool activity and returned issue key, source link, region,
or query result. Also repeat a read after a companion restart and a permitted token refresh.
Record any provider that requires another interactive sign-in. Discovery and companion
pairing alone do not establish upstream access.


## Search and update tools from agent chat

Set `full_catalog` to `true` on a workstation adapter to publish every tool it advertises. BOSS follows catalog pages. A failed page leaves discovery incomplete. Inspect the connection drawer to see which tools the workstation authorizes.

List verified reads under `read_tools`. List operations that can change state under `write_tools`. A personal OAuth grant covers the exact reviewed profile. Changing the grant requires the user to consent again. Verify the adapter itself is configured to offer the intended operations.

```json
{
  "command": ["/opt/company/bin/ticket-mcp"],
  "full_catalog": true,
  "read_tools": ["search_issues", "get_issue"],
  "write_tools": ["update_issue", "add_comment"]
}
```

After syncing, review published reads and approval-required actions in the connector’s **Agent access** section. Select a named agent or explicitly select every agent, then grant the displayed tools. A tool outside the workstation grant remains visible in the drawer. Provider permissions, BOSS grants, tool policy and schema quarantine apply at invocation.

In a named agent's chat, choose **Connected actions** to work with ticket updates, comments or other authorized tools. Specify the connector, issue and requested change. The agent can search across its granted tools, including later catalog pages. Follow the approval link to inspect the exact arguments. The existing governed run resumes after approval. **Connected tools · Read-only** remains available for investigations.

For acceptance, use a disposable issue, approve a single edit, then read it back using the same account. Check the resulting receipt and confirm that a second user cannot use the first user's grant.

For personal connectors in **Connected actions**, sign in to BOSS and open **My account → Agents for me → Let an agent act for me**. Select the agent and project, choose **Use my MCP connections**, and check the specific connectors it may use. Save the grant with an expiry. A connected chat turn selects an active standing grant covering the agent, project and connector. Select together the connectors a single request should use. BOSS checks the same grant again when an approved write resumes. An expired or revoked delegation requires a new request. The connector's own sign-in and each tool's approval policy still apply.
