/**
 * Driving the console's styled picker (components/pick-select.tsx) the way a person does: the
 * button carries the chosen value (`data-value`); its options are read by opening it.
 */
import { act } from "react";

const flush = async () => { await act(async () => { for (let i = 0; i < 6; i++) await Promise.resolve(); await new Promise((r) => setTimeout(r, 0)); }); };

/** Every styled picker under `root`. */
export function pickers(root: ParentNode = document): HTMLButtonElement[] {
  return [...root.querySelectorAll<HTMLButtonElement>("button.ps-btn")];
}

/** The chosen value. */
export const pickValue = (el: Element | null): string => (el as HTMLElement | null)?.dataset.value ?? "";

/** The options, in order: open the list, read it, close it again. */
export async function pickOptions(el: Element | null): Promise<{ value: string; label: string; disabled: boolean }[]> {
  const button = el as HTMLButtonElement | null;
  if (!button) throw new Error("no picker");
  await act(async () => { button.click(); });
  await flush();
  const id = button.getAttribute("data-testid");
  const pop = document.querySelector(`[data-testid="${id}-pop"]`);
  const out = [...(pop?.querySelectorAll<HTMLButtonElement>(".ps-opt") ?? [])].map((o) => ({
    value: o.dataset.value ?? "", label: o.querySelector(".ps-v")?.textContent ?? "", disabled: o.disabled }));
  await act(async () => { window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
  await flush();
  return out;
}

/** Pick `value`: open the list and press the option. */
export async function pickSet(el: Element | null, value: string): Promise<void> {
  const button = el as HTMLButtonElement | null;
  if (!button) throw new Error("no picker");
  await act(async () => { button.click(); });
  await flush();
  const id = button.getAttribute("data-testid");
  const opt = [...document.querySelectorAll<HTMLElement>(`[data-testid="${id}-opt"]`)].find((o) => o.dataset.value === value);
  if (!opt) throw new Error(`no option ${value} in ${id}`);
  await act(async () => { opt.click(); });
  await flush();
}
