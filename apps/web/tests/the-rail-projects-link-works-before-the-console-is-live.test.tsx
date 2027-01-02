// @vitest-environment happy-dom
/**
 * FIRST-RUN WALK 2027-01-01 (a loaded laptop, pages taking 30 s and more): the rail's Projects
 * "opened the Command Center" and its list stayed grey skeleton bars for 20 s and more.
 *
 *   * Projects is a LINK to the Projects page: a press before the console is live (a plain
 *     button did nothing then) opens it; once live, a plain click is the shell's soft move.
 *   * While the project summary loads, the rail lists the shell's own project names (the home
 *     project left out), never grey bars.
 */
import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PROJECTS_HREF, ProjectsNav } from "../app/projects/nav";

let root: Root | null = null;
let host: HTMLElement | null = null;

afterEach(() => {
  act(() => root?.unmount());
  host?.remove();
  root = null; host = null;
  vi.unstubAllGlobals();
});

async function mount(node: React.ReactElement) {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root!.render(node));
}

const ITEMS = [{ id: "default", name: "Default project" }, { id: "idea-wall", name: "Idea wall" }, { id: "word-of-the-day", name: "Word of the day" }];

describe("the rail's Projects", () => {
  it("is a link to the Projects page, and a plain click is the shell's soft move", async () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => undefined)));   // the summary never answers
    const onGo = vi.fn();
    await mount(<ProjectsNav items={ITEMS} homeId="default" active="overview" activeProjectId={null} onGo={onGo} open onToggle={() => undefined} />);
    const link = host!.querySelector<HTMLAnchorElement>('[data-area-nav="projects"]')!;
    expect(link.tagName).toBe("A");
    expect(link.getAttribute("href")).toBe(PROJECTS_HREF);
    const press = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    await act(async () => { link.dispatchEvent(press); });
    expect(onGo).toHaveBeenCalledTimes(1);
    expect(press.defaultPrevented).toBe(true);
    // A new-tab click is the browser's.
    const newTab = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, metaKey: true });
    await act(async () => { link.dispatchEvent(newTab); });
    expect(onGo).toHaveBeenCalledTimes(1);
    expect(newTab.defaultPrevented).toBe(false);
  });

  it("lists the shell's project names while the summary loads, never grey bars", async () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => undefined)));
    await mount(<ProjectsNav items={ITEMS} homeId="default" active="overview" activeProjectId={null} onGo={() => undefined} open onToggle={() => undefined} />);
    expect(host!.querySelector("[data-testid=nav-projects-loading]")).toBeNull();
    expect(host!.querySelector("[data-testid=nav-project-idea-wall]")?.textContent).toContain("Idea wall");
    expect(host!.querySelector("[data-testid=nav-project-default]")).toBeNull();
    expect(host!.querySelector<HTMLAnchorElement>("[data-testid=nav-all-projects]")?.getAttribute("href")).toBe(PROJECTS_HREF);
  });
});
