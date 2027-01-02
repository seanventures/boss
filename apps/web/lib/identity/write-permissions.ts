/**
 * EVERY CLIENT-SIDE WRITE THAT DOES NOT GO THROUGH A SERVER ACTION, AND THE PERMISSION ITS API
 * ROUTE CHECKS (P1-18, IDENTITY.md §6.5).
 *
 * callAction buttons carry their permission (lib/call-action.ts, lib/identity/action-permissions.ts).
 * The console's other writes leave the browser through lib/api-write.ts (apiWrite / runPress) —
 * from a helper module (lib/agents.ts, lib/kit-api.ts …), a dispatcher that names its operation
 * (`post("start")`, `setupWrite(p, "budget")`), or inline in a component. Each is listed here with
 * the permission the control plane's route declares (apps/api @permit; FX-B's changed declarations
 * in IDENTITY_BUILD §7: kit connect → integration:manage, workflow save/fork → workflow:publish).
 *
 * The UI reads it only to MIRROR: a control that would make a refused write is disabled up front
 * with the reason (components/gated.tsx). The API decides every call.
 * tests/every-write-is-pre-greyed.test.ts fails when a write path is missing here, or when a file
 * that presses one does not gate its permission.
 *
 * "self": the caller's own account or a person's own chat — no permission beyond being signed in
 * (or the route's permission is held by every role that can reach the screen).
 */
import type { Permission } from "./permissions.gen";

export type WriteGate = Permission | "self";

/** A helper (`module#export`, or `module#object.method`) → the permission(s) a press of it needs. */
export const WRITE_HELPERS: Readonly<Record<string, WriteGate | readonly Permission[]>> = {
  // lib/agents.ts — /v1/agents, /v1/role-skills, /v1/role-mcp-servers, /v1/workflow-mappings
  // lib/golden-journeys.ts — Govern › Journeys (BOSSAPP-1284)
  "lib/golden-journeys.ts#runJourneysNow": "assurance:run",       // POST /v1/golden-journeys/run
  "lib/agents.ts#createAgent": "agent:create",                    // POST /v1/agents
  "lib/agents.ts#updateAgent": "agent:update",                    // PATCH /v1/agents/{role}
  "lib/agents.ts#deleteAgent": "agent:lifecycle",                 // DELETE /v1/agents/{role}
  "lib/agents.ts#repointMapping": "workflow:publish",             // POST /v1/workflow-mappings/{id}/repoint
  "lib/agents.ts#grantSkill": "agent_ability:assign",             // POST /v1/role-skills
  "lib/agents.ts#revokeSkill": "agent_ability:assign",            // DELETE /v1/role-skills
  "lib/agents.ts#grantMcp": "agent_ability:assign",               // POST /v1/role-mcp-servers
  "lib/agents.ts#revokeMcp": "agent_ability:assign",              // DELETE /v1/role-mcp-servers

  // lib/vigil.ts — Operation Vigil (BOSSAPP-1675): a run's legal hold (step-up, audited)
  "lib/vigil.ts#setLegalHold": "vigil:legal_hold",                // PUT /v1/vigil/runs/{id}/legal-hold

  // lib/infra-storage.ts — the Infra Agent's storage incident (BOSSAPP-1156, BOSSAPP-1415)
  "lib/infra-storage.ts#acknowledgeIncident": "instance:manage",     // POST /v1/infra/storage/incidents/{id}/acknowledge
  "lib/infra-storage.ts#cleanNow": "instance:manage",               // POST /v1/infra/storage/clean
  "lib/infra-storage.ts#setRuleEnabled": "instance:manage",         // PUT /v1/infra/storage/rules
  "lib/infra-storage.ts#answerStorageDelete": "decision:approve",   // POST /v1/decisions/{id}/approve|reject (kind storage_delete)
  "lib/infra-storage.ts#replanStorageStep": "instance:manage",      // POST /v1/infra/storage/incidents/{id}/replan

  // lib/agent-world.ts — an agent's persona, lifecycle, memories, persona test
  "lib/agent-world.ts#savePersona": "agent:update",               // PATCH /v1/agents/{role}
  "lib/agent-world.ts#setLifecycle": "agent:lifecycle",           // POST /v1/agents/{role}/lifecycle
  "lib/agent-world.ts#setAgentTemplate": "agent:publish",         // PUT /v1/agents/{role}/template
  "lib/agent-world.ts#unlinkAgentTemplate": "agent:publish",      // DELETE /v1/agents/{role}/template
  "lib/agent-world.ts#draftPersonaField": "agent:create",         // POST /v1/agents/{role}/persona/draft
  "lib/agent-world.ts#forgetMemory": "memory:manage",             // POST /v1/memory/{id}/forget
  "lib/agent-world.ts#runPersonaTest": "agent:test",              // POST /v1/agents/{role}/test

  // app/agents/outside-agents-actions.ts — connected outside (external) agents (KG P6b)
  "app/agents/outside-agents-actions.ts#registerOutsideAgent": "agent:create",   // POST /v1/external-agents
  "app/agents/outside-agents-actions.ts#testOutsideAgent": "agent:test",         // POST /v1/external-agents/{id}/test
  "app/agents/outside-agents-actions.ts#suspendOutsideAgent": "agent:lifecycle", // POST /v1/external-agents/{id}/suspend
  "app/agents/outside-agents-actions.ts#removeOutsideAgent": "agent:lifecycle",  // POST /v1/external-agents/{id}/remove
  "app/agents/outside-agents-actions.ts#putOutsideAgentSecret": "secret:manage", // POST /v1/secrets

  // lib/agent-instructions.ts — an agent's instruction documents
  "lib/agent-instructions.ts#instructionsApi.add": "agent:update",          // POST /v1/agents/{role}/instructions
  "lib/agent-instructions.ts#instructionsApi.update": "agent:update",       // PATCH …/instructions/{id}
  "lib/agent-instructions.ts#instructionsApi.remove": "agent:update",       // DELETE …/instructions/{id}
  "lib/agent-instructions.ts#instructionsApi.skillFromFile": "skill:manage", // POST /v1/skills/from-file

  // lib/agent-converse.ts — a conversation with agents (create, turns, summary, proposals, start)
  "lib/agent-converse.ts#converseApi": "meeting:convene",                       // POST /v1/conversations
  // The hook's sends, summaries and proposals; its Start (workflow_run:start) is pressed only in
  // converse-parts.tsx ProposalCard, which gates it there.
  "lib/agent-converse.ts#useConversation": "meeting:convene",               // …/turns, …/summary, …/propose

  // lib/kit-api.ts — Skills & MCP (FX-B §7: connect/disconnect need integration:manage)
  "lib/kit-api.ts#kitApi.connect": "integration:manage",          // POST /v1/kit/{ability}/connect
  "lib/kit-api.ts#kitApi.disconnect": "integration:manage",       // DELETE /v1/kit/{ability}/connection
  "lib/kit-api.ts#kitApi.test": "skill:invoke",                   // POST /v1/kit/{ability}/test
  "lib/kit-api.ts#kitApi.testAll": "skill:invoke",                // POST /v1/kit/test-all
  "lib/kit-api.ts#kitApi.tryIt": "skill:invoke",                  // POST /v1/kit/{ability}/try
  "lib/kit-api.ts#kitApi.holders": "agent_ability:assign",        // PUT /v1/kit/{ability}/holders
  "lib/kit-api.ts#kitApi.policy": "skill:manage",                 // POST /v1/kit/{ability}/policy
  "lib/kit-api.ts#kitApi.enabled": "skill:manage",                // POST /v1/kit/{ability}/enabled
  "lib/kit-api.ts#kitApi.recommended": "agent_ability:assign",    // POST /v1/kit/recommended
  "lib/kit-api.ts#kitApi.testCrew": "skill:invoke",               // POST /v1/kit/test-crew
  "lib/kit-api.ts#mcpApi.test": "mcp_server:register",            // POST /v1/mcp/servers/test
  "lib/kit-api.ts#mcpApi.register": "mcp_server:review",          // POST /v1/mcp/servers
  "lib/kit-api.ts#mcpApi.update": "mcp_server:review",            // PATCH /v1/mcp/servers/{id}
  "lib/kit-api.ts#mcpApi.review": "mcp_server:review",            // POST /v1/mcp/servers/{id}/review
  "lib/kit-api.ts#mcpApi.remove": "mcp_server:review",            // DELETE /v1/mcp/servers/{id}
  "lib/kit-api.ts#mcpApi.policy": "mcp_server:review",            // POST /v1/mcp/servers/{id}/policy
  "lib/kit-api.ts#mcpApi.grant": "agent_ability:assign",          // POST /v1/role-mcp-servers
  "lib/kit-api.ts#mcpApi.revoke": "agent_ability:assign",         // DELETE /v1/role-mcp-servers
  "lib/kit-api.ts#mcpApi.roleTools": "agent_ability:assign",      // POST /v1/role-mcp-servers
  "lib/kit-api.ts#mcpApi.addFromCatalogue": "mcp_server:review",  // POST /v1/mcp/catalogue/{key}
  "lib/kit-api.ts#mcpApi.createStdioTemplate": "host:exec",       // POST /v1/mcp/stdio-templates
  "lib/kit-api.ts#mcpApi.createGateway": "mcp_server:review",     // POST /v1/mcp/gateways
  "lib/kit-api.ts#mcpApi.mintGatewayToken": "mcp_server:review",  // POST /v1/mcp/gateways/{id}/tokens
  "lib/kit-api.ts#mcpApi.revokeGatewayToken": "mcp_server:review", // POST /v1/mcp/gateways/{id}/tokens/{t}/revoke
  "lib/kit-api.ts#mcpApi.revokeGateway": "mcp_server:review",     // POST /v1/mcp/gateways/{id}/revoke
  // BOSSAPP-846..848: sign-in, whose credential, tools granted on request.
  "lib/kit-api.ts#mcpApi.signIn": "mcp_server:review",            // POST /v1/mcp/servers/{id}/oauth/start
  "lib/kit-api.ts#mcpApi.signInMine": "connection:use_own",       // POST /v1/mcp/servers/{id}/oauth/mine
  "lib/kit-api.ts#mcpApi.credentialPolicy": "mcp_server:review",  // POST /v1/mcp/servers/{id}/credential-policy
  "lib/kit-api.ts#mcpApi.setHeadersPolicy": "mcp_server:review",  // POST /v1/mcp/servers/{id}/headers-policy (BOSSAPP-873)
  // DELETE …/credentials/mine/{id} (your own: connection:use_own) or …/credentials/{id}
  // (anyone's: mcp_server:review); each button gates its own.
  "lib/kit-api.ts#mcpApi.removeCredential": ["connection:use_own", "mcp_server:review"],
  "lib/kit-api.ts#mcpApi.revokeGrant": "agent_ability:assign",    // POST /v1/mcp/access-grants/{id}/revoke

  // lib/workflow-webhooks.ts — a workflow's webhook triggers (#512, through /api/delivery-workflows)
  "lib/workflow-webhooks.ts#createWebhook": "workflow_schedule:manage",      // POST /v1/delivery-workflows/webhooks
  "lib/workflow-webhooks.ts#rotateWebhook": "workflow_schedule:manage",      // POST …/webhooks/{id}/rotate
  "lib/workflow-webhooks.ts#setWebhookEnabled": "workflow_schedule:manage",  // POST …/webhooks/{id}/enabled

  // lib/workflow-designs.ts — a workflow BOSS designed, waiting for a person (T9)
  "lib/workflow-designs.ts#approveDesign": "workflow:publish",    // POST /v1/workflow-designs/{id}/approve
  "lib/workflow-designs.ts#rejectDesign": "workflow:publish",     // POST /v1/workflow-designs/{id}/reject
  // lib/workflow-api.ts — the Workflow Studio editor (through /api/delivery-workflows)
  "lib/workflow-api.ts#publishSpec": "workflow:publish",          // POST /v1/delivery-workflows/publish
  "lib/workflow-api.ts#standardAct": "workflow:publish",          // POST /v1/delivery-workflows/standard (reset / take new)
  "lib/workflow-api.ts#dismissSuggestion": "workflow:publish",    // POST /v1/delivery-workflows/standard (dismiss_suggestion: a check's "Not now", kept)
  "lib/workflow-api.ts#installPack": "workflow:install",          // POST /v1/delivery-workflows/marketplace/install
  "lib/workflow-api.ts#uninstallPack": "workflow:install",        // POST /v1/delivery-workflows/marketplace/uninstall
  // The Library's BOSS packs (sample wireframes C–E): the confirm's dry run, Add, Undo.
  "lib/workflow-api.ts#previewPack": "workflow:install",          // POST …/marketplace/install {dry_run}
  "lib/workflow-api.ts#addPack": "workflow:install",              // POST …/marketplace/install
  "lib/workflow-api.ts#undoPackAdd": "workflow:install",          // POST …/marketplace/uninstall {undo}
  "lib/workflow-api.ts#updateInstalled": "workflow:install",      // POST /v1/delivery-workflows/marketplace/update
  // Sharing to the org Library: the project's workflow:publish AND the org-level workflow:share.
  "lib/workflow-api.ts#publishPack": ["workflow:publish", "workflow:share"],   // POST …/marketplace/publish
  "lib/workflow-api.ts#unpublishPack": ["workflow:publish", "workflow:share"], // POST …/marketplace/unpublish
  "lib/workflow-api.ts#renameWorkflow": "workflow:create",        // PATCH /v1/delivery-workflows/{id}
  "lib/workflow-api.ts#deleteWorkflow": "workflow:delete",        // DELETE /v1/delivery-workflows/{id}
  "lib/workflow-api.ts#draftFromDescription": "workflow:create",  // POST /v1/delivery-workflows/draft
  "lib/workflow-api.ts#startTestRun": "workflow_run:start",       // POST /v1/delivery-workflows/test-runs
  // POST /v1/delivery-workflows/{key}/designs/{stage}/review|revise (workflow:create), …/lock
  // (workflow:publish); each button gates its own (agent-contract-view.tsx DesignBar).
  "lib/workflow-api.ts#designAction": ["workflow:create", "workflow:publish"],

  // lib/hardware.ts — Infra › hardware places
  "lib/hardware.ts#registerLocalPlace": "host:manage",            // POST /v1/hardware/places/local
  "lib/hardware.ts#enrollHardwareAgent": "host:manage",           // POST /v1/hardware/places/agents
  "lib/hardware.ts#registerHardwareProvider": "host:manage",      // POST /v1/hardware/places/providers
  // lib/add-server.ts — Infra › Add a server
  "lib/add-server.ts#createServer": "host:manage",                // POST /v1/servers (step-up)
  // lib/work-items.ts — Project › Work › Tree (BOSSAPP-830/831)
  "lib/work-items.ts#createItem": "work_item:manage",             // POST /v1/work-items
  "lib/work-items.ts#updateItem": "work_item:manage",             // PATCH /v1/work-items/{id}
  "lib/work-items.ts#completeItem": "work_item:manage",           // POST …/{id}/complete
  "lib/work-items.ts#relateItem": "work_item:manage",             // POST …/{id}/relations
  // lib/work-ux.ts — the work tree's opened row and its status cards (BOSSAPP-880..883)
  "lib/work-ux.ts#attachWatchdog": "work_item:manage",            // POST …/{id}/watchdogs
  "lib/work-ux.ts#detachWatchdog": "work_item:manage",            // DELETE …/{id}/watchdogs/{wid}
  "lib/work-ux.ts#recordOutput": "work_item:manage",              // POST …/{id}/outputs
  "lib/work-ux.ts#refreshOutputs": "work_item:manage",            // POST …/{id}/outputs/refresh
  "lib/work-ux.ts#createCard": "work_item:manage",                // POST /v1/status-cards
  "lib/work-ux.ts#refreshCard": "work_item:manage",               // POST /v1/status-cards/{id}/refresh
  "lib/work-ux.ts#deleteCard": "work_item:manage",                // DELETE /v1/status-cards/{id}
  "lib/work-items.ts#grantAccess": "work_item:manage",            // POST …/{id}/access (BOSSAPP-876)
  "lib/work-items.ts#breakGlass": "role_binding:assign",           // POST …/{id}/break-glass (audited read)
  "lib/work-items.ts#holdTree": "workflow_run:control",           // POST /v1/work-holds (BOSSAPP-878)
  "lib/work-items.ts#restoreHold": "workflow_run:control",        // POST /v1/work-holds/{id}/restore
  // lib/documents.ts — a work item's documents (BOSSAPP-874)
  "lib/documents.ts#createDoc": "work_item:manage",               // POST /v1/documents
  "lib/documents.ts#saveDoc": "work_item:manage",                 // POST /v1/documents/{id}/revisions
  "lib/documents.ts#restoreDoc": "work_item:manage",              // POST …/{id}/restore
  "lib/documents.ts#commentOn": "work_item:manage",               // POST …/{id}/threads
  "lib/documents.ts#replyTo": "work_item:manage",                 // POST …/threads/{t}/replies
  "lib/documents.ts#resolveThread": "work_item:manage",           // POST …/threads/{t}/resolve
  // lib/inbox.ts — the signed-in person's own read state and snoozes (BOSSAPP-875)
  // lib/autonomy.ts — dev autonomy (BOSSAPP-1441): the org default (org:update, step-up), this
  // project's stricter row (autonomy:manage), and Undo / Looks good on what agents decided.
  "lib/autonomy.ts#savePolicy": ["org:update", "autonomy:manage"],  // PUT /v1/autonomy/org-policy | /v1/autonomy/policy
  "lib/autonomy.ts#undoDecided": "decision:approve",               // POST /v1/autonomy/decided/{id}/undo
  "lib/autonomy.ts#reviewDecided": "decision:approve",             // POST /v1/autonomy/decided/{id}/reviewed
  "lib/inbox.ts#markRead": "work_item:read",                      // POST /v1/inbox/read
  "lib/inbox.ts#snoozeEntry": "work_item:read",                   // POST /v1/inbox/snooze
  "lib/inbox.ts#archiveEntry": "work_item:read",                  // POST /v1/inbox/snooze archive
  // lib/tool-policies.ts — Skills & MCP › Rules (BOSSAPP-815/817)
  "lib/tool-policies.ts#createRule": "mcp_server:review",         // POST /v1/tool-policies
  "lib/tool-policies.ts#updateRule": "mcp_server:review",         // PATCH /v1/tool-policies/{id}
  "lib/tool-policies.ts#revokeRule": "mcp_server:review",         // DELETE /v1/tool-policies/{id}
  "lib/tool-policies.ts#simulate": "mcp_server:read",             // POST …/simulate (records nothing)
  // lib/skill-policies.ts — Skills & MCP › Rules › Skill access (BOSSAPP-890)
  "lib/skill-policies.ts#createSkillRule": "skill:manage",        // POST /v1/skill-policies
  "lib/skill-policies.ts#updateSkillRule": "skill:manage",        // PATCH /v1/skill-policies/{id}
  "lib/skill-policies.ts#revokeSkillRule": "skill:manage",        // DELETE /v1/skill-policies/{id}
  "lib/skill-policies.ts#simulateSkillRule": "skill:read",        // POST …/simulate (records nothing)
  // lib/subscription-pools.ts — Setup › Advanced › Several accounts per provider (BOSSAPP-886)
  "lib/subscription-pools.ts#createPool": "entitlement:manage",        // POST /v1/subscription-pools
  "lib/subscription-pools.ts#addPoolMember": "entitlement:manage",     // POST …/{id}/members
  "lib/subscription-pools.ts#updatePoolMember": "entitlement:manage",  // PATCH …/members/{id}
  "lib/subscription-pools.ts#removePoolMember": "entitlement:manage",  // DELETE …/members/{id}
  "lib/subscription-pools.ts#setPoolStatus": "entitlement:manage",     // PATCH /v1/subscription-pools/{id}
  "lib/subscription-pools.ts#deletePool": "entitlement:manage",        // DELETE /v1/subscription-pools/{id} (empty only)
  // lib/tickets.ts — ticket systems (BOSSAPP-1047 Phase C): Setup › Ticket systems, import, start, sync
  // lib/docs-connections.ts — Setup › Confluence (BOSSAPP-1384): the org's one Confluence connection
  "lib/docs-connections.ts#connectDocs": "integration:manage",    // POST /v1/docs-connections (tests first; token to the vault)
  "lib/docs-connections.ts#testDocs": "integration:manage",       // POST /v1/docs-connections/test
  "lib/docs-connections.ts#saveDocsSpaces": "integration:manage", // PATCH /v1/docs-connections
  "lib/docs-connections.ts#disconnectDocs": "integration:manage", // DELETE /v1/docs-connections
  "lib/docs-connections.ts#syncDocsKnowledge": "knowledge:manage", // POST /v1/docs-connections/sync
  "lib/tickets.ts#connectTicketSystem": "integration:manage",     // POST /v1/ticket-systems (tests first; token to the vault)
  "lib/tickets.ts#testTicketSystem": "integration:manage",        // POST /v1/ticket-systems/{id}/test
  "lib/tickets.ts#saveTicketSettings": "integration:manage",      // PATCH /v1/ticket-systems/{id}
  "lib/tickets.ts#disconnectTicketSystem": "integration:manage",  // DELETE /v1/ticket-systems/{id}
  "lib/tickets.ts#rotateTicketWebhook": "integration:manage",     // POST /v1/ticket-systems/{id}/webhook
  "lib/tickets.ts#startTicketOauth": "connection:use_own",        // POST /v1/ticket-systems/{id}/oauth/start/load
  "lib/tickets.ts#disconnectTicketOauth": "connection:use_own",   // DELETE /v1/ticket-systems/{id}/oauth/me
  "lib/tickets.ts#confirmTicketIdentity": "self",                 // POST /v1/me/ticket-identities/{id}/confirm (your own account)
  "lib/tickets.ts#importTickets": "work_tracker:write",           // POST /v1/projects/{id}/tickets/import
  "lib/tickets.ts#startFromTicket": ["work_tracker:write", "workflow_run:start"], // POST /v1/work-items/{id}/start-from-ticket
  "lib/tickets.ts#importAndStart": ["work_tracker:write", "workflow_run:start"],  // import, then start-from-ticket
  "lib/tickets.ts#retryTicketSync": "work_tracker:write",         // POST /v1/work-items/{id}/ticket-sync/retry
  "lib/tickets.ts#answerTicketChanged": "decision:approve",       // POST /v1/decisions/{id}/{approve|reject}

  // lib/intake.ts — Setup › Events (P9a-7, BOSSAPP-1099): connections, Slack, rules, replay, people
  "lib/intake.ts#createConnection": "integration:manage",         // POST /v1/intake/connections
  "lib/intake.ts#updateConnection": "integration:manage",         // PATCH /v1/intake/connections/{id}
  "lib/intake.ts#deleteConnection": "integration:manage",         // DELETE /v1/intake/connections/{id}
  "lib/intake.ts#testConnection": "integration:manage",           // POST /v1/intake/connections/{id}/test
  "lib/intake.ts#postTestMessage": "integration:manage",         // POST /v1/intake/connections/{id}/test-message
  "lib/intake.ts#rotateConnectionSecret": "integration:manage",   // POST /v1/intake/connections/{id}/rotate-secret
  "lib/intake.ts#setConnectionPaused": "integration:manage",      // POST /v1/intake/connections/{id}/pause|resume
  "lib/intake.ts#attestConnection": "identity_provider:manage",   // PUT /v1/intake/connections/{id}/sso-attestation
  "lib/intake.ts#clearAttestation": "identity_provider:manage",   // DELETE /v1/intake/connections/{id}/sso-attestation
  "lib/intake.ts#createSlackEndpoint": "integration:manage",      // POST /v1/chat/endpoints (kind slack)
  "lib/intake.ts#createTeamsEndpoint": "integration:manage",      // POST /v1/chat/endpoints (kind teams)
  "lib/intake.ts#revokeMyChatLink": "self",                       // POST /v1/chat/links/{id}/revoke (own link)
  "lib/intake.ts#replayEvents": "integration:manage",             // POST /v1/intake/events/replay (reprocess | force)
  "lib/intake.ts#previewMatch": "integration:read",               // POST /v1/agents/{role}/triggers/preview-match (a read-only dry run)
  "lib/intake.ts#createRule": "agent:deploy",                     // POST /v1/agents/{role}/triggers (kind intake)
  "lib/intake.ts#updateRule": "agent:deploy",                     // PATCH /v1/agent-triggers/{id}
  "lib/intake.ts#deleteRule": "agent:deploy",                     // DELETE /v1/agent-triggers/{id}
  "lib/intake.ts#setRulePaused": "agent:lifecycle",               // POST /v1/agent-triggers/{id}/pause|resume
  "lib/intake.ts#setRuleBudget": "budget:manage",                 // POST /v1/budget-policies/scoped (scope trigger, per day)
  "lib/intake.ts#removeRuleBudget": "budget:manage",              // DELETE /v1/budget-policies/scoped/{id}
  "lib/intake.ts#revokePerson": "integration:manage",             // POST /v1/intake/connections/{id}/people/{link}/revoke
  "lib/intake.ts#promptPeople": "integration:manage",             // POST /v1/intake/connections/{id}/people/prompts

  // lib/agent-platform.ts — Agents › Deployments, Triggers, Health, Endpoints & A2A (AP-P3, BOSSAPP-1054)
  "lib/agent-platform.ts#deployVersion": "agent:deploy",          // POST /v1/agents/{role}/deployments
  "lib/agent-platform.ts#promoteVersion": "agent:deploy",         // POST /v1/agents/{role}/promote
  "lib/agent-platform.ts#rollbackDeployment": "agent:deploy",     // POST /v1/agents/{role}/rollback
  "lib/agent-platform.ts#createTrigger": "agent:deploy",          // POST /v1/agents/{role}/triggers
  "lib/agent-platform.ts#previewTriggerMatch": "integration:read",// POST /v1/agents/{role}/triggers/preview-match
  "lib/agent-platform.ts#updateTrigger": "agent:deploy",          // PATCH /v1/agent-triggers/{id}
  "lib/agent-platform.ts#deleteTrigger": "agent:deploy",          // DELETE /v1/agent-triggers/{id}
  "lib/agent-platform.ts#setTriggerPaused": "agent:lifecycle",    // POST /v1/agent-triggers/{id}/pause|resume
  "lib/agent-platform.ts#rotateTriggerSecret": "agent:deploy",    // POST /v1/agent-triggers/{id}/rotate-secret
  "lib/agent-platform.ts#setDeploymentPaused": "agent:lifecycle", // POST /v1/agents/{role}/deployments/{env}/pause|resume
  "lib/agent-platform.ts#tickBots": "system:operate",             // POST /v1/bots/tick
  "lib/agent-platform.ts#createProtocolThread": "agent:invoke",   // POST /v1/agents/{role}/threads
  "lib/agent-platform.ts#startProtocolRun": "agent:invoke",       // POST /v1/threads/{tid}/runs
  "lib/agent-platform.ts#streamProtocolRun": "agent:invoke",      // POST .../runs/stream
  "lib/agent-platform.ts#waitProtocolRun": "agent:invoke",        // POST .../runs/wait
  "lib/agent-platform.ts#cancelProtocolRun": "agent:invoke",      // POST /v1/threads/{tid}/runs/{rid}/cancel
  "lib/agent-platform.ts#forkProtocolRun": "agent:invoke",        // POST /v1/threads/{tid}/runs/{rid}/fork
  "lib/agent-platform.ts#setA2AExposure": "agent:deploy",         // PUT /v1/agents/{role}/deployments/{env}/a2a

  // lib/llm-gateways.ts — Setup › Advanced › Gateways (BOSSAPP-887)
  "lib/llm-gateways.ts#createGateway": "model_provider:manage",   // POST /v1/llm-gateways
  "lib/llm-gateways.ts#updateGateway": "model_provider:manage",   // PATCH /v1/llm-gateways/{id}
  "lib/llm-gateways.ts#deleteGateway": "model_provider:manage",   // DELETE /v1/llm-gateways/{id}
  "lib/llm-gateways.ts#testGateway": "model_provider:manage",     // POST …/{id}/test (one live call)
  // lib/reflection.ts — Activity › Feedback › Reflection (BOSSAPP-888)
  "lib/reflection.ts#setReflection": "agent:update",              // PUT /v1/reflection/settings
  "lib/reflection.ts#runReflection": "agent:update",              // POST /v1/reflection/run
  // lib/agent-feedback.ts — Activity › Feedback (BOSSAPP-889)
  "lib/agent-feedback.ts#setFeedbackStatus": "agent:update",     // PATCH /v1/agent-feedback/{id}
  // lib/watch-app.ts — Project › Health › Watch this app
  "lib/watch-app.ts#startWatching": "observability:manage",       // POST /v1/projects/{id}/watch
  "lib/watch-app.ts#verifyChannel": "observability:manage",       // POST …/watch/{target}/verify
  "lib/watch-app.ts#resendCode": "observability:manage",          // POST …/watch/{target}/resend
  "lib/watch-app.ts#changeWatch": "observability:manage",         // POST …/watch/{target}/change

  // lib/stack-deploy.ts — stack deployments
  "lib/stack-deploy.ts#createStackTarget": "deployment_target:manage", // POST /v1/deployments/stack/targets
  "lib/stack-deploy.ts#planStackDeploy": "deployment:create",          // POST /v1/deployments/stack/plan
  "lib/stack-deploy.ts#decideStackDeploy": "decision:approve",         // POST /v1/decisions/{id}/{verdict}
  "lib/stack-deploy.ts#rollbackStackDeploy": "deployment:rollback",    // POST /v1/deployments/stack/{id}/rollback

  // lib/knowledge-graph.ts, lib/security-scan.ts — the two client-side writes in those modules
  "lib/knowledge-graph.ts#seedGraphFromInfra": "observability:manage", // POST /v1/observability-suite/graph-seed
  "lib/security-scan.ts#evaluateSecurityGate": "assurance:run",        // POST /v1/security-scan/runs/{id}/gate

  // lib/kg-view.ts — the Graph area (KNOWLEDGE_GRAPH_PRODUCT_SPEC.md §3, §5.7). Rule review is
  // owners/admins (operator decision): knowledge:review, which only they hold.
  "lib/kg-view.ts#approveRule": "knowledge:review",   // POST /v1/knowledge/view/rules/{id}/approve
  "lib/kg-view.ts#editRule": "knowledge:review",      // POST /v1/knowledge/view/rules/{id}/edit
  "lib/kg-view.ts#rejectRule": "knowledge:review",    // POST /v1/knowledge/view/rules/{id}/reject
  "lib/kg-view.ts#indexNow": "knowledge:read",        // POST /v1/knowledge/repositories/index (read-safe)
  "lib/kg-view.ts#addDocument": "knowledge:manage",   // POST /v1/knowledge/documents
  "lib/kg-view.ts#setPack": "knowledge:manage",       // POST /v1/knowledge/packs
  "lib/kg-view.ts#loadAmlSample": "knowledge:manage", // POST /v1/knowledge/samples/aml
  "lib/kg-view.ts#loadDqPlatform": "knowledge:manage", // POST /v1/knowledge/samples/dq
  "lib/kg-view.ts#scheduleDqIntake": "knowledge:manage", // POST /v1/knowledge/samples/dq/schedule
  "lib/kg-view.ts#stageUpload": "knowledge:manage",   // POST /v1/knowledge/documents/uploads
  "lib/kg-view.ts#editUpload": "knowledge:manage",    // POST /v1/knowledge/documents/uploads/{id}/edit
  "lib/kg-view.ts#confirmUpload": "knowledge:manage", // POST /v1/knowledge/documents/uploads/{id}/confirm
  "lib/kg-view.ts#discardUpload": "knowledge:manage", // POST /v1/knowledge/documents/uploads/{id}/discard
  "lib/kg-view.ts#stageDqRulebook": "knowledge:manage", // POST /v1/knowledge/samples/dq-rulebook
  "lib/kg-view.ts#promoteFact": "knowledge:manage",   // POST /v1/knowledge/facts/{id}/promote
  "lib/kg-view.ts#rejectFact": "knowledge:manage",    // POST /v1/knowledge/facts/{id}/reject
  "lib/kg-view.ts#forgetFact": "knowledge:manage",    // POST /v1/knowledge/facts/{id}/forget
  // lib/wiki.ts — the Knowledge Graph's Wiki tab (BOSSAPP-891).
  "lib/wiki.ts#saveWikiPage": "knowledge:manage",     // PUT /v1/wiki/pages/{slug}
  "lib/wiki.ts#restoreWikiPage": "knowledge:manage",  // POST /v1/wiki/pages/{slug}/restore
  "lib/wiki.ts#maintainWiki": "knowledge:manage",     // POST /v1/wiki/maintain
  // lib/kg-setup.ts — a knowledge-graph project's setup: the team step (the default-team door).
  "lib/kg-setup.ts#setProjectTeam": "work_item:manage", // POST /v1/projects/{id}/agents action=set

  // app/delivery-workflows-ui.tsx — a run's answer pressed on another screen (Command Center)
  "app/delivery-workflows-ui.tsx#sendRunAnswer": "workflow_run:control", // retry-step / skip-step / recheck / input

  // app/factory/legacy-build-parts.tsx — Factory › retire a deploy target
  "app/factory/legacy-build-parts.tsx#retireTarget": "deployment_target:manage", // DELETE /v1/deployment-targets/{id}

  // lib/decide.ts — Govern › Where people decide (PUT /v1/decide/rules/{kind}, POST /v1/decide/apply, /understand)
  "lib/decide.ts#saveRule": "approval_rule:manage",
  "lib/decide.ts#applyEdits": "approval_rule:manage",
  "lib/decide.ts#understandWords": "work_item:manage",

  // lib/new-work.ts — New work › Helm's understanding turn (POST /v1/projects/{id}/work/understand)
  "lib/new-work.ts#understand": "assistant:chat",
  // lib/start-card-agents.ts — New work › the start card's agents (POST /v1/projects/{id}/work/staffing,
  // BOSSAPP-1568): a read sent as a POST; the swaps themselves ride on Start (workflow_run:start).
  "lib/start-card-agents.ts#loadStartCardAgents": "project:read",
  // …/work/staffing/judge: the decision model asked and its judgment kept (a write).
  "lib/start-card-agents.ts#judgeStartCardAgents": "workflow_run:start",
};

/** Dispatchers: the first string literal a call passes names the operation. */
export const WRITE_OPS: Readonly<Record<string, Readonly<Record<string, WriteGate>>>> = {
  // app/workflows/delivery-api.ts `post(action, …)` → /api/delivery-workflows → /v1/delivery-workflows/*
  "app/workflows/delivery-api.ts#post": {
    install: "workflow:install", apply: "workflow:publish", create: "workflow:create",
    fork: "workflow:publish", save: "workflow:publish", start: "workflow_run:start",
    advance: "worker:lease", define_step: "workflow:create", schedule: "workflow_schedule:manage",
    schedule_enabled: "workflow_schedule:manage", publish: "workflow:publish", draft: "workflow:create",
    retry_step: "workflow_run:control", skip_step: "workflow_run:control", recheck: "workflow_run:control",
    set_input: "workflow_run:control", prepare_target: "deployment_target:manage",
    start_preview: "preview:manage", stop: "workflow_run:control",
    // A NEW run from one step of a finished one (#512): a start, not a control of the old run.
    rerun_from: "workflow_run:start",
    // The runs list's bulk actions (BOSSAPP-1519, apps/api/app/routers/workflow_run_bulk.py): the
    // preview is workflow_run:read (seeing the runs list needs it); each action its own.
    bulk_preview: "self", bulk_cancel: "workflow_run:control", bulk_rerun: "workflow_run:start",
    bulk_purge: "workflow_run:delete",
  },
  // lib/govern.ts `governWrite(op, …)` → /api/govern → lib/govern-ops.ts (the two previews only read)
  "lib/govern.ts#governWrite": {
    setting: "settings:update", pace: "budget:manage", pace_preview: "self", cap_preview: "self", // budget:read, which opening Govern needs
    monthly_cap: "budget:manage", reconcile: "budget:manage", initiative: "budget:manage",
    limits: "budget:manage", project_limit: "budget:manage", // Govern › Limits (BOSSAPP-807)
  },
  // lib/setup-client.ts `setupWrite(projectId, op, …)` → /api/setup → /v1/setup/*
  "lib/setup-client.ts#setupWrite": {
    checks: "setup:check", repo_token: "github:connect", repo_select: "repository:register",
    repo_app: "github:connect", repo_signin: "github:connect", repo_default: "repository:manage", repo_remove: "repository:manage",
    models: "model_provider:manage", model_catalogue: "model_provider:manage", source_model: "model_provider:manage",
    model_remove: "model_provider:manage", job: "setup:manage", budget: "budget:manage", try: "workflow_run:start",
    decision_key: "model_provider:manage", routing: "setup:manage", routing_catalogue: "model_provider:manage",
    ci_workflows: "github:connect", build_database: "settings:update", build_speed: "settings:update",
    boss_samples: "settings:update", // Setup › Features › BOSS samples (PUT /v1/settings/boss_samples)
    release_hold: "entitlement:manage", embedding_model: "model_provider:manage",
    embedding_model_check: "model_provider:manage", embedding_model_remove: "model_provider:manage",
    agent_capacity: "project:update", claude_credential: "setup:manage",
    // Subscription Sign in (BOSSAPP-769): the same permission as POST /v1/setup/models.
    sign_in_start: "model_provider:manage", sign_in_code: "model_provider:manage",
    sign_in_cancel: "model_provider:manage",
  },
  // lib/improve.ts `improveWrite(op, …)` → /api/improve (lib/improve-ops.ts)
  "lib/improve.ts#improveWrite": {
    switch: "telemetry:manage", weights: "telemetry:manage", collector_url: "telemetry:manage",
    mask_words: "telemetry:manage", rotate: "telemetry:manage", forget: "telemetry:manage",
    share_run: "telemetry:share", backfill: "system:operate", experiment: "improvement:manage",
    experiment_stop: "improvement:manage", experiment_promote: "improvement:manage",
    feedback: "feedback:submit", prompt_shown: "feedback:submit", checkin: "feedback:submit",
  },
  // lib/self-fix.ts `selfFixWrite(op, …)` → /api/self-fix (lib/self-fix-ops.ts); every one is
  // improvement:manage at the API (apps/api/app/routers/self_fix.py). Approval is not here.
  "lib/self-fix.ts#selfFixWrite": {
    start: "improvement:manage", cancel: "improvement:manage", settings: "improvement:manage",
    preview: "improvement:manage", edit_preview: "improvement:manage", send: "improvement:manage",
    fork: "improvement:manage", remove: "improvement:manage", remove_all: "improvement:manage",
  },
  // app/observability/obs-write.ts `obsWrite(path, …)`
  "app/observability/obs-write.ts#obsWrite": {
    "/v1/observability-suite/recommend": "observability:read",
    "/v1/observability/stack/deploy": "observability:manage",
    "/v1/observability-suite/health-check": "observability:manage",
    "/v1/observability/apps/": "observability:manage",
    // The rule sheet: the PromQL dry run is a read (observability:read, which opening Observability
    // needs); PUT /v1/alert-rules/{id}/notify is a change.
    "/v1/alert-rules/preview": "self",
    "/v1/alert-rules/": "observability:manage",
    // The incident card's "Tell reporters": POST …/incidents/{id}/tell-reporters.
    "/v1/reliability/incidents/": "reliability:respond",
    // The work tree (lib/work-items.ts, BOSSAPP-830): every change to the graph.
    "/v1/work-items": "work_item:manage",
    // Status cards (lib/work-ux.ts, BOSSAPP-883): add a card, refresh one.
    "/v1/status-cards": "work_item:manage",
    "/v1/status-cards/": "work_item:manage",
    // A work item's documents (lib/documents.ts, BOSSAPP-874).
    "/v1/documents": "work_item:manage",
    // The person's own inbox read state and snoozes (lib/inbox.ts, BOSSAPP-875).
    "/v1/inbox/": "work_item:read",
    // A typed question's Send answer / Decline (app/typed-form-ui.tsx, BOSSAPP-832); "Approve +
    // always allow" on a tool-call Ask card (app/always-allow-ui.tsx, BOSSAPP-817).
    "/v1/decisions/": "decision:approve",
    // Dev autonomy (lib/autonomy.ts, BOSSAPP-1441).
    "/v1/autonomy/org-policy": "org:update",
    "/v1/autonomy/policy": "autonomy:manage",
    "/v1/autonomy/decided/": "decision:approve",
    // The Infra Agent's storage incident (lib/infra-storage.ts, BOSSAPP-1156, BOSSAPP-1415).
    "/v1/infra/storage/incidents/": "instance:manage",
    "/v1/infra/storage/clean": "instance:manage",
    "/v1/infra/storage/rules": "instance:manage",
    // An agent's proposed secret: the person types the value and stores it
    // (app/secret-proposal-card.tsx, BOSSAPP-871; secret:manage @ the decision).
    "/v1/secret-proposals/": "secret:manage",
    // Govern › Limits › Budgets by agent or workflow (app/govern/scoped-budgets.tsx, BOSSAPP-863):
    // add and remove a scoped budget (budget:manage at org).
    "/v1/budget-policies/scoped": "budget:manage",
    "/v1/budget-policies/scoped/": "budget:manage",
    // Govern › More › Pilot metrics (app/govern/pilot-metrics.tsx, BOSSAPP-1292): the typed-in
    // before-numbers (budget:manage at org).
    "/v1/pilot-metrics/baseline": "budget:manage",
    // Skills & MCP › Rules (lib/tool-policies.ts, BOSSAPP-815): the simulate box is a read.
    "/v1/tool-policies/simulate": "mcp_server:read",
    "/v1/tool-policies": "mcp_server:review",
    // Skills & MCP › Rules › Skill access (lib/skill-policies.ts, BOSSAPP-890): simulate reads.
    "/v1/skill-policies/simulate": "skill:read",
    "/v1/skill-policies": "skill:manage",
    // Setup › Advanced › Several accounts per provider (lib/subscription-pools.ts, BOSSAPP-886).
    "/v1/subscription-pools": "entitlement:manage",
    // Ticket systems (lib/tickets.ts, BOSSAPP-1047): connect/test/settings/webhook; a person's own
    // sign-in (oauth/start/load, oauth/me) is connection:use_own, checked by the helper's gate.
    "/v1/ticket-systems": "integration:manage",
    "/v1/ticket-systems/": "integration:manage",
    // Setup › Confluence (lib/docs-connections.ts, BOSSAPP-1384); the sync press is knowledge:manage.
    "/v1/docs-connections": "integration:manage",
    "/v1/docs-connections/sync": "knowledge:manage",
    // Setup › Events (lib/intake.ts, P9a-7): connect, replay and the Slack chat endpoint; each
    // helper's own gate (registered above) is what the screens check.
    "/v1/intake/connections": "integration:manage",
    "/v1/intake/events/replay": "integration:manage",
    "/v1/chat/endpoints": "integration:manage",
    "/v1/chat/links/": "self",
    // Setup › Advanced › Gateways (lib/llm-gateways.ts, BOSSAPP-887).
    "/v1/llm-gateways": "model_provider:manage",
    // Activity › Feedback › Reflection (lib/reflection.ts, BOSSAPP-888).
    "/v1/reflection/": "agent:update",
    // Activity › Feedback (lib/agent-feedback.ts, BOSSAPP-889): a person closes a record.
    "/v1/agent-feedback/": "agent:update",
    // Govern › Where people decide (lib/decide.ts).
    "/v1/decide/rules/": "approval_rule:manage",
    "/v1/decide/apply": "approval_rule:manage",
    "/v1/decide/understand": "work_item:manage",
    "/v1/decide/replay": "self",
  },
};

/** Components that write inline (apiWrite / runPress in the file itself): what their presses need. */
export const INLINE_WRITES: Readonly<Record<string, readonly WriteGate[]>> = {
  "app/agent-quick-create.tsx": ["agent:publish"],                 // POST /v1/agent-studio/templates/{id}/install
  "app/prd-iteration.tsx": ["decision:approve"],                   // POST /v1/decisions/{id}/prd-iteration/messages|approve
  "app/agent-ui.tsx": ["assistant:chat"],                          // /api/agent-thread, /api/agent clear
  "app/agents/create-wizard.tsx": ["agent:deploy"],               // POST /v1/agents/{role}/deployments and …/triggers
  "app/agents/crew-bundles-card.tsx": ["agent:publish"],           // POST /v1/agency-crews/{bundle_id}/install (BOSSAPP-1548)
  "app/agents/connected-tool-search.tsx": ["assistant:chat"],      // POST /api/agent-chat (mode connected_read)
  "app/agents/roster-bulk.tsx": ["agent:update"],                 // POST /v1/agents/roster-bulk
  "app/agents/template-agent-form.tsx": ["agent:publish"],        // POST /v1/agent-templates/{id}/agents (BOSSAPP-1565)
  "app/agents-on-this.tsx": ["work_item:manage"],                  // POST /v1/projects/{id}/agents
  "app/app-data/screen.tsx": ["project:update"],                   // POST /v1/apps/{app}/data/{import,rows/...}
  "app/build-home.tsx": ["project:create", "workflow_run:start"],  // POST /api/factory/{attachments,launch}
  "app/builder/chat-plan.tsx": ["assistant:chat"],                 // POST /v1/builder/threads/*
  "app/builder/element-select.tsx": ["preview:manage"],            // POST /v1/element-select/apply
  "app/builder/field-acl.tsx": ["project:update"],                 // POST/PUT /v1/field-acl/apps*
  "app/builder/freeze-paths.tsx": ["settings:update"],             // POST /v1/freeze-paths*
  "app/builder/live-rules.tsx": ["policy:manage"],                 // POST /v1/live-action-rules*
  "app/builder/preview-share.tsx": ["preview:manage"],             // POST /v1/preview-shares*
  "app/builder/project-suite.tsx": ["project:update"],             // PUT/POST /v1/projects/{id}/suite/*
  "app/builder/tenant-handoff.tsx": ["self"],                      // POST /v1/tenant-handoff (@authenticated)
  "app/default-agent-picker.tsx": ["work_item:manage"],            // POST /v1/projects/{id}/agents
  "app/ask-boss-hero.tsx": ["workflow:publish", "workflow_run:start", "discovery:create"], // apply, /api/builds, /api/discoveries
  "app/delivery-workflows-ui.tsx": ["workflow_schedule:manage", "workflow:create", "deployment:create", "deployment_target:manage"],
  "app/design-system/screen.tsx": ["org:update", "project:create"], // PUT /v1/workspaces/{id}/design-system, POST …/apps
  "app/factory/legacy-build-parts.tsx": ["deployment:create", "deployment_target:manage"], // /api/app-deploy, retire
  "app/memory-ui.tsx": ["memory:manage"],                          // POST /v1/memory/{id}/{forget|review}
  "app/models/compare.tsx": ["model_provider:manage"],             // POST /v1/model-compares
  "app/playground/screen.tsx": ["assistant:chat"],                 // POST /v1/playground/runs
  "app/projects/tab-settings.tsx": ["work_item:manage"],           // POST /api/project-agents
  "app/prompts/promote.tsx": ["agent:create"],                     // POST /v1/prompts*
  "app/provider-terms/screen.tsx": ["model_provider:manage"],      // POST /v1/provider-terms/*
  "app/run-report-ui.tsx": ["workflow_run:control", "workflow:publish"], // POST …/report, apply
  "app/sandboxes-ui.tsx": ["sandbox:exec"],                        // POST /v1/sandboxes/{id}/exec
  "app/settings/residency-pin.tsx": ["project:update"],            // PUT/DELETE /v1/projects/{id}/residency-pins/{app}
  "app/setup/capacity-row.tsx": ["entitlement:manage"],            // /v1/entitlements/…
  "app/skills/import-sheet.tsx": ["skill:manage"],                 // POST /v1/agent-studio/agency-skills/{slug}/install
  "app/skills/skill-drawer.tsx": ["skill:manage", "agent_ability:assign"], // /api/skills enable/disable/delete, assign
  "app/skills/skill-history.tsx": ["skill:manage", "skill:invoke"], // /api/skill-supply restore/publish/cases/grade, run_tests
  "app/skills/skill-source-import.tsx": ["skill:manage"],         // /api/skill-supply preview_source/import_source
  "app/skills/youtube-connection.tsx": ["integration:manage"],     // /v1/channels/youtube/*
  "app/workflows/captain-can-run-it.tsx": ["agent_ability:assign"], // /api/skills assign → POST /v1/role-skills
  "app/workflows/editor/define-step-modal.tsx": ["workflow:create"], // custom-steps POST/PATCH
  "app/workflows/editor/inspector/workflow-settings.tsx": ["workflow:publish"], // apply
  "app/workflows/new-project-composer.tsx": ["work_item:manage"],  // POST /v1/projects/{id}/agents
  "app/workforce-ui.tsx": ["agent:update"],                        // PUT/DELETE /v1/console/v2/org/{agent}, POST …/org/takeover
  "components/v2/AgentChat.tsx": ["assistant:chat"],               // POST /v1/engine/agent/chat
  "components/v2/AutonomyControl.tsx": ["approval_rule:manage"],   // POST /v1/console/v2/autonomy
  "components/v2/DeployControls.tsx": ["deployment:create", "deployment_target:manage"],
  "components/v2/LaunchModal.tsx": ["meeting:convene"],            // POST /v1/meetings/prd
};
