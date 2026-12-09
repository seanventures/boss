// @vitest-environment happy-dom
/**
 * RE-WALK 4 (main 53d88e629), the Infra and Runs rows:
 *
 *   R4-6   Infra › Deploys: Reject ran 15 px over Open, and Open was 0.9 rem (off the type
 *          scale). The actions wrap inside their own track; Open's track holds the word; Open is
 *          the buttons' size.
 *   R4-8   Runs › Run a workflow: a readable menu, read once, that starts in this project's own
 *          Start form (tests/wireframe-parity-project-page.test.tsx walks the press itself).
 *   R4-9   No native <select> on Runs, the start form's Stack, Secrets (Kind in words, Backend)
 *          or Deploys (App, Env): the console's styled picker (components/pick-select.tsx),
 *          mouse and keyboard, wired to the same API calls and links.
 *   R4-10  Secrets: the list stacks inside the sheet; no 8-column table 987 px wide.
 *   R4-13  Infra › Add: every item leads with a phosphor icon.
 */
import React, { act } from "react";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => "/",
}));

import { PickSelect } from "../components/pick-select";
import { DeploysTab } from "../app/infra/deploys";
import { SecretsSheet, kindWords } from "../app/infra/secrets-sheet";
import { mockInfraFetch, type Route } from "./_helpers/infra-fixtures";
import { TabHarness, allByTestId, byTestId, mount, press, settle, type Mounted } from "./_helpers/infra-tab-render";
import { byTestId as fleetId, click as fleetClick, mountFleet, unmountInfra } from "./_helpers/infra-render";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const read = (f: string) => readFileSync(join(__dirname, "..", f), "utf8");
let m: Mounted | null = null;
let restore: (() => void) | null = null;
afterEach(async () => { await m?.unmount(); m = null; restore?.(); restore = null; unmountInfra(); });

const key = async (el: Element | null, k: string) => {
  await act(async () => { el!.dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true })); });
};
const tick = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });

// ── R4-9: the one picker ────────────────────────────────────────────────────────────────────

function Harness({ onPick }: { onPick: (v: string) => void }) {
  const [v, setV] = React.useState("a");
  return (
    <PickSelect value={v} label="Thing" testId="ps" tip="Pick a thing"
                choices={[{ value: "a", label: "Alpha", tip: "a" }, { value: "b", label: "Bravo", note: "3" },
                          { value: "c", label: "Charlie", disabled: true, tip: "off here" }, { value: "d", label: "Delta" }]}
                onChange={(x) => { setV(x); onPick(x); }} />
  );
}

describe("R4-9 the styled picker", () => {
  it("is a button with the chosen words; a press opens a portalled list; a click picks", async () => {
    const picks: string[] = [];
    m = await mount(<Harness onPick={(v) => picks.push(v)} />);
    const b = byTestId("ps")!;
    expect(b.tagName).toBe("BUTTON");
    expect(b.getAttribute("aria-haspopup")).toBe("listbox");
    expect(b.textContent).toContain("Alpha");
    expect(b.title).toContain("Pick a thing");
    expect(document.querySelector("select")).toBeNull();
    await press(b);
    const pop = byTestId("ps-pop")!;
    expect(pop.hasAttribute("data-anchored-pop")).toBe(true);
    expect(m.host.contains(pop)).toBe(false);   // on <body>: no container can clip it
    await press(allByTestId("ps-opt").find((o) => o.dataset.value === "b"));
    expect(picks).toEqual(["b"]);
    expect(byTestId("ps-pop")).toBeNull();
    expect(byTestId("ps")!.getAttribute("data-value")).toBe("b");
  });

  it("the keyboard picks: ↓ ↓ Enter, skipping a disabled option; Esc closes", async () => {
    const picks: string[] = [];
    m = await mount(<Harness onPick={(v) => picks.push(v)} />);
    await press(byTestId("ps"));
    await tick();
    expect((document.activeElement as HTMLElement).dataset.value).toBe("a");
    const pop = byTestId("ps-pop")!;
    await key(pop, "ArrowDown");
    expect((document.activeElement as HTMLElement).dataset.value).toBe("b");
    await key(pop, "ArrowDown");
    expect((document.activeElement as HTMLElement).dataset.value).toBe("d");   // Charlie is off
    await key(pop, "Enter");
    expect(picks).toEqual(["d"]);
    expect(byTestId("ps-pop")).toBeNull();
    await press(byTestId("ps"));
    await key(document.body, "Escape");
    expect(byTestId("ps-pop")).toBeNull();
    expect(picks).toEqual(["d"]);
  });

  it("a disabled option is listed with its reason and cannot be picked", async () => {
    const picks: string[] = [];
    m = await mount(<Harness onPick={(v) => picks.push(v)} />);
    await press(byTestId("ps"));
    const off = allByTestId("ps-opt").find((o) => o.dataset.value === "c")!;
    expect((off as HTMLButtonElement).disabled).toBe(true);
    expect(off.title).toBe("off here");
    await press(off);
    expect(picks).toEqual([]);
  });

  it("no native select is left on Runs, the start form's Stack, Secrets or Deploys", () => {
    for (const f of ["app/projects/tab-runs.tsx", "components/v2/templates/stack-warning.tsx", "app/infra/secrets-sheet.tsx", "app/infra/deploys.tsx"]) {
      expect(read(f), f).not.toMatch(/<select\b/);
      expect(read(f), f).toContain("PickSelect");
    }
  });
});

// ── R4-9 + R4-10: Secrets ───────────────────────────────────────────────────────────────────

const LONG = "BOSS_HELPDESK_MODEL_PROOF_02009D6D7A1B2C3D4E5F";
const SECRETS = { secrets: [
  { secret_ref_id: "sref_1", name: `projects/helpdesk/${LONG}`, backend: "database", secret_kind: "api_token", status: "active",
    fingerprint: "sha256:abcdef0123456789abcdef", last4: null, bound_to: ["helpdesk-ai-v3 · staging"] },
  { secret_ref_id: "sref_2", name: "deploy_key", backend: "platform_secret_store", secret_kind: "ssh_private_key", status: "active",
    fingerprint: null, last4: "9xyz", bound_to: [] },
] };

describe("R4-9 / R4-10 Infra › Secrets", () => {
  async function open() {
    const routes: Route[] = [{ match: /^\/v1\/secrets$/, reply: () => SECRETS }];
    const f = mockInfraFetch({ routes });
    restore = f.install();
    m = await mount(<SecretsSheet projectId="project_1" actor="ceo" onClose={() => {}} />);
    await settle(() => !!byTestId("inf-secret-row-sref_2"), "secret rows");
    return f;
  }

  it("Kind and Backend are pickers in words; the picked values reach POST /v1/secrets", async () => {
    const f = await open();
    expect(byTestId("inf-secret-kind")!.textContent).toContain("API token");
    await press(byTestId("inf-secret-kind"));
    const kinds = allByTestId("inf-secret-kind-opt");
    expect(kinds.map((o) => o.querySelector(".ps-v")!.textContent)).toEqual(["API token", "SSH private key", "Kubeconfig", "Access key"]);
    expect(kinds.every((o) => !/_/.test(o.querySelector(".ps-v")!.textContent ?? ""))).toBe(true);
    await press(kinds.find((o) => o.dataset.value === "ssh_private_key"));
    await press(byTestId("inf-secret-backend"));
    await press(allByTestId("inf-secret-backend-opt").find((o) => o.dataset.value === "database"));
    const set = (el: HTMLElement | null, v: string) => act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(el, v);
      el!.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await set(byTestId("inf-secret-name"), "deploy_key_2");
    await set(byTestId("inf-secret-value"), "-----BEGIN KEY-----");
    // The HTTP auth box is the console's check row, and it still reveals "Only sent to".
    const box = byTestId("inf-secret-http-auth")!;
    expect(box.closest(".check-row")).not.toBeNull();
    await press(box);
    expect(byTestId("inf-secret-http-auth-origin")).not.toBeNull();
    await press(box);
    await press(byTestId("inf-secret-upload"));
    await settle(() => f.writes().some((w) => w.path === "/v1/secrets"), "upload");
    const body = f.writes().find((w) => w.path === "/v1/secrets")!.body as Record<string, unknown>;
    expect(body.secret_kind).toBe("ssh_private_key");
    expect(body.backend).toBe("database");
    expect(body.name).toBe("deploy_key_2");
    expect(body.http_auth).toBeUndefined();
  });

  it("the list stacks: one card per secret with every field and both actions, no wide table", async () => {
    await open();
    const list = byTestId("inf-secrets-table")!;
    expect(list.tagName).toBe("UL");
    expect(list.closest("table")).toBeNull();
    const row = byTestId("inf-secret-row-sref_1")!;
    expect(row.querySelector(".inf-secret-name")!.textContent).toBe(LONG);   // whole, never cut
    expect(row.textContent).toContain("API token");
    expect(row.textContent).toContain("Database");
    expect(row.textContent).toContain("sha256:abcdef0123");
    expect(row.textContent).toContain("Bound to helpdesk-ai-v3 · staging");
    expect(row.querySelector('[data-testid="inf-secret-verify-sref_1"]')).not.toBeNull();
    expect(row.querySelector('[data-testid="inf-secret-log-sref_1"]')).not.toBeNull();
    expect(byTestId("inf-secret-row-sref_2")!.textContent).toContain("SSH private key");
    expect(kindWords("kubeconfig")).toBe("Kubeconfig");
    // CSS: the name wraps, the meta line wraps, nothing has a fixed width wider than the sheet.
    const css = read("app/infra/infra.css");
    expect(css).toMatch(/\.inf-secret-name \{[^}]*overflow-wrap: anywhere/);
    expect(css).toMatch(/\.inf-secret-meta \{[^}]*flex-wrap: wrap/);
    expect(css).toMatch(/\.inf-secret-head \{[^}]*flex-wrap: wrap/);
  });

  it("Esc on an open picker closes the list, never the sheet", async () => {
    const closed: number[] = [];
    const routes: Route[] = [{ match: /^\/v1\/secrets$/, reply: () => SECRETS }];
    const f = mockInfraFetch({ routes });
    restore = f.install();
    m = await mount(<SecretsSheet projectId="project_1" actor="ceo" onClose={() => closed.push(1)} />);
    await press(byTestId("inf-secret-kind"));
    await tick();
    await key(document.activeElement, "Escape");
    expect(byTestId("inf-secret-kind-pop")).toBeNull();
    expect(closed).toEqual([]);
  });
});

// ── R4-9 + R4-6: Deploys ────────────────────────────────────────────────────────────────────

describe("R4-9 / R4-6 Infra › Deploys", () => {
  it("App and Env are pickers; a pick rides in the link and the list is read for it", async () => {
    const f = mockInfraFetch();
    restore = f.install();
    m = await mount(<TabHarness Tab={DeploysTab} />, "?area=infra&view=deploys");
    await settle(() => allByTestId("inf-deploy-row").length > 0, "deploys");
    expect(byTestId("inf-deploys-app")!.textContent).toContain("Every app");
    await press(byTestId("inf-deploys-app"));
    expect(allByTestId("inf-deploys-app-opt").map((o) => o.dataset.value)).toEqual(["", "api", "billing", "invoice", "team-inbox"]);
    await press(allByTestId("inf-deploys-app-opt").find((o) => o.dataset.value === "invoice"));
    expect(new URLSearchParams(window.location.search).get("app")).toBe("invoice");
    await press(byTestId("inf-deploys-env"));
    await press(allByTestId("inf-deploys-env-opt").find((o) => o.dataset.value === "prod"));
    expect(new URLSearchParams(window.location.search).get("env")).toBe("prod");
    await settle(() => f.calls.some((c) => c.path === "/v1/infra/deploys" && c.url.includes("app=invoice") && c.url.includes("env=prod")), "filtered read");
    expect(byTestId("inf-deploys-app")!.textContent).toContain("invoice");
  });

  it("R4-6: the row's actions wrap inside their track; Open has a track that holds it, at the buttons' size", () => {
    const css = read("app/infra/deploys.css");
    const rule = (sel: string) => css.match(new RegExp(`${sel.replace(/[.]/g, "\\.")} \\{([^}]*)\\}`))?.[1] ?? "";
    expect(rule(".inf-dep-act")).toMatch(/flex-wrap: wrap/);
    expect(rule(".inf-dep-go")).toMatch(/font-size: 0\.68421rem/);   // = .ag-btn (agent-world.css)
    expect(read("app/agents/agent-world.css")).toMatch(/\.ag-btn \{[^}]*font: 600 0\.68421rem/);
    // Every row template (wide, 640–1023): Open's last track holds the word (≥ 2 rem), not 1.05 rem.
    const tracks = [...css.matchAll(/\.inf-dep-row \{[^}]*grid-template-columns: ([^;]+);/g)].map((x) => x[1].trim().split(/\s+(?![^(]*\))/));
    expect(tracks.length).toBeGreaterThanOrEqual(2);
    for (const t of tracks.filter((x) => x.length >= 9)) {
      const last = parseFloat(t[t.length - 1]);
      expect(last).toBeGreaterThanOrEqual(2);
    }
  });
});

// ── R4-13: Infra › Add ──────────────────────────────────────────────────────────────────────

describe("R4-13 Infra › Add: every item leads with its icon", () => {
  it("each item of the open menu draws a phosphor icon before its words", async () => {
    await mountFleet("view=fleet");
    await fleetClick("infra-add");
    const items = ["infra-add-enroll", "infra-add-target", "infra-add-secret", "infra-add-hwaccount", "infra-add-server", "infra-add-host"]
      .map((id) => fleetId(id)).filter(Boolean) as HTMLElement[];
    expect(items.length).toBeGreaterThanOrEqual(4);
    for (const i of items) {
      expect(i.firstElementChild?.tagName.toLowerCase(), i.dataset.testid).toBe("svg");
      expect(i.textContent?.trim().length, i.dataset.testid).toBeGreaterThan(0);
    }
  });

  it("the source gives all six Add items an icon", () => {
    const src = read("app/infra/fleet.tsx");
    for (const id of ["server", "host", "enroll", "target", "secret", "hwaccount"]) {
      expect(src, id).toMatch(new RegExp(`testId: "infra-add-${id}", icon: <\\w+ size=\\{14\\} aria-hidden />`));
    }
  });
});

// ── R4-8: the menu's width ──────────────────────────────────────────────────────────────────

describe("R4-8 Run a workflow's menu reads at a readable width", () => {
  it("is at least 16 rem wide and names fit one line; it is portalled; it never leaves the project", () => {
    const css = read("app/projects/px.css");
    expect(css).toMatch(/\.px-runs-menu\.ap-pop \{[^}]*min-width: 16rem/);
    expect(css).toMatch(/\.px-runs-menu \.px-menu-i \{[^}]*white-space: nowrap/);
    const src = read("app/projects/tab-runs.tsx");
    expect(src).toMatch(/<AnchoredPop anchor=\{anchor\} align="end"[\s\S]{0,80}className="px-menu px-runs-menu"/);
    expect(src).toContain("ctx.newWork({ workflow: key })");
  });
});
