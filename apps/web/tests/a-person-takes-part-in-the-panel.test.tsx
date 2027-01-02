// @vitest-environment happy-dom
/**
 * The person takes part in the panel (app/meeting-discussion.tsx; engine meeting_discussion).
 *
 * The meeting room is a chat: each seat's turn is a speaker bubble with its role, what the person
 * said is their own bubble with the seat's answer under it, in the order it happened. A panel
 * waiting for them says "Your turn" with Continue; the box takes a question, a pushback or an
 * idea, and the chips fill it ("Simplify it", "What about mobile?", "What's the riskiest part?").
 * "Discuss with me" / "Run it" switches the panel's pacing; a first-time person discusses.
 */
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { $, $$, click, mount, unmount } from "./_helpers/live-render";

const sent: Array<{ action: string; form: Record<string, string> }> = [];
const record = (action: string) => async (f: FormData) => {
  sent.push({ action, form: Object.fromEntries([...f.entries()].map(([k, v]) => [k, String(v)])) });
  return { ok: true };
};
vi.mock("../app/actions", () => ({
  postMeetingMessageAction: record("message"),
  continueMeetingAction: record("continue"),
  setMeetingPacingAction: record("pacing"),
}));
vi.mock("../lib/call-action", () => ({
  callAction: (fn: (f: FormData) => Promise<unknown>) => (f: FormData) => fn(f),
}));
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const { MeetingDiscussion, SUGGESTIONS, transcript } = await import("../app/meeting-discussion");
const { defaultPacing } = await import("../app/meeting-room-ui");

type M = Parameters<typeof transcript>[0];

function meeting(over: Partial<M> = {}): M {
  return {
    id: "mrun_1", title: "PRD meeting: Weekly summary", purpose: "", status: "awaiting_person", phase: "round2",
    participants: ["Product Manager", "Engineer / Architect", "Facilitator / Chief of Staff"], created_at: "2027-01-01T00:00:00Z",
    round1: { "Product Manager": "Keep it to one screen.", "Engineer / Architect": "Reuse the scores table." },
    round2: {},
    round1_gists: { "Product Manager": { headline: "One screen, no export", points: ["Weekly only"] } },
    discussion: {
      pacing: "discuss", awaiting_person: true, can_speak: true, paused_after: "round1",
      turns: [{ id: "mpt_1", label: "P1", seq: 1, actor: "ceo", kind: "pushback", status: "answered",
                body: "Drop the PDF export.", after_phase: "round1", reply_seat: "Product Manager",
                reply_body: "Agreed, the export goes." },
              { id: "mpt_2", label: "P2", seq: 2, actor: "ceo", kind: "question", status: "pending",
                body: "What about mobile?", after_phase: "round1" }],
    },
    ...over,
  } as M;
}

afterEach(() => { unmount(); sent.length = 0; });

describe("the meeting room is a chat the person takes part in", () => {
  it("lays the meeting out in the order it happened: seats, then the person, then the answer", () => {
    const kinds = transcript(meeting()).map((b) => (b.who === "seat" ? `seat:${b.seat}` : b.who === "you" || b.who === "answer"
      ? `${b.who}:${b.turn.label}` : b.who));
    expect(kinds).toEqual(["marker", "seat:Product Manager", "seat:Engineer / Architect",
                           "you:P1", "answer:P1", "you:P2", "answer:P2"]);
    const later = transcript(meeting({ round2: { "Product Manager": "On P1: agreed." }, synthesis: "Agreed direction [from you: P1]",
      discussion: { ...meeting().discussion!, turns: [{ ...meeting().discussion!.turns[0], after_phase: "round2" }] } }));
    expect(later.map((b) => b.who)).toEqual(["marker", "seat", "seat", "marker", "seat", "you", "answer", "facilitator"]);
  });

  it("shows speaker bubbles with roles, the person's own bubble and the seat's answer", async () => {
    await mount(<MeetingDiscussion meeting={meeting()} projectId="p" actor="ceo" />);
    const seats = $$("[data-testid='md-seat']");
    expect(seats).toHaveLength(2);
    expect(seats[0].textContent).toContain("Product Manager");
    expect(seats[0].textContent).toContain("One screen, no export");
    const you = $$("[data-testid='md-you']");
    expect(you[0].textContent).toContain("You");
    expect(you[0].textContent).toContain("Drop the PDF export.");
    expect($("[data-testid='md-answer']")!.textContent).toContain("answers P1");
    expect($("[data-testid='md-answer']")!.textContent).toContain("Agreed, the export goes.");
    expect($("[data-testid='md-answer-pending']")!.textContent).toContain("answering");
    expect($("[data-testid='md-waiting']")!.textContent).toContain("Your turn");
    expect($("[data-testid='md-waiting']")!.textContent).toContain("after round 1");
  });

  it("a chip fills the box, Send posts it with its kind, Continue carries the panel on", async () => {
    await mount(<MeetingDiscussion meeting={meeting()} projectId="p" actor="ceo" />);
    expect($$("[data-testid='md-chip']").map((c) => c.textContent)).toEqual(
      ["Simplify it", "What about mobile?", "What's the riskiest part?"]);
    await click($$("[data-testid='md-chip']")[2]);
    expect(($("[data-testid='md-input']") as HTMLTextAreaElement).value).toBe(SUGGESTIONS[2].text);
    await click($("[data-testid='md-send']")!);
    expect(sent[0]).toEqual({ action: "message", form: { project_id: "p", actor: "ceo", meeting_run_id: "mrun_1",
                                                         body: SUGGESTIONS[2].text, kind: "question" } });
    expect(($("[data-testid='md-input']") as HTMLTextAreaElement).value).toBe("");
    await click($("[data-testid='md-continue']")!);
    expect(sent[1].action).toBe("continue");
    await click($("[data-testid='md-pacing-run']")!);
    expect(sent[2]).toMatchObject({ action: "pacing", form: { pacing: "run" } });
  });

  it("says so when the PRD is being written, and offers nothing once the panel is over", async () => {
    await mount(<MeetingDiscussion meeting={meeting({ status: "running", phase: "draft",
      discussion: { ...meeting().discussion!, awaiting_person: false, can_speak: false } })} projectId="p" actor="ceo" />);
    expect($("[data-testid='md-input']")).toBeNull();
    expect($("[data-testid='md-dock']")!.textContent).toContain("writing the PRD");
    unmount();
    await mount(<MeetingDiscussion meeting={meeting({ status: "completed", phase: "done" })} projectId="p" actor="ceo" />);
    expect($("[data-testid='md-dock']")).toBeNull();
    expect($$("[data-testid='md-you']")).toHaveLength(2);      // what they said stays in the record
  });

  it("Add a feature on an existing app opens the discussion first, in Discuss with me", async () => {
    const { readFileSync } = await import("node:fs");
    const { join } = await import("node:path");
    const src = (f: string) => readFileSync(join(__dirname, "..", f), "utf8");
    const work = src("app/projects/new-work.tsx");
    expect(work).toContain('data-testid="px-nw-discuss"');
    expect(work).toContain('f.set("pacing", "discuss")');
    expect(work).toContain('{ area: "meetings", meeting: r.meeting_run_id }');
    expect(src("app/workflows/new-project-composer.tsx")).toContain('form.set("pacing", "discuss")');
    // The action itself defaults a feature panel to discussing when no pacing is sent.
    expect(src("app/actions.ts")).toContain('pacing: pacingOf(formData) ?? "discuss"');
  });

  it("a first-time person discusses; afterwards their own last choice, else Run it", () => {
    expect(defaultPacing(0, null)).toBe("discuss");
    expect(defaultPacing(3, "discuss")).toBe("discuss");
    expect(defaultPacing(3, null)).toBe("run");
  });
});
