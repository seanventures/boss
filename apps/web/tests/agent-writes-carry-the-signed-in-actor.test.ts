/**
 * Every console write to an agent is made as the signed-in member — never a literal actor.
 *
 * THE INCIDENT. The Create-agent wizard (Agents page and Agent Studio) posted `actor: "vp_agents"`
 * for the Studio definition, version, validate and publish. On an authed install the console's
 * key is bound to the principal 'ceo', and 'vp_agents' does not carry 'ceo' in its role_keys, so
 * require_authenticated_actor_binding refused every one of them with 403 — after POST /v1/roles
 * had already committed, leaving an orphan role per attempt. Grants from the agent page and the
 * workflow builder sent the literal 'executive_console', so the audit trail named the console
 * instead of the person.
 *
 * THE RULE, FOR THE WHOLE CLASS. A file that writes an agent — the agent resource, its skill or
 * MCP grants, Agent Studio, or the skills proxy that grants — takes the actor from the page and
 * passes it through. This scan FINDS those files by what they call (so a new screen is covered
 * the day it is written), checks the list against the reviewed one below (so the set cannot
 * shrink or grow unnoticed), and fails on any literal actor in any of them.
 */
import { readdirSync, statSync } from "node:fs";
import { join, relative } from "node:path";

import { describe, expect, it } from "vitest";

import { codeOnly } from "./_helpers/source";

const ROOT = process.cwd();

/** What makes a file an AGENT WRITER: it reaches one of these. */
const AGENT_WRITE_SURFACE = [
  /\/v1\/roles["'`?]/,            // register a role (and its list read)
  /\/v1\/role-skills/,            // give / take a skill
  /\/v1\/role-mcp-servers/,       // give / take an MCP server
  /\/v1\/agents\b/,               // the agent resource: create, edit, delete
  /\/v1\/agent-studio\//,         // Studio profile writes
  /["'`]\/api\/skills["'`]/,      // the skills proxy, which also grants
  /\/v1\/kit\//,                  // Skills & MCP's Kit: holders, Apply recommended
  /["'`]\/api\/kit["'`]/,         // its proxy
  /["'`]\/api\/mcp["'`]/,         // the MCP proxy, which grants a server to an agent
  /from "(\.\.\/)+lib\/agents"|from "\.\/lib\/agents"|from "\.\/agents"/,
  /from "\.\/agent-studio-actions"/,
  /from "\.\.\/lib\/agent-wizard"/,
];

/** Every console file that writes an agent today, reviewed. A new one must be added here — and
 *  pass the same check — rather than slip in unreviewed. */
const KNOWN_AGENT_WRITERS = [
  "app/agent-detail-ui.tsx",
  // Agent Studio's agent half, moved onto the agent's page (Profile: Test) and the Agents
  // area's Panels view (Run). The wizard is gone: New agent is app/agent-quick-create.tsx.
  "app/agent-profile-ui.tsx",
  "app/agent-quick-create.tsx",
  "app/agent-studio-actions.ts",
  // Agent World: the passport, persona, lifecycle and card client; the live-presence poll (a
  // read of /v1/agents/live); and the share-card image route (reads only).
  "app/api/agent-card/[role]/route.tsx",
  "app/api/agent/route.ts",
  "app/api/skills/route.ts",
  // The 'Give <skill> to <captain>' grant on a workflow step row (moved out of
  // delivery-workflows-ui.tsx, which no longer writes agents itself).
  "app/workflows/captain-can-run-it.tsx",
  // Skills & MCP (the Kit): the proxies and the one client that give abilities and servers to
  // agents (PUT holders, Apply recommended, a server's Agents), and the skill drawer's grants.
  "app/api/kit/route.ts",
  "app/api/mcp/route.ts",
  "lib/kit-api.ts",
  "app/skills/skill-drawer.tsx",
  "lib/agent-studio.ts",
  "lib/agent-world.ts",
  // The Passport's Loadout: an agent's instructions, its prompt preview and skills-from-a-file.
  "lib/agent-instructions.ts",
  "lib/agents-live.ts",
  // Agents › Live's one read (/v1/agents/live-board): a GET, no actor, no write.
  "lib/agents-live-board.ts",
  "lib/agents.ts",
  // Agent World's one resolver: it only READS /v1/agents/identities (no actor, no write), but
  // it names the agent resource, so it is listed and held to the same rule.
  "lib/agent-identity.ts",
  // Agents › Organization (org-view spec §4.6): `Move to…`, `Give` and `Give recommended` go
  // through lib/agents and the Kit with the signed-in actor they are handed; the org board
  // client only READS /v1/agents/org-board. The Activity client only READS /v1/agents/activity.
  "app/agents/org-actions.ts",
  // Roster › Agent or bot: createAgent, then deploy and a trigger, as the signed-in actor.
  "app/agents/create-wizard.tsx",
  // The Passport's Loadout grants (Give/Remove a skill or MCP server, holders): lib/agents and
  // the Kit, with the signed-in actor the Passport hands it.
  "app/skills/agent-abilities.tsx",
  // The read gate (lib/identity/read-gates.ts) names /api/kit and /api/mcp in its table of
  // proxies it judges GETs for; it sends nothing itself, so it carries no actor to check.
  "lib/identity/read-gates.ts",
  // Setup › Events (P9a-7): an agent's event rules (its triggers of kind intake) and the
  // would-match preview, sent with the signed-in actor Setup hands the Events screens.
  "lib/intake.ts",
  "lib/agents-org-board.ts",
  "lib/agents-activity.ts",
  // AP-P3 Agent Platform Console (BOSSAPP-1054): files touching /v1/agents
  // carry the signed-in actor through apiWrite (never a literal actor).
  "lib/agent-platform.ts",
  "app/agents/passport-endpoints.tsx",
  "app/agents/roster-bulk.tsx",
  "app/govern/scoped-budgets.tsx",
  "app/skills/tool-rules.tsx",
  // A new agent from an Agency template (BOSSAPP-1565): POST /v1/agent-templates/{id}/agents
  // with the actor the Roster hands the form.
  "app/agents/template-agent-form.tsx",
  // Skills › Import › Agency library: installs an agency skill through /v1/agent-studio, with
  // the signed-in actor the Kit hands the sheet.
  "app/skills/import-sheet.tsx",
];

/** Builds the bodies the writers above send, so it is held to the same rule. */
const BODY_BUILDERS = ["lib/agent-wizard.ts"];

/** Files that write agents AND other things owned elsewhere. Only their agent write sites are
 *  held to this rule here; the rest of the file belongs to its own area's checks. */
const SHARED: Record<string, string> = {};

/** A literal identity in place of the signed-in one, in any of the shapes it has taken. */
const LITERAL_ACTOR = [
  /\bactor\s*:\s*["'`][a-z_]+["'`]/,          // { actor: "vp_agents" }
  /\bactor\s*=\s*["'`][a-z_]+["'`]/,          // function f(actor = "ceo")
  /\bactor\s*\?\?\s*["'`][a-z_]+["'`]/,       // body.actor ?? "executive_console"
  /\bactor\s*\|\|\s*["'`][a-z_]+["'`]/,       // actor || "operator"
  /\bactor=["'][a-z_]+["']/,                  // <X actor="executive_console" />
  /\bowner\s*:\s*["'`]vp_agents["'`]/,        // owner: "vp_agents"
  /["'`]vp_agents["'`]/,                      // the literal that 403'd, anywhere at all
];

function literalActors(code: string): string[] {
  return LITERAL_ACTOR.map((pattern) => code.match(pattern)?.[0]).filter(Boolean) as string[];
}

/** The text of each agent write in a shared file: from where it names the agent surface to the
 *  end of the request it builds (a request body follows its URL within a few lines). */
function writeSites(code: string): string {
  const sites: string[] = [];
  for (const pattern of AGENT_WRITE_SURFACE) {
    const global = new RegExp(pattern.source, "g");
    for (const m of code.matchAll(global)) sites.push(code.slice(m.index ?? 0, (m.index ?? 0) + 600));
  }
  return sites.join("\n");
}

function sourceFiles(dir: string): string[] {
  const out: string[] = [];
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) out.push(...sourceFiles(path));
    else if (/\.(ts|tsx)$/.test(name) && !name.endsWith(".d.ts")) out.push(path);
  }
  return out;
}

const writers = ["app", "lib", "components"]
  .flatMap((dir) => sourceFiles(join(ROOT, dir)))
  .map((path) => ({ rel: relative(ROOT, path), code: codeOnly(path) }))
  .filter(({ code }) => AGENT_WRITE_SURFACE.some((pattern) => pattern.test(code)));

describe("agent writes carry the signed-in actor", () => {
  it("the set of files that write agents is the reviewed one", () => {
    expect(writers.map((w) => w.rel).sort()).toEqual([...KNOWN_AGENT_WRITERS].sort());
  });

  it.each(KNOWN_AGENT_WRITERS)("%s sends no literal actor", (rel) => {
    const file = writers.find((w) => w.rel === rel);
    expect(file, `${rel} no longer writes agents; take it off the list`).toBeDefined();
    const hits = literalActors(rel in SHARED ? writeSites(file!.code) : file!.code);
    expect(hits, `${rel} names an actor instead of passing the signed-in one`).toEqual([]);
  });

  it.each(BODY_BUILDERS)("%s builds no body with a literal actor", (rel) => {
    expect(literalActors(codeOnly(join(ROOT, rel)))).toEqual([]);
  });

  it("a shared file is still found by its agent write, so the window check has work to do", () => {
    for (const rel of Object.keys(SHARED)) {
      const file = writers.find((w) => w.rel === rel);
      expect(file && writeSites(file.code).length, rel).toBeGreaterThan(0);
    }
  });

  it("the agent screens are handed the signed-in actor by the page", () => {
    const page = codeOnly(join(ROOT, "app/page.tsx"));
    expect(page).toMatch(/<WorkforceArea[^>]*actor=\{activeActorId\}/);
    // And the Agents area hands it on to every screen inside it that writes.
    const area = codeOnly(join(ROOT, "app/workforce-ui.tsx"));
    expect(area).toMatch(/<AgentDetail[^>]*actor=\{actor\}/);
    expect(area).toMatch(/<AgentQuickCreate[^>]*actor=\{actor\}/);
    expect(area).toMatch(/<PanelsView[^>]*actor=\{actor\}/);
    expect(codeOnly(join(ROOT, "app/agent-detail-ui.tsx"))).toMatch(/<AgentProfile[^>]*actor=\{actor\}/);
  });
});
