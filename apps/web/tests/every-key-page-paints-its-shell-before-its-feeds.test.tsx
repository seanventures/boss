// @vitest-environment node
/**
 * EVERY KEY PAGE PAINTS ITS SHELL BEFORE ITS FEEDS (console perf audit 2027-01-01).
 *
 * Projects, the project page, the build page, Approvals and Code Tasks drew nothing under
 * loading.tsx until page.tsx's whole feed wave landed: 17-44 s to interactive on the laptop
 * install while one slow read held the rest. page.tsx now awaits only the shell's five reads
 * (status, dead letters, members, the org's members, projects, the setup badge), returns the
 * shell, and renders every area inside a Suspense boundary (`Areas`, fallback AreaStreaming).
 *
 * Per page: its slow feeds are read inside `Areas` only, so the shell's first paint cannot
 * await them; and, rendered for real, a boundary whose area never answers still streams the
 * shell and the skeleton first.
 */
import React, { Suspense } from "react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { renderToReadableStream } from "react-dom/server";

import { AreaStreaming } from "../app/area-streaming";

const SRC = readFileSync(resolve(__dirname, "../app/page.tsx"), "utf8");
const AREAS_AT = SRC.indexOf("const Areas = async () => {");
const SHELL_AT = SRC.lastIndexOf("<ConsoleShell");
const before = SRC.slice(0, AREAS_AT);
const areas = SRC.slice(AREAS_AT, SHELL_AT);
const shell = SRC.slice(SHELL_AT);

/** Each page, the `shows(...)` block that draws it and the feeds only it waits for. */
const PAGES: Record<string, { area: string; feeds: string[] }> = {
  Projects: { area: "projects", feeds: [] },
  "the project page": { area: "project", feeds: [] },
  "the build page": { area: "code_tasks", feeds: ["fetchCodeTasksFeed(", "fetchPreviews(", "fetchMeetingRooms("] },
  Approvals: { area: "decisions", feeds: ["fetchDecisionFeed(", "fetchApprovalRules(", "fetchInboxFeed("] },
  "Code Tasks": { area: "code_tasks", feeds: ["fetchCodeTasksFeed(", "fetchQaBenchmarkApps(", "fetchWipStatus("] },
};

describe("page.tsx: the shell first, the areas streamed", () => {
  it("returns the shell with the areas inside one Suspense boundary", () => {
    expect(AREAS_AT).toBeGreaterThan(0);
    expect(shell).toMatch(/<Suspense fallback=\{<AreaStreaming area=\{[^}]+\} \/>\}>\s*<Areas \/>\s*<\/Suspense>/);
    expect(shell).not.toMatch(/\bawait\b/);
  });

  it("awaits nothing before the shell but the shell's own reads", () => {
    // Between the shell's reads and the areas, no await: everything else is the areas'.
    const shellReads = before.lastIndexOf("await Promise.all([statusP, deadlettersP, membersP, orgMembersP, projectsP, setupSummaryP])");
    expect(shellReads).toBeGreaterThan(0);
    expect(before.slice(shellReads + 20)).not.toMatch(/\bawait\b/);
  });

  for (const [page, { area, feeds }] of Object.entries(PAGES)) {
    it(`${page}: drawn inside the streamed areas, its slow feeds read there only`, () => {
      expect(areas).toContain(`shows("${area}")`);
      expect(before).not.toContain(`shows("${area}") ?`);
      for (const feed of feeds) {
        expect(areas, `${feed} is read inside Areas`).toContain(feed);
        expect(before, `${feed} must not be read before the shell paints`).not.toContain(feed);
      }
    });
  }
});

describe("rendered: a slow area never holds the shell", () => {
  it("streams the shell and the skeleton while the area waits", async () => {
    const Area = async () => { await new Promise(() => {}); return <p>area</p>; };
    const stream = await renderToReadableStream(
      <div><nav data-testid="rail">rail</nav>
        <Suspense fallback={<AreaStreaming area="decisions" />}><Area /></Suspense></div>);
    const { value } = await stream.getReader().read();
    const html = new TextDecoder().decode(value);
    expect(html).toContain('data-testid="rail"');
    expect(html).toContain('data-area-streaming="decisions"');
    expect(html).toContain('role="status"');
  });
});
