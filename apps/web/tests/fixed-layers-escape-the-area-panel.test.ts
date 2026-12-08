import { readdirSync, statSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it } from "vitest";

import { AREA_ENTER_ANIMATION, AREA_ENTER_KEYFRAMES, areaVisibilityCss } from "../lib/area-visibility";
import { cssOnly } from "./_helpers/source";

/**
 * A FIXED LAYER IS THE VIEWPORT'S, NEVER AN AREA PANEL'S.
 *
 * UI walk (merge wave) L-1: Workflows › Library's Add confirm opened about 1,500px below the
 * viewport and its Undo toast scrolled away, because the shared area transition left
 * `transform` on `section.panel-stack`. Any transform, filter, perspective, backdrop-filter,
 * will-change: transform or paint/layout containment on an ancestor makes it the containing
 * block of every position:fixed dialog, toast, drawer and popover inside it. Infra had already
 * hit it and switched its own animation off; every other area kept the bug.
 *
 * Pinned at the class: the area containers (the shell, the content column, the frame, its
 * sections, .panel-stack) carry none of those properties anywhere in the console's CSS, and the
 * generated area transition animates opacity only and keeps nothing once it ends.
 */

/** Properties that make an element the containing block of its position:fixed descendants. */
const TRAPS = /(?:^|[;{\s])(transform|filter|perspective|backdrop-filter|will-change|contain)\s*:\s*([^;}]+)/g;

function traps(body: string): string[] {
  const found: string[] = [];
  for (const m of body.matchAll(TRAPS)) {
    const [, prop, raw] = m;
    const value = raw.trim().replace(/\s*!important$/, "");
    if (value === "none" || value === "auto" || value === "initial" || value === "unset") continue;
    if (prop === "will-change" && !/transform|filter|perspective/.test(value)) continue;
    if (prop === "contain" && !/paint|layout|strict|content/.test(value)) continue;
    found.push(`${prop}: ${value}`);
  }
  return found;
}

function cssFiles(dir: string): string[] {
  const out: string[] = [];
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (name === "node_modules") continue;
    if (statSync(path).isDirectory()) out.push(...cssFiles(path));
    else if (name.endsWith(".css")) out.push(path);
  }
  return out;
}

/** Each rule's selector and body, @keyframes blocks left out (they are checked on their own). */
function rules(css: string): { selector: string; body: string }[] {
  const noKeyframes = css.replace(/@keyframes[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}/g, " ");
  return [...noKeyframes.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    .map((m) => ({ selector: m[1].trim().replace(/^@media[^{]*$/, "").trim(), body: m[2] }));
}

/** A selector whose subject is an area container: the element a fixed layer would resolve to. */
const AREA_CONTAINER = /(?:^|[\s>,])(?:\.panel-stack|\.frame|\.bx-content|\.bx-shell|\.frame\s*>\s*section)(?:\[[^\]]*\]|:[a-z-]+(?:\([^)]*\))?)*\s*$/;

describe("a fixed layer inside an area is the viewport's", () => {
  const files = cssFiles("app");

  it("reads the console's stylesheets (a real check)", () => {
    expect(files.length).toBeGreaterThan(20);
    expect(files.some((f) => f.endsWith("globals.css"))).toBe(true);
  });

  it("no area container carries a transform, filter, perspective or containment", () => {
    const offenders: string[] = [];
    for (const file of files) {
      for (const { selector, body } of rules(cssOnly(file))) {
        for (const part of selector.split(",")) {
          if (!AREA_CONTAINER.test(part.trim())) continue;
          for (const t of traps(body)) offenders.push(`${file}: ${part.trim()} { ${t} }`);
        }
      }
    }
    expect(offenders, offenders.join("\n")).toEqual([]);
  });

  it("the area transition animates opacity only and keeps nothing once it ends", () => {
    const css = areaVisibilityCss(["workflows", "infra"]);
    expect(css).toContain(`animation: ${AREA_ENTER_ANIMATION};`);
    expect(AREA_ENTER_ANIMATION).toMatch(/\bbackwards$/);
    expect(AREA_ENTER_ANIMATION).not.toMatch(/\b(both|forwards)\b/);
    const globals = cssOnly("app/globals.css");
    const frames = globals.match(new RegExp(`@keyframes ${AREA_ENTER_KEYFRAMES}\\s*\\{((?:[^{}]*\\{[^{}]*\\})*)[^{}]*\\}`));
    expect(frames, `@keyframes ${AREA_ENTER_KEYFRAMES} is in globals.css`).not.toBeNull();
    expect(traps(frames![1])).toEqual([]);
    expect(frames![1]).toContain("opacity");
  });
});
