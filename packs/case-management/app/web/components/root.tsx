"use client";
/** Every page's client root: the API, the signed-in user, the branding, the shell. */
import type { ReactNode } from "react";

import { appApi } from "../lib/api";
import { CaseApp } from "../lib/app-context";
import { Shell } from "./shell";

export function Root({ active, children }: { active: string; children: ReactNode }) {
  return <CaseApp api={appApi()}><Shell active={active}>{children}</Shell></CaseApp>;
}
