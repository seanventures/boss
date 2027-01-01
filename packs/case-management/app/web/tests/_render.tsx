/** Mount a screen inside <CaseApp> on happy-dom, against a CaseApi (usually the seeded mock). */
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach } from "vitest";

import type { CaseApi } from "../lib/api/client";
import { mockCaseApi, SEED_NOW } from "../lib/api/mock";
import { CaseApp } from "../lib/app-context";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const mounted: { root: Root; el: HTMLElement }[] = [];
afterEach(() => {
  for (const m of mounted.splice(0)) { act(() => m.root.unmount()); m.el.remove(); }
});

export async function flush(times = 4) {
  for (let i = 0; i < times; i++) await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
}

export async function mount(ui: ReactNode, api: CaseApi = mockCaseApi()) {
  const el = document.createElement("div");
  document.body.appendChild(el);
  const root = createRoot(el);
  mounted.push({ root, el });
  await act(async () => { root.render(<CaseApp api={api} now={() => SEED_NOW}>{ui}</CaseApp>); });
  await flush();
  return el;
}

/** An API whose named methods never answer (the loading state) or fail (the error state). */
export function withOverrides(base: CaseApi, over: Partial<CaseApi>): CaseApi {
  return { ...base, ...over };
}
export const never = () => new Promise<never>(() => {});

export function buttons(el: HTMLElement, name: string | RegExp): HTMLButtonElement[] {
  return [...el.querySelectorAll("button")].filter((b) =>
    typeof name === "string" ? b.textContent?.trim() === name : name.test(b.textContent ?? "")) as HTMLButtonElement[];
}
export function button(el: HTMLElement, name: string | RegExp): HTMLButtonElement {
  const b = buttons(el, name)[0];
  if (!b) throw new Error(`no button ${String(name)} in: ${el.textContent?.slice(0, 400)}`);
  return b;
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

export async function key(k: string) {
  await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: k, bubbles: true })); });
  await flush();
}

/** The control inside the <label> whose own text starts with `text`. */
export function field(el: HTMLElement, text: string): HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement {
  const label = [...el.querySelectorAll("label")].find((l) => (l.textContent ?? "").trim().startsWith(text));
  const c = label?.querySelector("input, select, textarea");
  if (!c) throw new Error(`no field ${text}`);
  return c as HTMLInputElement;
}
