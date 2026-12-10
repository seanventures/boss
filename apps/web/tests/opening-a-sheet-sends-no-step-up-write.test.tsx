// @vitest-environment happy-dom
/**
 * OPENING A SHEET SENDS NO STEP-UP WRITE (re-walk 4, R4-7).
 *
 * Library › "Set up the sample project" opened Add a project's sample confirm, and the sheet's
 * repository read (useRegistry) silently sent POST /v1/github/repos/refresh — a
 * `repository:register` write, a step-up permission — which came back 401 step_up_required with
 * nothing on screen. The re-read of push dates is now a press ("Read push dates"); opening the
 * sheet, on any door, sends only reads.
 */
import React from "react";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PERMISSION_META, isPermission } from "../lib/identity/permissions.gen";
import { WRITE_HELPERS, WRITE_OPS } from "../lib/identity/write-permissions";

import { AddProjectSheet } from "../app/start-project/add-project";
import { mountAs, registryFixture, settle, stubFetch, unmount } from "./_helpers/multirepo-fixtures";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
afterEach(() => unmount());

/** A registry whose rows were listed before the push time was kept: the case that sent the write. */
function undated() {
  const reg = registryFixture();
  return { ...reg, items: reg.items.map((r) => ({ ...r, pushed_at: null })) };
}

describe("Add a project opened on the sample door", () => {
  it("reads only: no POST /v1/github/repos/refresh (nor any other write) on open", async () => {
    const calls = stubFetch((c) => (c.path === "/v1/github/repos" ? { body: undated() } : undefined));
    window.history.replaceState(null, "", "/?area=project&new_project=sample&sample=api-partner-onboarding");
    await mountAs(<AddProjectSheet projectId="p1" homeId="p1" startKind="sample" onClose={() => {}} onForm={() => {}} go={vi.fn()} />);
    await settle();
    expect(calls.some((c) => c.path === "/v1/github/repos")).toBe(true);
    expect(calls.filter((c) => c.path === "/v1/github/repos/refresh")).toEqual([]);
    expect(calls.filter((c) => c.method !== "GET" && !c.path.endsWith("/load"))).toEqual([]);
  });
  // The press itself ("Read push dates" → one POST) is held in start-a-project.test.tsx 03-11.
});

// ── THE CLASS, AS A GUARD ─────────────────────────────────────────────────────────────────────
// Re-walk 4 found the same mistake three times (the repo refresh here, Setup's repo_signin and
// repo_app): a write whose permission needs step-up, sent from an effect — so on open, in the
// background, where a lapsed second factor is a silent refusal. No effect may do that: a
// step-up write is a press. Scanned: every useEffect / useLayoutEffect body in app, components
// and lib, plus the body of each same-file function it calls (one level: `load()`, `reload()`).

const ROOT = process.cwd();
const stepUp = (gate: unknown): boolean => {
  const all = Array.isArray(gate) ? gate : [gate];
  return all.some((g) => typeof g === "string" && isPermission(g) && PERMISSION_META[g].stepUp);
};

/** Calls that send a step-up write: `fn(…, "op"` for a dispatcher's op, `name(` for a helper. */
type Pattern = { what: string; re: RegExp };
const PATTERNS: Pattern[] = [];
for (const [key, ops] of Object.entries(WRITE_OPS)) {
  const fn = key.split("#")[1];
  for (const [op, gate] of Object.entries(ops)) {
    if (!stepUp(gate)) continue;
    PATTERNS.push({ what: `${fn} ${op} (${gate})`, re: new RegExp(`\\b${fn.replace(".", "\\.")}\\s*(?:<[^>]*>)?\\s*\\([^)]*?["'\`]${op}["'\`]`) });
  }
}
for (const [key, gate] of Object.entries(WRITE_HELPERS)) {
  if (!stepUp(gate)) continue;
  const name = key.split("#")[1];
  PATTERNS.push({ what: `${name} (${String(gate)})`, re: new RegExp(`(?<![\\w.])${name.replace(".", "\\.")}\\s*(?:<[^>]*>)?\\(`) });
}
// Identity-API writes the registry above does not list.
PATTERNS.push({ what: "multirepo.refresh (repository:register)", re: /\bmultirepo\.refresh\s*\(/ });

/** Effects that send a step-up write ON PURPOSE, each the continuation of the person's own press. */
const PRESS_CONTINUATIONS: Record<string, string> = {
  "app/setup/subscription-sign-in.tsx: setupWrite sign_in_start (model_provider:manage)":
    "runs on mount only with autoStart, which the Sign in press that opened the drawer sets; not background, so step-up asks",
  "app/setup/subscription-sign-in.tsx: setupWrite sign_in_cancel (model_provider:manage)":
    "the drawer's close tearing down a sign-in the person started (the provider holds one session)",
};

function files(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    if (name === "node_modules" || name.startsWith(".")) continue;
    const p = join(dir, name);
    if (statSync(p).isDirectory()) files(p, out);
    else if (/\.(ts|tsx)$/.test(name) && !/\.d\.ts$/.test(name)) out.push(p);
  }
  return out;
}

/** The text from `open` (an index of "(" or "{") to its matching close. */
function balanced(src: string, open: number): string {
  const o = src[open], c = o === "(" ? ")" : "}";
  let depth = 0;
  for (let i = open; i < src.length; i++) {
    if (src[i] === o) depth++;
    else if (src[i] === c && --depth === 0) return src.slice(open, i + 1);
  }
  return src.slice(open);
}

/** A same-file function's body: `const name = (async) (…) => {…}`, `useCallback(… => {…})`, `function name(…) {…}`. */
function bodyOf(src: string, name: string): string {
  const m = new RegExp(`(?:const|let)\\s+${name}\\s*=|function\\s+${name}\\s*\\(`).exec(src);
  if (!m) return "";
  const from = m.index + m[0].length;
  const arrow = src.indexOf("=>", from);
  const brace = src.indexOf("{", arrow >= 0 && arrow - from < 400 ? arrow : from);
  return brace >= 0 ? balanced(src, brace) : "";
}

function effectSteps(src: string): string[] {
  const out: string[] = [];
  for (const m of src.matchAll(/\buse(?:Layout)?Effect\s*\(/g)) {
    const body = balanced(src, m.index! + m[0].length - 1);
    out.push(body);
    for (const call of body.matchAll(/(?<![\w.])([a-zA-Z_]\w*)\s*\(/g)) {
      const name = call[1];
      if (/^(use\w*|if|for|while|switch|return|void|set[A-Z]\w*|setTimeout|clearTimeout|Promise|fetch)$/.test(name)) continue;
      const inner = bodyOf(src, name);
      if (inner) out.push(inner);
    }
  }
  return out;
}

describe("guard: no effect sends a write whose permission needs step-up", () => {
  it("the scan knows the step-up writes (repo_signin, repo_app, repo_select, the repo refresh)", () => {
    const names = PATTERNS.map((p) => p.what).join(" | ");
    expect(names).toContain("setupWrite repo_signin");
    expect(names).toContain("setupWrite repo_app");
    expect(names).toContain("multirepo.refresh");
  });

  it("finds it in a fixture (an effect, directly and through a same-file load())", () => {
    const direct = `useEffect(() => { void setupWrite<X>(p, "repo_app", {}, { background: true }); }, [p]);`;
    const via = `const load = async () => { await setupWrite(projectId, "repo_signin", {}); };\nuseEffect(() => { void load(); }, []);`;
    const pressed = `const load = async () => { await setupWrite(projectId, "repo_signin", {}); };\n<button onClick={load} />; useEffect(() => { void idGet("/x"); }, []);`;
    const hit = (src: string) => effectSteps(src).some((b) => PATTERNS.some((p) => p.re.test(b)));
    expect(hit(direct)).toBe(true);
    expect(hit(via)).toBe(true);
    expect(hit(pressed)).toBe(false);
  });

  it("app, components and lib: none", () => {
    const found: string[] = [];
    for (const dir of ["app", "components", "lib"]) {
      for (const f of files(join(ROOT, dir))) {
        const src = readFileSync(f, "utf8");
        if (!/use(?:Layout)?Effect/.test(src)) continue;
        for (const body of effectSteps(src)) {
          for (const p of PATTERNS) if (p.re.test(body)) found.push(`${f.slice(ROOT.length + 1)}: ${p.what}`);
        }
      }
    }
    expect([...new Set(found)].filter((f) => !(f in PRESS_CONTINUATIONS))).toEqual([]);
  });
});
