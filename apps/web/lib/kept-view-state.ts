"use client";

/**
 * A VIEW'S OPEN/CLOSED CHOICES OUTLIVE A DETOUR (UI re-walk 2 M-8).
 *
 * Library › See all › Start opens the start form IN PLACE of the Library, which unmounts it;
 * closing the form brought the Library back collapsed to its strip, so the person had to open
 * See all again to reach the pack they were on. A choice like that (See all open, a filter, a
 * section folded) is kept for the browser tab (sessionStorage), per project, and read back when
 * the view mounts again. Read after mount, so the server render and the first client render
 * agree; storage that throws (a private window) just means the default.
 */
import { useCallback, useEffect, useState } from "react";

const PREFIX = "boss.view.";

export function readKept(key: string): string | null {
  try { return window.sessionStorage.getItem(PREFIX + key); } catch { return null; }
}

export function writeKept(key: string, value: string | null): void {
  try {
    if (value === null) window.sessionStorage.removeItem(PREFIX + key);
    else window.sessionStorage.setItem(PREFIX + key, value);
  } catch { /* not kept: the default next time */ }
}

/** `useState` for a string (or null) that is kept across the view's unmount. */
export function useKeptState(key: string, initial: string | null): [string | null, (v: string | null) => void] {
  const [value, setValue] = useState<string | null>(initial);
  useEffect(() => {
    const kept = readKept(key);
    setValue(kept ?? initial);
    // Only when the key changes (another project): `initial` is the default, not a value.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  const set = useCallback((v: string | null) => {
    setValue(v);
    writeKept(key, v === initial ? null : v);
  }, [key, initial]);
  return [value, set];
}

/** A kept yes/no. */
export function useKeptFlag(key: string, initial = false): [boolean, (v: boolean) => void] {
  const [raw, setRaw] = useKeptState(key, initial ? "1" : "0");
  const set = useCallback((v: boolean) => setRaw(v ? "1" : "0"), [setRaw]);
  return [raw === "1", set];
}
