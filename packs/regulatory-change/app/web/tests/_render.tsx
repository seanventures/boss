/** Mount a view on happy-dom against a RegApi (usually the seeded mock), and drive it. */
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach } from "vitest";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

/** The fixture's scenario date (engine/tests/packs_reg_change/test_web_fixture_matches_the_api.py). */
export const TODAY = new Date("2027-01-30T09:00:00Z");

const mounted: { root: Root; el: HTMLElement }[] = [];
afterEach(() => {
  for (const m of mounted.splice(0)) { act(() => m.root.unmount()); m.el.remove(); }
});

export async function flush(times = 4) {
  for (let i = 0; i < times; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
}

export async function mount(ui: ReactNode) {
  const el = document.createElement("div");
  document.body.appendChild(el);
  const root = createRoot(el);
  mounted.push({ root, el });
  await act(async () => { root.render(ui); });
  await flush();
  return el;
}

export const never = () => new Promise<never>(() => {});

export function button(el: HTMLElement, name: string | RegExp): HTMLButtonElement {
  const b = [...el.querySelectorAll("button")].find((x) =>
    typeof name === "string" ? x.textContent?.trim() === name : name.test(x.textContent ?? ""));
  if (!b) throw new Error(`no button ${String(name)} in: ${el.textContent?.slice(0, 400)}`);
  return b as HTMLButtonElement;
}

export async function click(node: Element) {
  await act(async () => { (node as HTMLElement).click(); });
  await flush();
}

/** Set a form control's value the way React notices it. */
export async function type(node: Element, value: string) {
  const proto = node instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype
    : node instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, "value")!.set!;
  await act(async () => {
    setter.call(node, value);
    node.dispatchEvent(new Event(node instanceof HTMLSelectElement ? "change" : "input", { bubbles: true }));
  });
  await flush(2);
}

/** The control a <label> whose text starts with `text` names (wrapped, or by htmlFor). */
export function field(root: HTMLElement, text: string): HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement {
  const label = [...root.querySelectorAll("label")].find((l) => (l.textContent ?? "").trim().startsWith(text));
  const c = label?.htmlFor ? root.querySelector(`#${CSS.escape(label.htmlFor)}`) : label?.querySelector("input, select, textarea");
  if (!c) throw new Error(`no field ${text}`);
  return c as HTMLInputElement;
}

/** Accessibility invariants every view keeps: each form control is labelled, each table has a
 * caption and column headers, each cell of a card table carries its column name for a phone. */
export function a11yProblems(el: HTMLElement): string[] {
  const out: string[] = [];
  for (const c of el.querySelectorAll("input, select, textarea")) {
    const id = c.getAttribute("id");
    const labelled = c.closest("label") || (id && el.querySelector(`label[for="${id}"]`)) || c.getAttribute("aria-label");
    if (!labelled) out.push(`unlabelled ${c.tagName.toLowerCase()}`);
  }
  for (const t of el.querySelectorAll("table")) {
    if (!t.querySelector("caption")) out.push("table without caption");
    if (t.querySelectorAll("th[scope=col]").length === 0) out.push("table without column headers");
    if (t.classList.contains("ra-cards")) {
      for (const td of t.querySelectorAll("td")) if (!td.getAttribute("data-label")) out.push("card cell without data-label");
    }
  }
  for (const b of el.querySelectorAll("button")) {
    if (!(b.textContent ?? "").trim() && !b.getAttribute("aria-label")) out.push("button without a name");
  }
  if (el.querySelectorAll("h1").length > 1) out.push("more than one h1");
  return out;
}
