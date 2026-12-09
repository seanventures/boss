"use client";
/**
 * THE CONSOLE'S ONE-CHOICE PICKER, never a native <select> (re-walk 4, R4-9: Runs' "All
 * workflows", the start form's Stack, Secrets' Kind and Backend, and Deploys' App and Env were
 * still browser selects — the OS's white list on a dark console, raw values like `api_token`
 * as the words, no tooltips; the same class as M-13 and Q-12 on the Repo tab).
 *
 * A styled button (its icon, the chosen option's words, a caret) opens a listbox in an
 * AnchoredPop, so no sheet or toolbar can clip it. Every option is in words, its detail in the
 * tooltip; an option that cannot be picked here is listed, disabled, with why. The keyboard
 * works: ↓/↑ (and Home/End) move between options, Enter picks, Esc closes and gives focus back.
 *
 * Test ids: the button `testId` (with `data-value` = the chosen value), each option
 * `${testId}-opt` with its `data-value`.
 */
import React, { useEffect, useRef, useState } from "react";
import { CaretDown, Check } from "@phosphor-icons/react";

import { AnchoredPop } from "./anchored-pop";
import "./pick-select.css";

export type PickChoice = {
  value: string;
  /** The words the person reads. */
  label: string;
  /** A short note beside the words (a count, "off here"). */
  note?: string;
  /** The option's tooltip: the detail, or the raw value. */
  tip?: string;
  /** Listed, but not pickable; the tip says why. */
  disabled?: boolean;
};

export function PickSelect({ value, choices, onChange, label, testId, tip, icon, id, wide = false, disabled = false,
                             autoFocus = false, busy = false, refused, permission }: {
  value: string;
  choices: PickChoice[];
  onChange: (value: string) => void;
  /** The control's name, said before the chosen words ("Workflow", "Kind"). */
  label: string;
  testId: string;
  /** The button's tooltip. */
  tip?: string;
  /** A phosphor icon before the words. */
  icon?: React.ReactNode;
  id?: string;
  /** Fill the field's width (a form field) rather than size to the words (a toolbar filter). */
  wide?: boolean;
  disabled?: boolean;
  autoFocus?: boolean;
  /** A save in flight (aria-busy). */
  busy?: boolean;
  /** The viewer may not change it (components/gated useGate().reason): shown, says why, never opens. */
  refused?: string | null;
  /** The permission a change needs, for the pre-greyed guard (data-permission). */
  permission?: string;
}) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLSpanElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const now = choices.find((c) => c.value === value) ?? choices[0];
  // On open, the chosen option takes focus, so ↓/↑ start from it.
  useEffect(() => {
    if (!open) return;
    const t = window.setTimeout(() => {
      const items = [...(list.current?.querySelectorAll<HTMLElement>("[data-pop-item]:not([disabled])") ?? [])];
      (items.find((el) => el.dataset.value === (now?.value ?? "")) ?? items[0])?.focus();
    }, 0);
    return () => window.clearTimeout(t);
  }, [open, now?.value]);
  const pick = (c: PickChoice) => {
    if (c.disabled) return;
    setOpen(false);
    if (c.value !== value) onChange(c.value);
    box.current?.querySelector<HTMLElement>("button")?.focus();
  };
  return (
    <span className="ps" data-wide={wide ? "" : undefined} ref={box}>
      <button type="button" id={id} className="ps-btn" data-testid={testId} data-value={now?.value ?? ""} disabled={disabled}
              autoFocus={autoFocus} aria-busy={busy || undefined} aria-disabled={refused ? true : undefined} data-permission={permission}
              aria-haspopup="listbox" aria-expanded={open} aria-label={`${label}: ${now?.label ?? ""}`}
              title={refused || (now?.tip ? `${tip ?? label} · ${now.tip}` : tip ?? label)}
              onClick={() => { if (!refused) setOpen((v) => !v); }}
              onKeyDown={(e) => { if (!refused && (e.key === "ArrowDown" || e.key === "ArrowUp") && !open) { e.preventDefault(); setOpen(true); } }}>
        {icon}
        <span className="ps-v">{now?.label ?? ""}</span>
        {now?.note ? <span className="ps-note">{now.note}</span> : null}
        <CaretDown size={11} weight="bold" aria-hidden className="ps-caret" />
      </button>
      {open ? (
        <AnchoredPop anchor={box} onClose={() => setOpen(false)} className="ps-pop" role="listbox" aria-label={label} data-testid={`${testId}-pop`}>
          <div ref={list} className="ps-list">
            {choices.map((c) => (
              <button key={c.value} type="button" role="option" aria-selected={c.value === now?.value} className="ps-opt"
                      data-pop-item="" data-testid={`${testId}-opt`} data-value={c.value} disabled={c.disabled}
                      title={c.tip ?? c.label} onClick={() => pick(c)}>
                {c.value === now?.value ? <Check size={11} weight="bold" aria-hidden /> : <span className="ps-tick" aria-hidden />}
                <span className="ps-v">{c.label}</span>
                {c.note ? <span className="ps-note">{c.note}</span> : null}
              </button>
            ))}
          </div>
        </AnchoredPop>
      ) : null}
    </span>
  );
}
