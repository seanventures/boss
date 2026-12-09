import { describe, expect, it } from "vitest";

import { codeOnly } from "./_helpers/source";

/**
 * A console render never waits on Setup's summary before its feeds (console navigation perf,
 * 2026-12-08).
 *
 * Every rail click to an area the page has not rendered is a document load, and every document
 * load ran `await fetchSetupSummary(...)` before the first feed started. GET /v1/setup answered
 * in 0.2-3.7 s on the laptop install (time-boxed at 1.5 s), so up to 1.5 s of every navigation's
 * first byte was spent waiting for the rail's Setup badge. Only a URL that names no area needs
 * the summary first (it decides where to land); everywhere else it runs beside the feeds.
 *
 * Breaks if the summary is awaited on its own again, or awaited before the feed waves when the
 * URL names an area.
 */
const PAGE = codeOnly("app/page.tsx");

describe("Setup's summary is off the render's critical path", () => {
  it("is started once, never awaited inline", () => {
    expect(PAGE.match(/fetchSetupSummary\(/g) ?? []).toHaveLength(1);
    expect(PAGE).not.toMatch(/await\s+fetchSetupSummary\(/);
  });

  it("is awaited first only when the URL names no area (the landing rule)", () => {
    const early = PAGE.indexOf("await setupSummaryP");
    expect(early).toBeGreaterThan(-1);
    const line = PAGE.slice(PAGE.lastIndexOf("\n", early), PAGE.indexOf("\n", early));
    expect(line).toMatch(/needsLanding\s*\?/);
  });

  it("is otherwise awaited only after every feed wave has started", () => {
    const waves = ["const reliabilityWaveP", "const platformOpsWaveP", "fetchStatus(activeProjectId)"];
    const last = PAGE.lastIndexOf("await setupSummaryP");
    for (const wave of waves) {
      const at = PAGE.indexOf(wave);
      expect(at, wave).toBeGreaterThan(-1);
      expect(last, `${wave} must start before the badge is awaited`).toBeGreaterThan(at);
    }
  });
});
