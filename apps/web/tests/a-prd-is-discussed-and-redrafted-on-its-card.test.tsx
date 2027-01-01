// @vitest-environment happy-dom

import { readFileSync } from "node:fs";
import { join } from "node:path";
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PrdIteration } from "../app/prd-iteration";
import { approvable, diffSummary, parsePrdDiff, parsePrdThread } from "../lib/prd-iteration";
import { allByTestId, byTestId, mount, press, settle, type Mounted } from "./_helpers/infra-tab-render";

/**
 * "Request changes" on a PRD used to paste the note under the PRD and ask again. On the card
 * now: the PRD with a "Version N of N" selector and Compare, and a discussion with its author.
 * A message is sent once and answered (BOSS is writing… while it is); "Update PRD" asks for a
 * redraft, which arrives as a new version the reader is moved to, with what changed; two
 * versions compare section by section; Approve names the version and only the newest shows it.
 */

const V1 = "# PRD\n\n## Requirements\n\n- Sign up\n";
const V2 = "# PRD\n\n## Requirements\n\n- Sign up\n- Cap of 30\n";

function view(over: Record<string, unknown> = {}) {
  return {
    prd: { id: "prd_1", title: "Clubs", status: "draft", approved_version: null,
           card: { id: "dec_2", status: "pending", version: 1 } },
    current_version: 1,
    versions: [{ version: 1, markdown: V1, change_note: "", feedback: "", author: "panel" }],
    messages: [], busy: false, can_redraft: true, ...over,
  };
}

const redrafted = view({
  prd: { id: "prd_1", title: "Clubs", status: "draft", card: { id: "dec_3", status: "pending", version: 2 } },
  current_version: 2,
  versions: [{ version: 1, markdown: V1, change_note: "", author: "panel" },
             { version: 2, markdown: V2, change_note: "- Added a cap because you asked", author: "prd_author" }],
  messages: [
    { id: "m1", author_kind: "person", actor: "ceo", body: "Add a cap of 30", kind: "message", status: "done" },
    { id: "m2", author_kind: "agent", actor: "prd_author", body: "Done — cap added.", kind: "redraft", status: "done", version: 2 },
  ],
});

let m: Mounted | null = null;
afterEach(async () => { await m?.unmount(); m = null; vi.unstubAllGlobals(); });

function stubApi(replies: { get: unknown[] }) {
  const calls: { method: string; path: string; body: unknown }[] = [];
  let gets = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    calls.push({ method, path: String(url), body: init?.body ? JSON.parse(String(init.body)) : null });
    if (String(url).includes("/diff?")) {
      return Response.json({ from: 1, to: 2, counts: { same: 1, changed: 1, added: 0, removed: 0 },
        sections: [{ heading: "Requirements", status: "changed", added: 1, removed: 0,
                     lines: [{ op: " ", text: "- Sign up" }, { op: "+", text: "- Cap of 30" }] }] });
    }
    if (method === "POST") return Response.json({ turn_id: "m2" }, { status: 202 });
    const r = replies.get[Math.min(gets, replies.get.length - 1)];
    gets += 1;
    return Response.json(r);
  }));
  return calls;
}

describe("a PRD is discussed and redrafted on its card", () => {
  it("sends Update PRD once, shows BOSS writing, then moves to the new version", async () => {
    const writing = view({ busy: true, messages: [
      { id: "m1", author_kind: "person", actor: "ceo", body: "Add a cap of 30", kind: "message", status: "done" },
      { id: "m2", author_kind: "agent", actor: "prd_author", body: "", kind: "reply", status: "pending" }] });
    const calls = stubApi({ get: [view(), writing, redrafted] });
    m = await mount(<PrdIteration decisionId="dec_1" open pollMs={5} />);
    await settle(() => !!byTestId("prdi-version"), "thread loaded");
    expect((byTestId("prdi-version") as HTMLSelectElement).selectedOptions[0].textContent).toBe("Version 1 of 1");
    expect(byTestId("prdi-compare")).toBeNull();

    const input = byTestId("prdi-input") as HTMLTextAreaElement;
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
    const { act } = await import("react");
    await act(async () => { setter.call(input, "Add a cap of 30"); input.dispatchEvent(new Event("input", { bubbles: true })); });
    await press(byTestId("prdi-redraft"), "Update PRD");
    const posts = calls.filter((c) => c.method === "POST");
    expect(posts).toHaveLength(1);
    expect(posts[0].path).toBe("/api/prd-iteration/dec_1/messages");
    expect(posts[0].body).toEqual({ body: "Add a cap of 30", wants: "redraft" });
    await settle(() => !!byTestId("prdi-writing") || !!byTestId("prdi-message-version"), "writing or done");
    await settle(() => !!byTestId("prdi-message-version"), "the redraft arrived");

    const pick = byTestId("prdi-version") as HTMLSelectElement;
    expect(pick.selectedOptions[0].textContent).toBe("Version 2 of 2");
    expect(byTestId("prdi-markdown")?.textContent).toContain("Cap of 30");
    expect(byTestId("prdi-what-changed")?.textContent).toContain("Added a cap because you asked");
    expect(byTestId("prdi-approve")?.textContent).toBe("Approve v2");
    expect(allByTestId("prdi-message").map((x) => x.dataset.kind)).toEqual(["message", "redraft"]);
  });

  it("compares two versions section by section", async () => {
    stubApi({ get: [redrafted] });
    m = await mount(<PrdIteration decisionId="dec_1" open />);
    await settle(() => !!byTestId("prdi-compare"), "compare offered");
    const cmp = byTestId("prdi-compare") as HTMLSelectElement;
    const { act } = await import("react");
    await act(async () => { cmp.value = "1"; cmp.dispatchEvent(new Event("change", { bubbles: true })); });
    await settle(() => !!byTestId("prdi-diff"), "diff shown");
    const sec = allByTestId("prdi-diff-section");
    expect(sec).toHaveLength(1);
    expect(sec[0].dataset.status).toBe("changed");
    expect(sec[0].querySelector(".prdi-add")?.textContent).toContain("+ - Cap of 30");
    expect(byTestId("prdi-diff")?.textContent).toContain("v1 → v2 · 1 changed (sections)");
  });

  it("offers Approve only for the newest version on its open card", () => {
    const t = parsePrdThread(redrafted)!;
    expect(approvable(t, 2)).toBe(true);
    expect(approvable(t, 1)).toBe(false);
    expect(approvable({ ...t, status: "approved" }, 2)).toBe(false);
    expect(approvable({ ...t, card: { ...t.card, status: "withdrawn" } }, 2)).toBe(false);
    expect(diffSummary(parsePrdDiff({ from: 1, to: 1, sections: [], counts: {} })!)).toBe("No differences");
  });

  it("stacks the discussion under the PRD on a phone and puts it beside the PRD on a wide card", () => {
    const css = readFileSync(join(__dirname, "..", "app", "prd-iteration.css"), "utf8");
    expect(css).toMatch(/\.prdi-grid \{[^}]*grid-template-columns: minmax\(0, 1fr\);/);
    expect(css).toMatch(/@container \(min-width: 760px\)[\s\S]*minmax\(260px, 34%\)/);
    expect(css).not.toMatch(/#[0-9a-f]{3,6}\b/i);
  });
});
