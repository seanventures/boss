// @vitest-environment happy-dom
/**
 * A typed chat draft stays with its project and comes back there (perf re-test 2026-12-09, item 4).
 *
 * A project switch is a soft navigation, and it closes the dock (another project's thread must
 * never be answered with the new project's id). With words typed, that close dropped them with
 * no prompt. The unsent message is kept per conversation — project, subject, role — in this tab
 * and restored when that conversation opens again; another project's chat never shows it, and
 * signing out takes it away. Breaks if a draft leaks across projects, is lost on the way back, or
 * outlives the person who typed it.
 */
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it } from "vitest";

(globalThis as Record<string, unknown>).React = React;

const { AgentChat, readChatDraft, writeChatDraft } = await import("../app/agent-ui");
const cache = await import("../lib/px-cache");

const keyA = "boss.chat.draft:prn_A:proj-a::";
const composer = (html: string) => html.match(/<textarea[^>]*>([^<]*)<\/textarea>/)?.[1] ?? null;

beforeEach(() => {
  window.sessionStorage.clear();
  cache.resetPxCache();
  cache.setPxCacheScope("prn_A");
});

describe("an unsent message", () => {
  it("comes back in its own project's conversation, never in another project's", () => {
    writeChatDraft(keyA, "Why is PR #3 waiting on");
    expect(readChatDraft(keyA)).toBe("Why is PR #3 waiting on");
    expect(composer(renderToStaticMarkup(<AgentChat projectId="proj-a" actor="ceo" />))).toBe("Why is PR #3 waiting on");
    expect(composer(renderToStaticMarkup(<AgentChat projectId="proj-b" actor="ceo" />))).toBe("");
  });

  it("a door's own words win over a kept draft; an emptied box keeps nothing", () => {
    writeChatDraft(keyA, "old words");
    expect(composer(renderToStaticMarkup(<AgentChat projectId="proj-a" actor="ceo" initialMessage="Plan next week" />)))
      .toBe("Plan next week");
    writeChatDraft(keyA, "   ");
    expect(window.sessionStorage.getItem(keyA)).toBeNull();
  });

  it("is never offered to the next person in this tab (A's session ended, B signs in on a page load)", () => {
    writeChatDraft(keyA, "A's half-typed question");
    // A new document: nothing in memory; B signs in.
    cache.resetPxCache();
    cache.setPxCacheScope("prn_B");
    expect(window.sessionStorage.getItem(keyA)).toBeNull();
    expect(Object.keys(window.sessionStorage).filter((k) => k.startsWith("boss.chat.draft:prn_A:"))).toEqual([]);
    expect(composer(renderToStaticMarkup(<AgentChat projectId="proj-a" actor="ceo" />))).toBe("");
  });

  it("with nobody signed in, nothing is kept", () => {
    cache.resetPxCache();
    expect(composer(renderToStaticMarkup(<AgentChat projectId="proj-a" actor="ceo" />))).toBe("");
  });

  it("leaves with the person who typed it", () => {
    writeChatDraft(keyA, "something private");
    cache.dropPxKept();
    expect(readChatDraft(keyA)).toBe("");
  });
});
