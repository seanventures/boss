/**
 * Moving to another area keeps who you are, the project and the dock — and nothing of the area
 * left behind; a drawer opens over the page you are on (UI re-walk 4, R4-11 / R4-12).
 *
 * Skills & MCP opened as `area=skills&view=deploys` (Infra's `view` kept): moveToArea dropped a
 * list of known keys, and every key nobody had listed rode along. It keeps a list now. And a
 * build opened from Repo › Commits dropped `tab=repo&rv=commits`, so the page behind the drawer
 * became the Overview and Esc did not return to the commits.
 */
import { describe, expect, it } from "vitest";

import { moveToArea } from "../app/url-intent";
import { pxHref } from "../lib/project-experience";

describe("moveToArea", () => {
  it("drops every key of the area left behind, listed or not", () => {
    const p = moveToArea(new URLSearchParams(
      "org=o1&project_id=p1&area=infra&view=deploys&host=h1&tab=fleet&ref=7a89ce6&agent=wfr_1&dock_mode=discuss"), "skills");
    expect(Object.fromEntries(p)).toEqual({ org: "o1", project_id: "p1", area: "skills", agent: "wfr_1", dock_mode: "discuss" });
  });
  it("the same area keeps its own params", () => {
    const p = moveToArea(new URLSearchParams("org=o1&area=infra&view=deploys"), "infra");
    expect(p.get("view")).toBe("deploys");
  });
});

describe("a drawer link", () => {
  const here = "?org=o1&project_id=p1&area=project&tab=repo&rv=commits&ref=main";
  it("opens over the page you are on, which stays behind it", () => {
    const href = pxHref("/?project_id=p1&area=project&drawer=build:crun_1", here);
    const q = new URLSearchParams(href.split("?")[1]);
    expect(q.get("drawer")).toBe("build:crun_1");
    expect(q.get("tab")).toBe("repo");
    expect(q.get("rv")).toBe("commits");
    expect(q.get("org")).toBe("o1");
  });
  it("a link to another place still drops this page's state", () => {
    const q = new URLSearchParams(pxHref("/?project_id=p1&area=project&tab=runs", here).split("?")[1]);
    expect(q.get("rv")).toBeNull();
    expect(q.get("tab")).toBe("runs");
    const other = new URLSearchParams(pxHref("/?project_id=p2&area=project&drawer=build:crun_9", here).split("?")[1]);
    expect(other.get("rv")).toBeNull();                         // another project's drawer: its own page
  });
});
