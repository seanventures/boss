/**
 * NO NATIVE <select> OUTSIDE AN EXPLICIT ALLOW-LIST (re-walk 5, R4-9: Setup still drew ten
 * browser selects — the OS's white list on a dark console, raw values as the words — after Runs,
 * the start form, Secrets and Deploys had moved to the console's picker).
 *
 * Every choice is components/pick-select.tsx PickSelect. The files below still hold a native
 * select, each with its reason; the list may only SHRINK: a new native select anywhere else
 * fails here, and a file that no longer has one must leave the list. Setup, Runs, the start form,
 * Secrets and Deploys are never on it. The Secrets sheet draws no bare checkbox either: its
 * "Use as an HTTP auth header" box is form-kit's CheckRow, which globals.css draws.
 */
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const ROOT = process.cwd();

const ALLOWED: Record<string, string> = {
  "app/(auth)/claim/claim.tsx": "Older console screen: not yet on PickSelect",
  "app/agent-detail-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/agent-ops/autonomy-panel.tsx": "Older console screen: not yet on PickSelect",
  "app/agent-process-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/agent-quick-create.tsx": "Older console screen: not yet on PickSelect",
  "app/agents-on-this.tsx": "Older console screen: not yet on PickSelect",
  "app/agents/face-picker.tsx": "Agent world forms: not yet on PickSelect",
  "app/agents/org-drift.tsx": "Agent world forms: not yet on PickSelect",
  "app/agents/passport-triggers.tsx": "Agent world forms: not yet on PickSelect",
  "app/agents/roster-bulk.tsx": "Agent world forms: not yet on PickSelect",
  "app/agents/template-agent-form.tsx": "Agent world forms: not yet on PickSelect",
  "app/always-allow-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/app-data/screen.tsx": "Older console screen: not yet on PickSelect",
  "app/ask-boss-hero.tsx": "Older console screen: not yet on PickSelect",
  "app/build-home.tsx": "Older console screen: not yet on PickSelect",
  "app/builder/field-acl.tsx": "App builder forms: not yet on PickSelect",
  "app/builder/freeze-paths.tsx": "App builder forms: not yet on PickSelect",
  "app/builder/publish-audience.tsx": "App builder forms: not yet on PickSelect",
  "app/changes/[projectId]/[number]/local-review.tsx": "Change review panes: not yet on PickSelect",
  "app/changes/[projectId]/[number]/review-panes.tsx": "Change review panes: not yet on PickSelect",
  "app/code-tasks-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/default-agent-picker.tsx": "Older console screen: not yet on PickSelect",
  "app/delivery-workflows-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/deploy-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/events/connect-slack.tsx": "Events rules and connectors: not yet on PickSelect",
  "app/events/connect-teams.tsx": "Events rules and connectors: not yet on PickSelect",
  "app/events/rules.tsx": "Events rules and connectors: not yet on PickSelect",
  "app/events/stream.tsx": "Events rules and connectors: not yet on PickSelect",
  "app/factory/change-it.tsx": "Build cockpit and legacy build parts: not yet on PickSelect",
  "app/factory/legacy-build-parts.tsx": "Build cockpit and legacy build parts: not yet on PickSelect",
  "app/factory/links-sheet.tsx": "Build cockpit and legacy build parts: not yet on PickSelect",
  "app/factory/logs-drawer.tsx": "Build cockpit and legacy build parts: not yet on PickSelect",
  "app/factory/security/app-security.tsx": "Build cockpit and legacy build parts: not yet on PickSelect",
  "app/focused-agents-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/github-operations-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/govern/control-board.tsx": "Govern tabs: not yet on PickSelect",
  "app/govern/decide-tab.tsx": "Govern tabs: not yet on PickSelect",
  "app/govern/forecast-card.tsx": "Govern tabs: not yet on PickSelect",
  "app/govern/pilot-metrics.tsx": "Govern tabs: not yet on PickSelect",
  "app/govern/reconciliation-card.tsx": "Govern tabs: not yet on PickSelect",
  "app/govern/rules-book-tab.tsx": "Govern tabs: not yet on PickSelect",
  "app/govern/scoped-budgets.tsx": "Govern tabs: not yet on PickSelect",
  "app/govern/self-fix-tab.tsx": "Govern tabs: not yet on PickSelect",
  "app/identity/agents/agents-screen.tsx": "Identity screens: their own form kit, migrated with the identity redesign (BOSSAPP-1394)",
  "app/identity/app-sign-in/app-sign-in.tsx": "Identity screens: their own form kit, migrated with the identity redesign (BOSSAPP-1394)",
  "app/identity/audit/audit-screen.tsx": "Identity screens: their own form kit, migrated with the identity redesign (BOSSAPP-1394)",
  "app/identity/groups/[id]/group.tsx": "Identity screens: their own form kit, migrated with the identity redesign (BOSSAPP-1394)",
  "app/identity/groups/group-sheets.tsx": "Identity screens: their own form kit, migrated with the identity redesign (BOSSAPP-1394)",
  "app/identity/people/people-list.tsx": "Identity screens: their own form kit, migrated with the identity redesign (BOSSAPP-1394)",
  "app/identity/roles/[id]/role-editor.tsx": "Identity screens: their own form kit, migrated with the identity redesign (BOSSAPP-1394)",
  "app/identity/seats/seats-screen.tsx": "Identity screens: their own form kit, migrated with the identity redesign (BOSSAPP-1394)",
  "app/identity/service-accounts/people-pick.tsx": "Identity screens: their own form kit, migrated with the identity redesign (BOSSAPP-1394)",
  "app/identity/service-accounts/service-accounts.tsx": "Identity screens: their own form kit, migrated with the identity redesign (BOSSAPP-1394)",
  "app/identity/sign-in/provider-sync.tsx": "Identity screens: their own form kit, migrated with the identity redesign (BOSSAPP-1394)",
  "app/infra/add-server.tsx": "Infra sheets other than Secrets/Deploys: not yet on PickSelect",
  "app/infra/add-sheets.tsx": "Infra sheets other than Secrets/Deploys: not yet on PickSelect",
  "app/infra/ci-sheet.tsx": "Infra sheets other than Secrets/Deploys: not yet on PickSelect",
  "app/infra/cloud-accounts.tsx": "Infra sheets other than Secrets/Deploys: not yet on PickSelect",
  "app/infra/cloud-capacity.tsx": "Infra sheets other than Secrets/Deploys: not yet on PickSelect",
  "app/infra/cloud-changes.tsx": "Infra sheets other than Secrets/Deploys: not yet on PickSelect",
  "app/infra/cloud-resources.tsx": "Infra sheets other than Secrets/Deploys: not yet on PickSelect",
  "app/infra/deploy-sheet.tsx": "Infra sheets other than Secrets/Deploys: not yet on PickSelect",
  "app/infra/host-drawer.tsx": "Infra sheets other than Secrets/Deploys: not yet on PickSelect",
  "app/infra/rules-sheet.tsx": "Infra sheets other than Secrets/Deploys: not yet on PickSelect",
  "app/infra/storage-card.tsx": "Infra sheets other than Secrets/Deploys: not yet on PickSelect",
  "app/infra/target-drawer.tsx": "Infra sheets other than Secrets/Deploys: not yet on PickSelect",
  "app/infra/target-sheet.tsx": "Infra sheets other than Secrets/Deploys: not yet on PickSelect",
  "app/knowledge/graph-view.tsx": "Knowledge Graph tools: not yet on PickSelect",
  "app/knowledge/kg-documents.tsx": "Knowledge Graph tools: not yet on PickSelect",
  "app/knowledge/kg-dq-platform.tsx": "Knowledge Graph tools: not yet on PickSelect",
  "app/knowledge/kg-setup.tsx": "Knowledge Graph tools: not yet on PickSelect",
  "app/knowledge/rules-review.tsx": "Knowledge Graph tools: not yet on PickSelect",
  "app/meeting-room-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/metatron-captain-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/multirepo/parts.tsx": "Multi-repo forms: not yet on PickSelect",
  "app/multirepo/project-repos.tsx": "Multi-repo forms: not yet on PickSelect",
  "app/observability/add-tools-sheet.tsx": "Observability sheets: not yet on PickSelect",
  "app/observability/alerts.tsx": "Observability sheets: not yet on PickSelect",
  "app/observability/connect-sheet.tsx": "Observability sheets: not yet on PickSelect",
  "app/observability/notify.tsx": "Observability sheets: not yet on PickSelect",
  "app/observability/routing.tsx": "Observability sheets: not yet on PickSelect",
  "app/observability/rule-builder.tsx": "Observability sheets: not yet on PickSelect",
  "app/observability/scorecards.tsx": "Observability sheets: not yet on PickSelect",
  "app/observability/silence-sheet.tsx": "Observability sheets: not yet on PickSelect",
  "app/page.tsx": "Older console screen: not yet on PickSelect",
  "app/phase3-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/pipeline-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/projects/publish-sheet.tsx": "Project tabs other than Runs and the start form: not yet on PickSelect",
  "app/projects/tab-findings.tsx": "Project tabs other than Runs and the start form: not yet on PickSelect",
  "app/projects/tab-settings.tsx": "Project tabs other than Runs and the start form: not yet on PickSelect",
  "app/projects/ticket-import.tsx": "Project tabs other than Runs and the start form: not yet on PickSelect",
  "app/projects/ticket-system-settings.tsx": "Project tabs other than Runs and the start form: not yet on PickSelect",
  "app/projects/watch-app.tsx": "Project tabs other than Runs and the start form: not yet on PickSelect",
  "app/projects/work-tree.tsx": "Project tabs other than Runs and the start form: not yet on PickSelect",
  "app/skills/add-mcp-sheet.tsx": "Skills & MCP sheets: not yet on PickSelect",
  "app/skills/import-sheet.tsx": "Skills & MCP sheets: not yet on PickSelect",
  "app/skills/mcp-agent-setup.tsx": "Skills & MCP sheets: not yet on PickSelect",
  "app/skills/mcp-drawer.tsx": "Skills & MCP sheets: not yet on PickSelect",
  "app/skills/mcp-sync.tsx": "Skills & MCP sheets: not yet on PickSelect",
  "app/skills/skill-access-rules.tsx": "Skills & MCP sheets: not yet on PickSelect",
  "app/skills/skill-drawer.tsx": "Skills & MCP sheets: not yet on PickSelect",
  "app/skills/tool-rules.tsx": "Skills & MCP sheets: not yet on PickSelect",
  "app/stack-deploy-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/start-project/add-project-plan.tsx": "Add a project forms: not yet on PickSelect",
  "app/start-project/import-repo.tsx": "Add a project forms: not yet on PickSelect",
  "app/start-project/sample-gallery.tsx": "Add a project forms: not yet on PickSelect",
  "app/tickets/ticket-parts.tsx": "Older console screen: not yet on PickSelect",
  "app/validation/ruleset-editor.tsx": "Older console screen: not yet on PickSelect",
  "app/work-orchestration-ui.tsx": "Older console screen: not yet on PickSelect",
  "app/workflows/define-step-form.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workflows/editor/inspector/block-settings.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workflows/editor/inspector/failure-settings.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workflows/editor/inspector/input-source.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workflows/editor/inspector/step-inspector.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workflows/editor/inspector/structure-settings.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workflows/editor/inspector/workflow-settings.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workflows/flow/flow-lane.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workflows/library.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workflows/marketplace.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workflows/new-project-composer.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workflows/pipeline-view.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workflows/talks-to.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workflows/typed-decision-branch-editor.tsx": "Workflow editor and library forms: not yet on PickSelect",
  "app/workforce-ui.tsx": "Older console screen: not yet on PickSelect",
  "components/v2/templates/compose-sheet.tsx": "v2 template sheets: not yet on PickSelect",
  "components/v2/templates/setup-sheet.tsx": "v2 template sheets: not yet on PickSelect",
  "components/v2/templates/template-sheet.tsx": "v2 template sheets: not yet on PickSelect",
};

/** Screens the walks covered: never allowed a native select. */
const NEVER = [/^app\/setup\//, /^app\/projects\/tab-runs\.tsx$/, /^app\/projects\/new-work\.tsx$/, /^app\/infra\/secrets-sheet\.tsx$/,
               /^app\/infra\/deploys\.tsx$/, /^components\/v2\/templates\/stack-warning\.tsx$/, /^app\/projects\/repo\//];

function files(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    if (name === "node_modules" || name.startsWith(".")) continue;
    const p = join(dir, name);
    if (statSync(p).isDirectory()) files(p, out);
    else if (/\.(ts|tsx)$/.test(name)) out.push(p);
  }
  return out;
}
/** JSX with comments taken out, so "never a native <select>" in a comment is not one. */
const code = (src: string) => src.replace(/\{\/\*[\s\S]*?\*\/\}/g, "").replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
const hasSelect = (src: string) => /<select[\s>]/.test(code(src));

const withSelect = ["app", "components"].flatMap((d) => files(join(ROOT, d)))
  .filter((f) => hasSelect(readFileSync(f, "utf8"))).map((f) => f.slice(ROOT.length + 1)).sort();

describe("no native <select> outside the allow-list (R4-9)", () => {
  it("every file with a native select is on the list, with a reason", () => {
    expect(withSelect.filter((f) => !(f in ALLOWED))).toEqual([]);
    for (const [f, why] of Object.entries(ALLOWED)) expect(why.length, f).toBeGreaterThan(10);
  });
  it("the list only shrinks: a file without a native select leaves it", () => {
    expect(Object.keys(ALLOWED).filter((f) => !withSelect.includes(f))).toEqual([]);
  });
  it("Setup, Runs, the start form, Secrets, Deploys and Repo are never on it", () => {
    expect(Object.keys(ALLOWED).filter((f) => NEVER.some((re) => re.test(f)))).toEqual([]);
    expect(withSelect.filter((f) => NEVER.some((re) => re.test(f)))).toEqual([]);
  });
  it("the guard sees a select and ignores one in a comment", () => {
    expect(hasSelect('<select value="a">')).toBe(true);
    expect(hasSelect("/** never a native <select> here */")).toBe(false);
    expect(hasSelect("{/* <select> */}")).toBe(false);
  });
});

describe("the Secrets sheet draws no bare checkbox", () => {
  it("its checkbox is CheckRow, and CheckRow's box is drawn by the console (not the browser's)", () => {
    const sheet = code(readFileSync(join(ROOT, "app/infra/secrets-sheet.tsx"), "utf8"));
    expect(sheet).not.toMatch(/type=["']checkbox["']/);
    expect(sheet).toMatch(/<CheckRow[\s\S]*?Use as an HTTP auth header/);
    const css = readFileSync(join(ROOT, "app/globals.css"), "utf8");
    const rule = /\.check-row input\[type="checkbox"\] \{[^}]*appearance: none[^}]*\}/.exec(css);
    expect(rule, "the CheckRow box is drawn").not.toBeNull();
    expect(css).toMatch(/\.check-row input\[type="checkbox"\]:checked \{[^}]*var\(--accent\)/);
    expect(css).toMatch(/\.check-row input\[type="checkbox"\]:focus-visible/);
  });
});
