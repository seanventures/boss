// @vitest-environment happy-dom
/**
 * BOSSAPP-1145 Phase 3: Console UI verification for the flashing top-strip banner and
 * Command Center "Infra Agent · critical work in progress" live progress + completion report card.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { InfraCriticalCardView } from "../app/infra/infra-critical-card";
import { InfraStripBannerView, stripState } from "../app/infra/infra-strip-banner";
import { openIncident, parseIncident } from "../lib/infra-storage";
import { demoIncident, demoIncidentDetail } from "../lib/infra-storage-demo";
import { $, $$, click, mount, settle, unmount } from "./_helpers/live-render";

afterEach(() => {
  unmount();
  window.sessionStorage.removeItem("boss.infra_demo");
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const activeIncident = openIncident(demoIncident("1"))!;
const resolvedIncident = demoIncidentDetail("si_resolved_1145")!.incident;

describe("BOSSAPP-1145 flashing top-strip banner", () => {
  it("renders a flashing critical banner while Infra Agent remediation is active and respects prefers-reduced-motion", async () => {
    await mount(
      <InfraStripBannerView
        incident={activeIncident}
        actor="ceo"
        acked={false}
        onAcknowledge={() => {}}
        busy={false}
      />,
    );
    const strip = $('[data-testid="infra-strip"]')!;
    expect(strip).not.toBeNull();
    expect(strip.dataset.state).toBe("flashing");
    expect(strip.getAttribute("role")).toBe("alert");
    expect(strip.getAttribute("aria-live")).toBe("assertive");
    expect(strip.querySelector(".ia-pulse")).not.toBeNull();
    expect($('[data-testid="infra-strip-head"]')!.textContent).toContain("Storage critical on laptop-boss");
    expect($('[data-testid="infra-strip-head"]')!.textContent).toContain("Infra Agent is cleaning");
    expect($('[data-testid="infra-strip-meta"]')!.textContent).toMatch(/GB freed/);
    expect($('[data-testid="infra-strip-meta"]')!.textContent).toMatch(/~\d+ min left/);
    expect($('[data-testid="infra-strip-ack"]')).not.toBeNull();

    // Accessible motion: reduced-motion disables strip & spinner animations
    const css = readFileSync(join(__dirname, "../app/infra/infra-storage.css"), "utf8");
    const reduced = css.slice(css.indexOf("@media (prefers-reduced-motion: reduce)"));
    expect(reduced).toMatch(/\.ia-pulse,\s*\.ia-loud\s*\{\s*animation:\s*none;/);
    expect(reduced).toMatch(/\.icc-spin\s*\{\s*animation:\s*none;/);
  });

  it("transitions to a quiet acknowledged strip without hiding until resolved", async () => {
    await mount(
      <InfraStripBannerView
        incident={{ ...activeIncident, acknowledgedBy: "ceo", acknowledgedAt: "2026-11-29T18:04:00Z" }}
        actor="ceo"
        acked={false}
        onAcknowledge={() => {}}
        busy={false}
      />,
    );
    const strip = $('[data-testid="infra-strip"]')!;
    expect(strip.dataset.state).toBe("acknowledged");
    expect(strip.getAttribute("role")).toBe("status");
    expect(strip.querySelector(".ia-pulse")).toBeNull();
    expect($('[data-testid="infra-strip-acked"]')!.textContent).toContain("acknowledged by ceo");

    expect(stripState(activeIncident, false)).toBe("flashing");
    expect(stripState(activeIncident, true)).toBe("acknowledged");
    expect(stripState(resolvedIncident, false)).toBe("hidden");
  });
});

describe("BOSSAPP-1145 Command Center live progress & completion report card", () => {
  it("shows live cleaning item, GB freed so far, ETA, safest-first steps, paused runs, and receipt IDs", async () => {
    const wire = parseIncident({
      id: "si_live_1145",
      host_id: "mac-studio-01",
      host_label: "mac-studio-01",
      status: "critical",
      severity: "critical",
      cause_key: "backups.no_retention",
      cause_text: "Backups exceeded the 20 GB cap.",
      free_pct_start: 11,
      free_pct_now: 18,
      target_pct: 25,
      freed_gb: 26,
      eta_seconds: 180,
      progress: {
        phase: "cleaning",
        current_item: "Remove orphan volumes",
        bytes_freed: 26_000_000_000,
        eta_seconds: 180,
        status: "critical",
        receipt_ids: ["rcp_cache_1", "rcp_img_2"],
      },
      hold: { active: true, since: "2026-11-29T18:00:00Z", released_at: null, paused_runs: 5 },
      plan: [
        { tool: "storage.prune_build_cache", label: "Prune build cache", tier: 1, where: "host", state: "done", items: 1, gb: 12, freed_gb: 12, receipt_id: "rcp_cache_1" },
        { tool: "storage.remove_images", label: "Remove old images", tier: 1, where: "host", state: "done", items: 6, gb: 14, freed_gb: 14, receipt_id: "rcp_img_2" },
        { tool: "storage.remove_orphan_volumes", label: "Remove orphan volumes", tier: 1, where: "host", state: "running", items: 3, gb: 8, freed_gb: 0 },
        { tool: "storage.remove_backups", label: "Remove old backups", tier: 3, where: "host", state: "ask", items: 20, gb: 36, freed_gb: 0, decision_id: "dec_storage_backups_1" },
      ],
      flow: [
        { key: "detected", type: "signal", label: "Critical detected", state: "done", at: "2026-11-29T18:00:00Z", detail: "11 % free", badges: ["11 % free"] },
        { key: "paused", type: "action", label: "Paused 5 runs", state: "done", at: "2026-11-29T18:00:00Z", detail: "checkpoint", badges: ["checkpoint"] },
        { key: "cleaning", type: "agent", label: "Cleaning safest first", state: "active", at: "2026-11-29T18:01:00Z", detail: "2/3 steps", badges: ["2/3 steps"] },
      ],
      helper: { last_seen_at: "2026-11-29T18:02:00Z", reachable: true },
    })!;

    expect(wire.progress?.phase).toBe("cleaning");
    expect(wire.progress?.currentItem).toBe("Remove orphan volumes");
    expect(wire.progress?.bytesFreed).toBe(26_000_000_000);
    expect(wire.progress?.receiptIds).toEqual(["rcp_cache_1", "rcp_img_2"]);

    await mount(<InfraCriticalCardView incident={wire} projectId="p1" actor="ceo" />);
    expect($('[data-testid="infra-critical-card"]')!.dataset.status).toBe("critical");
    expect(document.body.textContent).toContain("Infra Agent · critical work in progress");
    expect($('[data-testid="icc-current-item"]')!.textContent).toContain("Cleaning: Remove orphan volumes");
    expect($('[data-testid="icc-freed"]')!.textContent).toContain("26 GB");
    expect($('[data-testid="icc-freed"]')!.textContent).toContain("~3 min left");
    expect($('[data-testid="icc-paused"]')!.textContent).toBe("5 runs · new work not claimed");
    expect($('[data-testid="icc-receipt-ids"]')!.textContent).toContain("rcp_cache_1");
    expect($('[data-testid="icc-receipt-ids"]')!.textContent).toContain("rcp_img_2");

    const steps = $$('[data-testid="icc-step"]');
    expect(steps).toHaveLength(4);
    expect(steps.map((s) => s.dataset.tier)).toEqual(["1", "1", "1", "3"]);
    expect(steps.map((s) => s.dataset.state)).toEqual(["done", "done", "active", "ask"]);
    expect($('[data-testid="icc-completion-report"]')).toBeNull();
  });

  it("opens the one-tap approval card for irreversible tier-3 items", async () => {
    window.sessionStorage.setItem("boss.infra_demo", "asking");
    await mount(<InfraCriticalCardView incident={activeIncident} projectId="p1" actor="ceo" />);
    await click($('[data-testid="icc-review"]'));
    for (let i = 0; i < 5 && !$('[data-testid="storage-delete-decision"]'); i += 1) await settle();
    expect($('[data-testid="icc-review-card"] [data-testid="storage-delete-decision"]')).not.toBeNull();
    expect($('[data-testid="sdd-sentence"]')!.textContent).toContain("348 pre-upgrade backups");
  });

  it("displays the completion report once work is resumed and the incident resolves", async () => {
    await mount(<InfraCriticalCardView incident={resolvedIncident} projectId="p1" actor="ceo" />);
    expect($('[data-testid="infra-critical-card"]')!.dataset.status).toBe("resolved");
    expect(document.body.textContent).toContain("Infra Agent · storage incident resolved");
    expect($('[data-testid="icc-sev"]')!.textContent).toContain("Resolved");
    expect($('[data-testid="icc-current-item"]')).toBeNull();
    const report = $('[data-testid="icc-completion-report"]')!;
    expect(report).not.toBeNull();
    expect($('[data-testid="icc-report-summary"]')!.textContent).toContain("freed 203 GB");
    expect(report.textContent).toContain("0 lost or repeated");
    expect(report.textContent).toContain("14 runs resumed");
    expect(report.textContent).toContain("Rule active: Pre-upgrade backups");
    expect($('[data-testid="icc-report-full"]')).not.toBeNull();
  });
});
