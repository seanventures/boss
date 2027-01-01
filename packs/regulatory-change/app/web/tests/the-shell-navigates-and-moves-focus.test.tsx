/** The shell: one nav, aria-current on the open view, focus on the new view's heading, and a
 * control opened from any view with a way back. Also the responsive breakpoints the pack promises. */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

import { RegChangeApp } from "../components/shell";
import { mockRegApi } from "../lib/api/mock";
import { a11yProblems, button, click, mount, TODAY } from "./_render";

describe("the shell", () => {
  it("switches views, marks the current one and moves focus to its heading", async () => {
    const el = await mount(<RegChangeApp api={mockRegApi("owner-2")} today={TODAY} />);
    expect(el.querySelector("[aria-current=page]")?.textContent).toBe("Inbox");
    expect(document.activeElement?.tagName).not.toBe("H1"); // first load leaves focus alone
    for (const [tab, heading] of [["Obligations", "Obligations"], ["Gaps", "Gaps"], ["Report", "Report"]]) {
      await click(button(el, tab));
      expect(el.querySelector("[aria-current=page]")?.textContent).toBe(tab);
      expect(document.activeElement?.textContent).toBe(heading);
      expect(a11yProblems(el)).toEqual([]);
    }
    expect(el.querySelector(".ra-me")?.textContent).toBe("Owner Two");
    expect(el.querySelector("a.ra-skip")?.getAttribute("href")).toBe("#ra-main");
  });

  it("opens a control from the register and comes back", async () => {
    const el = await mount(<RegChangeApp api={mockRegApi("lead-1")} initial="register" today={TODAY} />);
    await click(button(el, "ctl-300"));
    expect(document.activeElement?.textContent).toContain("ctl-300");
    expect(el.querySelector("[aria-current=page]")).toBeNull();
    await click(button(el, "← Back"));
    expect(document.activeElement?.textContent).toBe("Obligations");
  });
});

describe("the stylesheet", () => {
  const css = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "..", "styles", "reg-change.css"), "utf8");
  it("is mobile first with the 768 and 1280 px steps, dark mode and reduced motion", () => {
    expect(css).toMatch(/@media \(min-width: 768px\)/);
    expect(css).toMatch(/@media \(min-width: 1280px\)/);
    expect(css).toMatch(/prefers-color-scheme: dark/);
    expect(css).toMatch(/prefers-reduced-motion/);
    expect(css).toMatch(/\.ra-cards td::before \{ content: attr\(data-label\)/);
  });
  it("keeps touch targets at 44 px and a visible focus ring", () => {
    expect((css.match(/min-height: 44px/g) ?? []).length).toBeGreaterThanOrEqual(4);
    expect(css).toMatch(/:focus-visible \{ outline: 3px solid/);
  });
});
