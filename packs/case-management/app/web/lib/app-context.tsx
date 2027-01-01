"use client";
/**
 * One context carries the API, the signed-in user and the overlay's UI config to every screen.
 * Tests mount a screen inside <CaseApp api={mockCaseApi(...)}> and get the same wiring.
 */
import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";

import type { CaseApi } from "./api/client";
import { ApiError } from "./api/client";
import type { Me, UiConfig } from "./api/types";

type Ctx = { api: CaseApi; me: Me; config: UiConfig; now: () => number };

const AppCtx = createContext<Ctx | null>(null);

export function useApp(): Ctx {
  const c = useContext(AppCtx);
  if (!c) throw new Error("useApp outside <CaseApp>");
  return c;
}

export type Load<T> =
  | { status: "loading" }
  | { status: "error"; message: string; code?: number }
  | { status: "ready"; data: T };

/** Load once per `key`; `reload()` fetches again; `set()` swaps in what a write returned. */
export function useLoad<T>(fn: () => Promise<T>, key: string): Load<T> & { reload: () => void; set: (v: T) => void } {
  const [state, setState] = useState<Load<T>>({ status: "loading" });
  const [tick, setTick] = useState(0);
  useEffect(() => {
    let live = true;
    setState({ status: "loading" });
    fn().then(
      (data) => { if (live) setState({ status: "ready", data }); },
      (e: unknown) => { if (live) setState({ status: "error", message: errorText(e), code: e instanceof ApiError ? e.status : undefined }); },
    );
    return () => { live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, tick]);
  const reload = useCallback(() => setTick((t) => t + 1), []);
  const set = useCallback((data: T) => setState({ status: "ready", data }), []);
  return { ...state, reload, set };
}

export function errorText(e: unknown): string {
  if (e instanceof ApiError) return e.message;
  if (e instanceof Error) return e.message;
  return "Something went wrong.";
}

/** Apply the overlay's branding as theme tokens (SPEC §9 `branding.*`). */
export function brandStyle(config: UiConfig): Record<string, string> {
  const c = /^#[0-9a-fA-F]{6}$/.test(config.branding.primary_color) ? config.branding.primary_color : "#2457C5";
  return { "--accent": c } as Record<string, string>;
}

export function CaseApp(props: { api: CaseApi; children: ReactNode; now?: () => number }) {
  const boot = useLoad(async () => {
    const [me, config] = await Promise.all([props.api.me(), props.api.config()]);
    return { me, config };
  }, "boot");
  if (boot.status === "loading") return <div className="cm-boot" role="status">Loading…</div>;
  if (boot.status === "error") {
    if (boot.code === 401) {
      return (
        <div className="cm-boot" role="alert">
          <p>You are signed out.</p>
          <a className="cm-btn cm-btn-primary" href="/signin">Sign in</a>
        </div>
      );
    }
    return (
      <div className="cm-boot" role="alert">
        <p>{boot.message}</p>
        <button type="button" className="cm-btn" onClick={boot.reload}>Try again</button>
      </div>
    );
  }
  const value: Ctx = { api: props.api, me: boot.data.me, config: boot.data.config, now: props.now ?? Date.now };
  return (
    <AppCtx.Provider value={value}>
      <div className="cm-app" style={brandStyle(boot.data.config)}>{props.children}</div>
    </AppCtx.Provider>
  );
}
