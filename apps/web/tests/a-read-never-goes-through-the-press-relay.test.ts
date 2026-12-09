/**
 * A read never goes through the press relay; the relay only ever runs a server action (review
 * of #506).
 *
 * callAction runs its function through app/press-relay.ts — itself a "use server" action — so in
 * a browser it can only take a SERVER ACTION: React refuses a browser function passed to it
 * ("Client Functions cannot be passed directly to Server Functions"), and the relay's call is a
 * POST the console's write watcher counts as a write. Vitest cannot see either (there the relay
 * is a plain function), so this test reads the source: every function handed to callAction is
 * imported from a "use server" module, and every browser read (lib/console-reads.ts) goes through
 * callRead, never callAction.
 */
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, expect, it } from "vitest";

import { codeOnly } from "./_helpers/source";

const SCAN = ["app", "lib", "components"];
/** callAction's argument that is a server action handed in by name (ActionForm's `action` prop). */
const GENERIC: Record<string, string> = {
  "app/client-forms.tsx action": "ActionForm: its `action` prop is the server action the form was given",
};

function sources(dir: string, out: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (name === "node_modules" || name.startsWith(".")) continue;
    if (statSync(path).isDirectory()) sources(path, out);
    else if (/\.(ts|tsx)$/.test(name) && !/\.test\./.test(name)) out.push(path);
  }
  return out;
}
function moduleOf(file: string, spec: string): string | null {
  const base = join(dirname(file), spec);
  return [".ts", ".tsx", "/index.ts", "/index.tsx"].map((x) => base + x).find((p) => existsSync(p)) ?? null;
}
const isServerModule = (path: string) => /^\s*["']use server["']/.test(readFileSync(path, "utf8"));
function importOf(code: string, name: string): string | null {
  const m = code.match(new RegExp(`import\\s*(?:type\\s+)?\\{[^}]*\\b${name}\\b[^}]*\\}\\s*from\\s*["']([^"']+)["']`));
  return m ? m[1] : null;
}

describe("the press relay runs server actions only", () => {
  it("every function handed to callAction is imported from a \"use server\" module", () => {
    const offenders: string[] = [];
    for (const file of SCAN.flatMap((d) => sources(d))) {
      if (file === "lib/call-action.ts") continue;
      const code = codeOnly(file);
      for (const m of code.matchAll(/\bcallAction\(\s*([A-Za-z_$][\w$]*)/g)) {
        const name = m[1];
        if (`${file} ${name}` in GENERIC) continue;
        const spec = importOf(code, name);
        const mod = spec ? moduleOf(file, spec) : null;
        if (!mod || !isServerModule(mod)) offenders.push(`${file}: callAction(${name}) — ${spec ? `from ${spec}` : "defined here"}`);
      }
    }
    expect(offenders, "a browser function goes through callRead, a server action through callAction").toEqual([]);
  });

  it("every browser read in lib/console-reads.ts goes through callRead, never callAction", () => {
    const readers = [...codeOnly("lib/console-reads.ts").matchAll(/export (?:async )?function (\w+)/g)].map((m) => m[1]);
    expect(readers.length).toBeGreaterThan(10);
    const viaAction: string[] = [];
    let viaRead = 0;
    for (const file of SCAN.flatMap((d) => sources(d))) {
      const code = codeOnly(file);
      for (const r of readers) {
        if (new RegExp(`\\bcallAction\\(\\s*${r}\\b`).test(code)) viaAction.push(`${file}: ${r}`);
        if (new RegExp(`\\bcallRead\\(\\s*${r}\\b`).test(code)) viaRead += 1;
      }
    }
    expect(viaAction).toEqual([]);
    expect(viaRead).toBeGreaterThan(10);
  });

  it("console-reads is a browser module, never a server action module", () => {
    expect(isServerModule("lib/console-reads.ts")).toBe(false);
  });
});
