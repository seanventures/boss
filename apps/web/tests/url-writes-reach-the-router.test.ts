// @vitest-environment happy-dom
/**
 * A URL A PANEL WRITES REACHES THE ROUTER (re-walk 3 Q-6; lib/url-write).
 *
 * Knowledge Graph's arrival dropped its one-shot `kg_focus` with
 * `replaceState(window.history.state, …)`. Inside the console that state carries Next's `__NA`
 * marker, and Next's patched history then skips syncing the router: the router kept the old URL
 * and wrote `kg_focus=dq-rulebook` back when Add a project opened. Enforced over every source
 * file: no write passes Next's state along with a new URL, and the helpers pass none.
 */
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";

import { pushUrl, replaceUrl } from "../lib/url-write";

const ROOT = join(__dirname, "..");

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (["node_modules", "node_modules.off", ".next", "tests"].includes(name)) return [];
    if (statSync(path).isDirectory()) return sources(path);
    return /\.(ts|tsx)$/.test(name) ? [path] : [];
  });
}
const code = (text: string) =>
  text.split("\n").filter((l) => !/^\s*(\/\/|\*|\/\*)/.test(l)).join("\n");

afterEach(() => { vi.restoreAllMocks(); window.history.replaceState(null, "", "/"); });

describe("a URL a panel writes reaches the router", () => {
  it("no source file hands Next's own history state to a write that changes the URL", () => {
    const files = [...sources(join(ROOT, "app")), ...sources(join(ROOT, "lib")), ...sources(join(ROOT, "components"))];
    const offenders: string[] = [];
    for (const f of files) {
      const text = code(readFileSync(f, "utf8"));
      // `(push|replace)State(<state built from history.state>, "", <url>)`, unless the URL is the
      // one already shown (a marker on the current entry, like the project drawer's `pxDrawer`).
      const calls = text.matchAll(/history\.(?:push|replace)State\(([^;]*?history\.state[^;]*?),\s*["'`]{2},\s*([^)]*)\)/g);
      for (const m of calls) {
        if (m[2].trim() === "window.location.href") continue;
        offenders.push(`${relative(ROOT, f)}: ${m[0].slice(0, 80)}`);
      }
    }
    expect(offenders).toEqual([]);
  });

  it("the helpers write with no state, so Next's patched history syncs the router", () => {
    window.history.replaceState({ __NA: true }, "", "/?area=knowledge&kg_focus=dq-rulebook");
    const replace = vi.spyOn(window.history, "replaceState");
    const push = vi.spyOn(window.history, "pushState");
    replaceUrl("/?area=knowledge");
    pushUrl("/?area=knowledge&new_project=1");
    expect(replace).toHaveBeenCalledWith(null, "", "/?area=knowledge");
    expect(push).toHaveBeenCalledWith(null, "", "/?area=knowledge&new_project=1");
    expect(window.location.search).toBe("?area=knowledge&new_project=1");
  });
});
