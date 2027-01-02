// @vitest-environment happy-dom
/**
 * THE BUILD CONVERSATION (stream build-chat): on the running-build screen a person asks the
 * builder a question or guides it, sees "thinking…" while it answers, and reads the answer with
 * the files it cites opening in the code browser. Guidance is answered with the plan, then
 * "applied". A finished build still answers questions but takes no guidance.
 */
import React, { act } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { $, $$, mount, settle, unmount } from "./_helpers/live-render";
import { fileHref, messageLabel, parseThread, pollMs } from "../lib/build-chat";

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn(), push: vi.fn(), replace: vi.fn() }) }));

const { BuildChat } = await import("../app/factory/build-chat");

type W = Record<string, unknown>;
const msg = (o: W): W => ({ author: "ceo", author_kind: "human", status: "done", refs: [], via: "build_chat",
  created_at: "2027-01-01T09:00:00Z", reply_to: null, intent: null, ...o });

const THINKING = {
  run_id: "crun_chat1", live: true, thinking: true, builder: "Ada", branch: "boss/slug", stage_words: "writing the code",
  reads_guidance_at: { stage: "implement", words: "the next `implement` pass" },
  messages: [msg({ id: 1, kind: "question", body: "What are you doing right now?" }),
             msg({ id: 2, kind: "agent_reply", intent: "answer", author: "Ada", author_kind: "agent", status: "thinking", body: "", reply_to: 1 })],
};
const ANSWERED = {
  ...THINKING, thinking: false,
  messages: [THINKING.messages[0],
             msg({ id: 2, kind: "agent_reply", intent: "answer", author: "Ada", author_kind: "agent", reply_to: 1,
                   body: "Right now I'm writing the code. I changed `src/slug.js`.",
                   refs: [{ kind: "file", path: "src/slug.js", changed: true }, { kind: "stage", name: "implement" }] })],
};

const posts: { url: string; body: W }[] = [];
function stub(reads: W[]): void {
  posts.length = 0;
  let i = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: unknown, init?: RequestInit) => {
    const url = String(input);
    if (init?.method === "POST") {
      posts.push({ url, body: JSON.parse(String(init.body ?? "{}")) as W });
      return Response.json({ kind: "question" }, { status: 201 });
    }
    if (url.includes("/conversation")) return Response.json(reads[Math.min(i++, reads.length - 1)]);
    return Response.json({});
  }));
}

async function type(value: string): Promise<void> {
  const input = $('[data-testid="fx-chat-input"]') as HTMLInputElement;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

afterEach(() => { unmount(); vi.unstubAllGlobals(); vi.useRealTimers(); });

describe("the build chat", () => {
  it("shows thinking, then the answer with its file opening in the code browser", async () => {
    stub([THINKING, ANSWERED]);
    await mount(<BuildChat projectId="p1" runId="crun_chat1" actor="ceo" live />);
    expect($('[data-testid="fx-chat-thinking"]')?.textContent).toContain("thinking…");
    expect($$('[data-testid="fx-chat-msg"]')[1].querySelector(".fx-chat-label")?.textContent).toBe("Ada · thinking…");
    // It reads again quickly while the agent is answering.
    await act(async () => { await new Promise((r) => setTimeout(r, 1700)); });
    await settle();
    expect($('[data-testid="fx-chat-thinking"]')).toBeNull();
    const link = $('[data-testid="fx-chat-file"]') as HTMLAnchorElement;
    expect(link.textContent).toBe("src/slug.js");
    expect(link.getAttribute("href")).toBe(fileHref("p1", "src/slug.js", "boss/slug"));
    expect(link.getAttribute("href")).toContain("path=src%2Fslug.js");
  });

  it("asks and guides through the build's conversation", async () => {
    stub([ANSWERED]);
    await mount(<BuildChat projectId="p1" runId="crun_chat1" actor="ceo" live />);
    expect(($('[data-testid="fx-chat-input"]') as HTMLInputElement).placeholder).toBe("Ask Ada anything…");
    await type("Why slug.js?");
    await act(async () => { ($('[data-testid="fx-chat-form"]') as HTMLFormElement).requestSubmit(); });
    await settle();
    expect(posts[0]).toEqual({ url: "/v1/code-tasks/crun_chat1/conversation",
                               body: { actor: "ceo", kind: "question", body: "Why slug.js?" } });
    await act(async () => { ($('[data-testid="fx-chat-mode-guidance"]') as HTMLButtonElement).click(); });
    expect(($('[data-testid="fx-chat-input"]') as HTMLInputElement).placeholder).toBe("Tell Ada what to change…");
    await type("Use a regex");
    await act(async () => { ($('[data-testid="fx-chat-form"]') as HTMLFormElement).requestSubmit(); });
    await settle();
    expect(posts[1].body).toEqual({ actor: "ceo", kind: "guidance", body: "Use a regex" });
  });

  it("a finished build answers questions but takes no guidance", async () => {
    stub([{ ...ANSWERED, live: false }]);
    await mount(<BuildChat projectId="p1" runId="crun_chat1" actor="ceo" live={false} />);
    expect(($('[data-testid="fx-chat-mode-guidance"]') as HTMLButtonElement).disabled).toBe(true);
    expect($('[data-testid="fx-chat-mode-question"]')?.getAttribute("aria-pressed")).toBe("true");
  });
});

describe("the build chat's words", () => {
  it("labels each kind of message and reads a partial body safely", () => {
    const t = parseThread({ messages: [
      { id: 1, kind: "guidance", author: "sam", body: "x" },
      { id: 2, kind: "agent_reply", intent: "will_apply", author: "Ada", author_kind: "agent", body: "I'll apply this…" },
      { id: 3, kind: "agent_reply", intent: "applied", author: "Ada", author_kind: "agent", status: "failed", body: "Not applied" },
      { id: "x", kind: "nonsense" },
    ] }, "crun_z");
    expect(t.messages.map(messageLabel)).toEqual(["sam · guidance", "Ada · plan", "Ada · not applied"]);
    expect(parseThread({}, "crun_z")).toMatchObject({ runId: "crun_z", messages: [], thinking: false });
  });

  it("reads quickly while thinking, slowly while live, never after", () => {
    expect(pollMs(parseThread(THINKING, "r"))).toBe(1500);
    expect(pollMs(parseThread(ANSWERED, "r"))).toBe(8000);
    expect(pollMs(parseThread({ ...ANSWERED, live: false }, "r"))).toBeNull();
  });
});
