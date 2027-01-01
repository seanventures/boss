// The portal web app over the real portal logic (server/portal.mjs, a stub provider, the memory
// store) through an in-process PortalApi: sign in with the code and with the link, see only
// your own items, upload a requested document, send a message, read updates; and every screen
// passes the structural a11y checks (a11y.ts) and the CSS keeps its AA/tap-target promises.
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, describe, expect, it } from "vitest";

import { ApiError } from "../../web/api";
import type { PortalApi } from "../../web/api";
import { PortalApp } from "../../web/PortalApp";
import { createClaimsStub } from "../../server/providers/claims-stub.mjs";
import { lastSignIn, makePortal } from "../support.mjs";
import { a11yFindings } from "./a11y";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

type Ctx = ReturnType<typeof makePortal>;

/** A PortalApi over the portal object itself, holding the session the way the cookie would. */
function inProcessApi(ctx: Ctx): PortalApi {
  let sid: string | null = null;
  const who = async () => {
    const s = await ctx.portal.session(sid);
    if (!s) throw new ApiError(401, "signed_out", "Please sign in.");
    return s;
  };
  const wrap = async <T,>(fn: () => Promise<T>): Promise<T> => {
    try { return await fn(); } catch (err) {
      const e = err as { status?: number; code?: string; message: string };
      throw new ApiError(e.status || 500, e.code || "internal", e.message);
    }
  };
  return {
    branding: async () => ctx.portal.branding(),
    requestSignIn: (contact) => wrap(async () => { await ctx.portal.requestSignIn({ contact }); return { message: "If that address has a case with us, we have emailed a sign-in link and code." }; }),
    redeemLink: (token) => wrap(async () => { sid = (await ctx.portal.signInWithLink({ token })).sessionId; }),
    redeemCode: (contact, code) => wrap(async () => { sid = (await ctx.portal.signInWithCode({ contact, code })).sessionId; }),
    signOut: async () => { await ctx.portal.signOut(sid); sid = null; },
    items: () => wrap(async () => ctx.portal.listItems(await who())),
    item: (ref) => wrap(async () => ctx.portal.getItem(await who(), ref)),
    upload: (ref, id, f) => wrap(async () => ctx.portal.uploadDocument(await who(), ref, id,
      { filename: f.filename, content_type: f.content_type, data: f.data_base64 })),
    postMessage: (ref, body) => wrap(async () => ctx.portal.postMessage(await who(), ref, body)),
    notifications: () => wrap(async () => ctx.portal.listNotifications(await who())),
    markRead: (id) => wrap(async () => ctx.portal.markNotificationRead(await who(), id)),
  };
}

let root: Root | null = null;
let el: HTMLDivElement;
afterEach(() => {
  act(() => root?.unmount());
  root = null;
  el?.remove();
});

async function settle() {
  for (let i = 0; i < 6; i += 1) await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
}

async function mount(node: React.ReactElement) {
  el = document.createElement("div");
  document.body.appendChild(el);
  root = createRoot(el);
  await act(async () => { root!.render(node); });
  await settle();
}

function byLabel(text: string): HTMLInputElement {
  const label = [...el.querySelectorAll("label")].find((l) => l.textContent?.includes(text));
  if (!label) throw new Error(`no label "${text}" in: ${el.textContent}`);
  return document.getElementById(label.htmlFor) as HTMLInputElement;
}

function button(text: string): HTMLButtonElement {
  const b = [...el.querySelectorAll("button")].find((x) => x.textContent?.includes(text));
  if (!b) throw new Error(`no button "${text}" in: ${el.textContent}`);
  return b as HTMLButtonElement;
}

async function type(input: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const proto = input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  await act(async () => {
    Object.getOwnPropertyDescriptor(proto, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function click(b: HTMLElement) {
  await act(async () => { b.click(); });
  await settle();
}

async function submit(b: HTMLButtonElement) {
  await act(async () => { b.form!.requestSubmit(b); });
  await settle();
}

function expectAccessible() {
  expect(a11yFindings(el)).toEqual([]);
}

describe("signing in", () => {
  it("with the emailed code, then shows only the customer's own items", async () => {
    const ctx = makePortal({ effectiveConfig: { branding: { portal_org_name: "Example Bank", portal_support_email: "help@example.test" } } });
    await mount(<PortalApp api={inProcessApi(ctx)} />);
    expect(el.querySelector("h1")!.textContent).toBe("Check the status of your dispute");
    expect(el.textContent).toContain("Example Bank");
    expectAccessible();

    await type(byLabel("Email address"), "customer.one@example.test");
    await submit(button("Email me a sign-in link"));
    expect(el.querySelector("[role=status]")!.textContent).toContain("we have emailed a sign-in link");
    expectAccessible();

    await type(byLabel("6-digit code"), lastSignIn(ctx.mailer)!.code);
    await submit(button("Sign in"));
    expect(el.querySelector("h1")!.textContent).toBe("Your disputes");
    expect(el.textContent).toContain("DSP-1001");
    expect(el.textContent).not.toContain("DSP-1002");
    expectAccessible();
  });

  it("a wrong code is announced as an alert", async () => {
    const ctx = makePortal();
    await mount(<PortalApp api={inProcessApi(ctx)} />);
    await type(byLabel("Email address"), "customer.one@example.test");
    await submit(button("Email me a sign-in link"));
    const real = lastSignIn(ctx.mailer)!.code;
    await type(byLabel("6-digit code"), real === "999999" ? "000000" : "999999");
    await submit(button("Sign in"));
    expect(el.querySelector("[role=alert]")!.textContent).toMatch(/not right/);
    expectAccessible();
  });

  it("with the link: a button spends it, once", async () => {
    const ctx = makePortal();
    await ctx.portal.requestSignIn({ contact: "customer.one@example.test" });
    const { token } = lastSignIn(ctx.mailer)!;
    let used = 0;
    await mount(<PortalApp api={inProcessApi(ctx)} token={token} onTokenUsed={() => { used += 1; }} />);
    expect(el.querySelector("h1")!.textContent).toBe("Sign in");
    expectAccessible();
    await click(button("Continue"));
    expect(used).toBe(1);
    expect(el.querySelector("h1")!.textContent).toBe("Your disputes");

    act(() => root!.unmount());
    await mount(<PortalApp api={inProcessApi(ctx)} token={token} />);
    await click(button("Continue"));
    expect(el.querySelector("[role=alert]")!.textContent).toMatch(/expired or was already used/);
    expectAccessible();
  });
});

describe("an item", () => {
  async function openClaim() {
    const now = () => new Date("2026-12-10T10:00:00Z");
    const ctx = makePortal({ provider: createClaimsStub({ now }), now });
    await ctx.portal.requestSignIn({ contact: "policyholder.one@example.test" });
    await mount(<PortalApp api={inProcessApi(ctx)} token={lastSignIn(ctx.mailer)!.token} />);
    await click(button("Continue"));
    await click(button("Water damage, kitchen"));
    return ctx;
  }

  it("shows the status, the timeline and what is needed, accessibly", async () => {
    await openClaim();
    expect(el.querySelector("h1")!.textContent).toBe("Water damage, kitchen");
    expect(el.textContent).toContain("Status: We need documents");
    const steps = [...el.querySelectorAll("ol.portal-timeline li")];
    expect(steps.map((s) => s.querySelector(".portal-row-title")!.textContent)).toEqual(["Reported", "We need documents"]);
    expect(steps[1].getAttribute("aria-current")).toBe("step");
    expect(byLabel("Upload Photos of the damage").type).toBe("file");
    expect(el.textContent).not.toMatch(/reserve|fraud|4200/i);
    expectAccessible();
  });

  it("uploads a requested document", async () => {
    const ctx = await openClaim();
    const input = byLabel("Upload Repair estimate");
    const file = new File([new Uint8Array([0x25, 0x50, 0x44, 0x46, 0x2d, 0x31])], "estimate.pdf", { type: "application/pdf" });
    await act(async () => {
      Object.defineProperty(input, "files", { value: [file], configurable: true });
      input.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await settle();
    expect(el.textContent).toContain("Repair estimate uploaded.");
    const item = await ctx.provider.getItem("CLM-2001");
    expect(item.requested_documents.find((d: { id: string }) => d.id === "doc-c-2").status).toBe("received");
    expectAccessible();
  });

  it("sends a message", async () => {
    const ctx = await openClaim();
    await type(byLabel("Your message") as unknown as HTMLTextAreaElement, "Photos coming tonight.");
    await submit(button("Send"));
    expect(el.textContent).toContain("Message sent.");
    expect(el.textContent).toContain("Photos coming tonight.");
    const item = await ctx.provider.getItem("CLM-2001");
    expect(item.messages.at(-1)).toMatchObject({ from: "customer", body: "Photos coming tonight." });
    expectAccessible();
  });

  it("lists updates with an unread count and opens the item", async () => {
    const now = () => new Date("2026-12-10T10:00:00Z");
    const ctx = makePortal({ provider: createClaimsStub({ now }), now });
    await ctx.portal.notify(ctx.provider.setStatus("CLM-2001", "adjuster_assigned"));
    await ctx.portal.requestSignIn({ contact: "policyholder.one@example.test" });
    await mount(<PortalApp api={inProcessApi(ctx)} token={lastSignIn(ctx.mailer)!.token} />);
    await click(button("Continue"));
    expect(el.textContent).toContain("Updates (1 new)");
    expectAccessible();
    const updates = el.querySelector("[aria-labelledby=portal-updates-h]")!;
    await click(updates.querySelector("button")!);
    expect(el.querySelector("h1")!.textContent).toBe("Water damage, kitchen");
    const [n] = await ctx.portal.listNotifications({ customer_id: "cust-c-001" });
    expect(n.read).toBe(true);
  });
});

describe("portal.css", () => {
  const css = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "../../web/portal.css"), "utf8");

  function tokens(block: string): Record<string, string> {
    return Object.fromEntries([...block.matchAll(/--portal-([a-z]+):\s*(#[0-9a-f]{6})/gi)].map((m) => [m[1], m[2]]));
  }
  function lum(hex: string) {
    const c = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
      .map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
  }
  function ratio(a: string, b: string) {
    const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p);
    return (x + 0.05) / (y + 0.05);
  }

  it("keeps text at AA contrast in light and dark", () => {
    const light = tokens(css.split("@media (prefers-color-scheme: dark)")[0]);
    const dark = { ...light, ...tokens(css.split("@media (prefers-color-scheme: dark)")[1].split("}")[0] + "}") };
    for (const t of [light, dark]) {
      for (const fg of ["text", "muted", "alert"]) {
        for (const bg of ["bg", "card"]) expect(ratio(t[fg], t[bg]), `${fg} on ${bg}`).toBeGreaterThanOrEqual(4.5);
      }
    }
    expect(ratio(light.primary, "#ffffff")).toBeGreaterThanOrEqual(4.5);
  });

  it("gives every control a 44 px target, a visible focus ring, and honours reduced motion", () => {
    for (const sel of [".portal-button", ".portal-link-button", ".portal-row", ".portal-form input"]) {
      const rule = css.slice(css.indexOf(sel + " {") >= 0 ? css.indexOf(sel + " {") : css.indexOf(sel));
      expect(rule.slice(0, rule.indexOf("}")), sel).toMatch(/min-height:\s*44px/);
    }
    expect(css).toMatch(/:focus-visible\s*\{\s*outline:\s*3px/);
    expect(css).toContain("prefers-reduced-motion: reduce");
  });
});

describe("the a11y checks themselves", () => {
  it("catch each rule they claim to enforce", () => {
    const bad = document.createElement("div");
    bad.innerHTML = `<h1>A</h1><h1>B</h1><h3>skip</h3><input name="q"><button></button><img src="x.png">
      <span id="d"></span><span id="d"></span><p aria-describedby="nope"></p>`;
    const found = a11yFindings(bad).join("\n");
    for (const rule of ["has no label", "has no accessible name", "has no alt", "2 h1 elements",
      "skips from h1 to h3", "duplicate id d", "points at nothing", "no main landmark"]) {
      expect(found).toContain(rule);
    }
  });
});
