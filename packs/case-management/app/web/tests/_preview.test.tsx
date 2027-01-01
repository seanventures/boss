/** Not a check — a rendering harness, so each screen can be LOOKED AT at 375, 768 and 1280 px
 *  before it ships. Opt-in: CASE_PREVIEW_OUT=/tmp/case-preview vitest run tests/_preview.test.tsx
 *  writes one self-contained HTML file per screen (the seeded mock, the pack's own CSS). */
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it } from "vitest";

import { AlertQueue } from "../components/alert-queue";
import { CaseWorkspace } from "../components/case-workspace";
import { Dashboard } from "../components/dashboard";
import { EvidencePreview } from "../components/evidence-preview";
import { QaSampling } from "../components/qa-sampling";
import { SarEditor } from "../components/sar-editor";
import { Shell } from "../components/shell";
import { mockCaseApi } from "../lib/api/mock";
import { button, click, mount } from "./_render";

const out = process.env.CASE_PREVIEW_OUT;
const css = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "../app/globals.css"), "utf8");

async function snap(name: string, user: string, ui: React.ReactNode, then?: (el: HTMLElement) => Promise<void>) {
  const el = await mount(<Shell active="/">{ui}</Shell>, mockCaseApi({ user }));
  if (then) await then(el);
  mkdirSync(out!, { recursive: true });
  writeFileSync(join(out!, `${name}.html`), `<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><style>${css}</style><body>${el.innerHTML}</body></html>`);
}

describe.runIf(!!out)("screen previews", () => {
  it("writes every screen", async () => {
    await snap("queue", "u-analyst-1", <AlertQueue />);
    await snap("case", "u-investigator-1", <CaseWorkspace caseId="CASE-2026-0042" />);
    await snap("decision", "u-investigator-1", <CaseWorkspace caseId="CASE-2026-0042" />, (el) => click(button(el, "Propose decision")));
    await snap("sar", "u-mlro-1", <SarEditor caseId="CASE-2026-0042" />);
    await snap("evidence", "u-auditor-1", <EvidencePreview caseId="CASE-2026-0042" />);
    await snap("dashboard", "u-mlro-1", <Dashboard />);
    await snap("qa", "u-qa-1", <QaSampling />);
  });
});
