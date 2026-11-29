# Personal MCP reads in agents and workflows

## Search directly from Ask

Open an agent's Ask panel. **Connected tools · Read-only** is selected by default.
Type a question in the normal message box and press **Send** (or Enter). The answer,
blocker and tool activity appear inside Ask; no second search box is required.
Choose **Advice only** explicitly for the old tool-free conversation path. Planning
and meeting conversations retain their existing behavior. Connected turns are stored
in a private thread scoped to the signed-in person, project and agent. Reopening
Ask restores the questions and answers. An explicit quoted search with one matching
granted search tool invokes that tool directly through the governed read executor.

This action sends `mode=connected_read` through the existing authenticated agent-chat
endpoint and durable thread service. The backend bypasses operational intent
classification and uses a dedicated two-tool registry: discovery and governed MCP
reads only. It cannot start builds, approve decisions, edit grants or invoke write
tools, regardless of the prompt. The normal agent kernel still supplies execution
budgets and policy checks. Both tools are in this mode's initial context rather than
depending on deferred tool search.

Discovery runs first. If configuration blocks all reads, BOSS returns the concrete
server/tool, reason and configured tier without spending a model call. Missing grants,
disabled or unreviewed servers, excluded tiers and Ask/Off policies are distinguished.
A built-in `confluence.read` skill is not a grant to a custom Confluence MCP server.

If a verified read-only search was originally registered at tier 1, an administrator
can use **Review as read-only** beside that tool in the MCP drawer. This requires
explicit confirmation and `mcp_server:review`, changes only that tool's tier override,
and preserves its policy and other overrides. Never classify a write tool as read-only.
The integration does not automatically weaken existing classifications.

## Execution design

Tool-enabled Talk to BOSS discovers project MCP tools through
`discover_mcp_read_tools` and calls `read_mcp_tool`. These tools are provider-neutral:
Confluence, Jira and other enterprise services use the same path. The built-in
organization Confluence connector remains separate; connecting a personal MCP server
does not configure it or lend it a credential.

Discovery admits only enabled, reviewed, tier-0 tools with Allow policy that the
asking agent holds through an explicit project server/tool grant. A read always
belongs to a named agent: a turn with no agent, or an unknown one, reads nothing and
never becomes the general operator. The role comes from server-side conversation
context, not model arguments. Assign server access in Skills & MCP; do not silently
grant every agent access because a person connected an account.

Execution rechecks discovery eligibility and uses `_invoke_mcp_skill`, the existing
workflow executor, rather than a second HTTP client. Skill permissions, budget,
tool policy, receipts and result screening still apply. Calls require `skill:invoke`;
discovery requires `mcp_server:read`. Read results and descriptions are external,
untrusted content. Source links must come from actual results, not guessed URLs.

Credentials resolve from verified identity context for every invocation. For a
personal server select **Each person** (`per_user`), never the shared-fallback mode.
The model cannot select a user, token or delegation. An interactive user uses their
own connection; a background agent needs the existing explicit delegation that
allows it to carry that person's credential. Server grants and credential delegation
are separate controls. Autonomous jobs with no person must not borrow an owner's
session. BOSS login does not itself issue an enterprise API token.

## Workflow use and recovery

Workflows already expose MCP tools granted to their agent or explicitly bind a
custom MCP step to a server and tool. Use that binding for deterministic searches;
do not rely on a chat discovering a connector to persist a workflow grant.

Missing, revoked or expired credentials are non-retryable within the skill executor.
The failure records `authentication_required`, the server ID and a reconnect action.
Interactive chat returns the same actionable status before invoking the skill.
Reconnect in Skills & MCP, then resume/retry the failed step with its existing
inputs. This change does not automatically approve delegation, replay writes, or
automatically restart every failed workflow after sign-in. Transport errors and
upstream application errors still need diagnosis; a successful tools-list response
does not prove access to a document.

Advisory persona chat intentionally stays tool-free. Its **Continue in Talk to BOSS**
handoff preserves the question for a tool-enabled turn; it does not silently send
it. This avoids giving tools to a surface whose contract promises no execution.

## Operator acceptance checklist

1. Connect your account to the selected MCP server. Complete upstream SSO when asked.
2. Review its tools and mark only verified reads tier 0 and Allow. The pilot exposes
   search only. Page retrieval requires a separately reviewed tool in the companion
   allowlist and BOSS registry; do not assume search can fetch a supplied page URL.
3. Grant the desired agent access to that server in the same project as the chat.
4. In Talk to BOSS ask it to discover personal Confluence MCP tools, then search for
   a known page. Check actual receipt/output and source links, not only its prose.
5. Run a workflow step with the same server/tool and explicit user delegation.
6. Disconnect or expire the credential: expect a reconnect request, no repeated
   dependency/model retry loop. Reconnect and resume the failed step.
7. Test a second BOSS account: it must connect its own account, not use the first's.

Unit coverage checks discovery filters, role grants, server-side credential selection,
missing/expired connection handling, and successive calls for different users.
These are not proof of enterprise SSO, upstream authorization or browser isolation;
those require the signed-in acceptance tests above.
