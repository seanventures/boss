"use client";

/**
 * THE PERSON TAKES PART IN THE PANEL (engine meeting_discussion): the meeting room as a chat.
 *
 *   ┌ Round 1, opening views ───────────────────────────────┐
 *   │ (face) Juno · Product Manager   headline · 3 points    │
 *   │                       You ▸ "Drop the PDF export"  P1  │
 *   │ (face) Juno answers you: "Agreed, …"                   │
 *   │ Round 2 … Facilitator's agreed direction …             │
 *   ├────────────────────────────────────────────────────────┤
 *   │ The panel is waiting for you.              [Continue]  │
 *   │ [Simplify it] [What about mobile?] [What's the riskiest part?] │
 *   │ [ Ask, push back, add an idea…              ] [Send]   │
 *   │ ( Discuss with me | Run it )                           │
 *   └────────────────────────────────────────────────────────┘
 *
 * Short words for first-time people (students too): one box, three chips, one button to carry on.
 * Every fact is the API's: the turns, the seats' answers, whether the panel waits.
 */
import React, { useState } from "react";

import type { Meeting, MeetingPersonTurn } from "../lib/meeting-rooms";
import { callAction } from "../lib/call-action";
import { agentIdentity, seatAvatar } from "../lib/agent-identity";
import { useIdentityVersion } from "../lib/use-agent-identities";
import { orderedSeats, seatGist } from "../lib/research-panels";
import { GatedButton } from "../components/gated";
import { AgentAvatar } from "./agent-avatar";
import { Markdown } from "./markdown";
import { continueMeetingAction, postMeetingMessageAction, setMeetingPacingAction } from "./actions";
import "./meeting-discussion.css";

/** The chips under the box: a tap fills it, the person edits or sends it. */
export const SUGGESTIONS: ReadonlyArray<{ label: string; kind: "pushback" | "question"; text: string }> = [
  { label: "Simplify it", kind: "pushback", text: "Simplify it: what is the smallest version that still does the job?" },
  { label: "What about mobile?", kind: "question", text: "What about mobile? Will this work well on a phone?" },
  { label: "What's the riskiest part?", kind: "question", text: "What's the riskiest part of this, and how do we make it safe?" },
];

const AFTER_WORDS: Record<string, string> = {
  research: "before the panel spoke", round1: "after round 1", round2: "after round 2",
  synthesis: "after the agreed direction",
};

export type Bubble =
  | { key: string; who: "seat"; seat: string; round: 1 | 2; headline: string; points: string[]; full: string }
  | { key: string; who: "facilitator"; headline: string; points: string[]; full: string }
  | { key: string; who: "you"; turn: MeetingPersonTurn }
  | { key: string; who: "answer"; turn: MeetingPersonTurn }
  | { key: string; who: "marker"; text: string };

/** The meeting in the order it happened: each round's seats, then what the person said after
 *  it with the seat's answer, then the facilitator's agreed direction. */
export function transcript(m: Meeting): Bubble[] {
  const out: Bubble[] = [];
  const turns = m.discussion?.turns ?? [];
  const after = (phases: string[]) => {
    for (const t of turns.filter((x) => phases.includes(x.after_phase))) {
      out.push({ key: `you-${t.id}`, who: "you", turn: t });
      out.push({ key: `ans-${t.id}`, who: "answer", turn: t });
    }
  };
  const round = (n: 1 | 2) => {
    const replies = (n === 1 ? m.round1 : m.round2) ?? {};
    const seats = orderedSeats(replies);
    if (!seats.length) return;
    out.push({ key: `r${n}`, who: "marker", text: n === 1 ? "Round 1, opening views" : "Round 2, the debate" });
    for (const seat of seats) {
      const g = seatGist(m, n, seat);
      out.push({ key: `r${n}-${seat}`, who: "seat", seat, round: n, headline: g?.headline ?? "",
                 points: g?.points ?? [], full: replies[seat] ?? "" });
    }
  };
  round(1);
  after(["research", "round1"]);
  round(2);
  after(["round2"]);
  if (m.synthesis) {
    out.push({ key: "syn", who: "facilitator", headline: m.synthesis_gist?.headline ?? "The agreed direction",
               points: m.synthesis_gist?.points ?? [], full: m.synthesis });
  }
  after(["synthesis", "draft"]);
  return out;
}

function Face({ seat, size = 30, state }: { seat: string; size?: number; state?: "thinking" | "done" }) {
  useIdentityVersion();
  if (/facilitator/i.test(seat)) return <AgentAvatar variant="boss" size={size} className="mr-avatar ag-face" />;
  return <AgentAvatar agent={seat} spec={seatAvatar(seat)} size={size} state={state} aiBadge={false} className="mr-avatar ag-face" />;
}

function nameOf(seat: string): string {
  return agentIdentity(seat).callsign || seat;
}

function SeatBubble({ b }: { b: Extract<Bubble, { who: "seat" | "facilitator" }> }) {
  useIdentityVersion(); // the seat's callsign is read here
  const [open, setOpen] = useState(false);
  const seat = b.who === "seat" ? b.seat : "Facilitator";
  return (
    <div className="md-row" data-who={b.who} data-testid="md-seat">
      <Face seat={seat} />
      <div className="md-bubble">
        <div className="md-who"><b>{b.who === "seat" ? nameOf(seat) : "Facilitator"}</b>
          <span className="md-role">{b.who === "seat" ? seat : "Agreed direction"}</span></div>
        {b.headline ? <p className="md-head">{b.headline}</p> : null}
        {b.points.length ? <ul>{b.points.map((p, i) => <li key={i}>{p}</li>)}</ul> : null}
        {b.full ? (
          <button type="button" className="md-more" aria-expanded={open} onClick={() => setOpen((x) => !x)}>
            {open ? "Show less" : "Read all"}</button>
        ) : null}
        {open ? <div className="md-full"><Markdown text={b.full} /></div> : null}
      </div>
    </div>
  );
}

function YouBubble({ t }: { t: MeetingPersonTurn }) {
  return (
    <div className="md-row" data-who="you" data-testid="md-you">
      <div className="md-bubble">
        <div className="md-who"><b>You</b><span className="md-role">{t.label} · {AFTER_WORDS[t.after_phase] ?? ""}</span></div>
        <p className="md-said">{t.body}</p>
      </div>
    </div>
  );
}

function AnswerBubble({ t, live }: { t: MeetingPersonTurn; live: boolean }) {
  useIdentityVersion(); // the answering seat's callsign is read here
  if (!t.reply_body) {
    return (
      <div className="md-row" data-who="seat" data-testid="md-answer-pending">
        <Face seat="Facilitator" state="thinking" />
        <div className="md-bubble md-pending">{live ? "The panel is answering…" : "Not answered"}</div>
      </div>
    );
  }
  const seat = t.reply_seat ?? "Panel";
  return (
    <div className="md-row" data-who="seat" data-testid="md-answer">
      <Face seat={seat} state="done" />
      <div className="md-bubble">
        <div className="md-who"><b>{nameOf(seat)}</b><span className="md-role">{seat} · answers {t.label}</span></div>
        <p className="md-said">{t.reply_body}</p>
      </div>
    </div>
  );
}

export function MeetingDiscussion({ meeting, projectId, actor, onChanged }: {
  meeting: Meeting; projectId: string; actor: string; onChanged?: () => void;
}) {
  const d = meeting.discussion;
  const [text, setText] = useState("");
  const [kind, setKind] = useState<string>("");
  const [busy, setBusy] = useState<"" | "send" | "continue" | "pacing">("");
  const [said, setSaid] = useState<{ text: string; bad?: boolean } | null>(null);
  const live = ["running", "queued", "awaiting_person"].includes(meeting.status);
  const bubbles = transcript(meeting);

  const form = (extra: Record<string, string>) => {
    const f = new FormData();
    f.set("project_id", projectId);
    f.set("actor", actor);
    f.set("meeting_run_id", meeting.id);
    for (const [k, v] of Object.entries(extra)) f.set(k, v);
    return f;
  };
  const run = async (what: "send" | "continue" | "pacing", press: () => Promise<{ ok: boolean; error?: string } | undefined>,
                     after?: () => void) => {
    setBusy(what);
    setSaid(null);
    try {
      const r = await press();
      if (!r || r.ok === false) { setSaid({ text: r?.error ?? "That did not go through. Try again.", bad: true }); return; }
      after?.();
      onChanged?.();
    } finally {
      setBusy("");
    }
  };
  const send = () => {
    const body = text.trim();
    if (!body) return;
    const f = form({ body, ...(kind ? { kind } : {}) });
    void run("send", () => callAction(postMeetingMessageAction, undefined, "meeting:convene")(f), () => {
      setText(""); setKind("");
      setSaid({ text: "Sent. The seat it is about will answer you." });
    });
  };

  return (
    <section className="md" data-testid="meeting-discussion" data-pacing={d?.pacing ?? "run"}
             data-awaiting={d?.awaiting_person ? "true" : undefined} aria-label="The meeting">
      <div className="md-log" role="log" aria-live="polite">
        {bubbles.length === 0 ? (
          <p className="md-empty">{live ? "The panel is getting ready. Their opening views appear here." : "No one spoke."}</p>
        ) : bubbles.map((b) => b.who === "marker" ? <div key={b.key} className="md-marker">{b.text}</div>
          : b.who === "you" ? <YouBubble key={b.key} t={b.turn} />
          : b.who === "answer" ? <AnswerBubble key={b.key} t={b.turn} live={live} />
          : <SeatBubble key={b.key} b={b} />)}
        {live && !d?.awaiting_person ? (
          <div className="md-row" data-who="seat"><Face seat="Facilitator" state="thinking" />
            <div className="md-bubble md-pending">The panel is talking…</div></div>
        ) : null}
      </div>

      {d && live ? (
        <div className="md-dock" data-testid="md-dock">
          {d.awaiting_person ? (
            <div className="md-wait" data-testid="md-waiting">
              <span><b>Your turn.</b> The panel paused {AFTER_WORDS[d.paused_after ?? ""] ?? "between phases"}. Ask, push back or add an idea, or carry on.</span>
              <GatedButton permission="meeting:convene" className="md-btn md-primary" data-testid="md-continue"
                           disabled={busy !== ""} onClick={() => void run("continue", () => callAction(continueMeetingAction, undefined, "meeting:convene")(form({})))}>
                {busy === "continue" ? "Continuing…" : "Continue"}
              </GatedButton>
            </div>
          ) : null}
          {d.can_speak ? (
            <>
              <div className="md-chips" role="group" aria-label="Suggestions">
                {SUGGESTIONS.map((s) => (
                  <button key={s.label} type="button" className="md-chip" data-testid="md-chip"
                          onClick={() => { setText(s.text); setKind(s.kind); }}>{s.label}</button>
                ))}
              </div>
              <div className="md-compose">
                <label className="md-sr" htmlFor={`md-in-${meeting.id}`}>Say something to the panel</label>
                <textarea id={`md-in-${meeting.id}`} rows={2} value={text} maxLength={2000} data-testid="md-input"
                          placeholder="Ask, push back, or add an idea…"
                          onChange={(e) => { setText(e.target.value); if (!e.target.value) setKind(""); }}
                          onKeyDown={(e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); send(); } }} />
                <GatedButton permission="meeting:convene" className="md-btn md-primary" data-testid="md-send"
                             disabled={busy !== "" || !text.trim()} onClick={send}>
                  {busy === "send" ? "Sending…" : "Send"}
                </GatedButton>
              </div>
            </>
          ) : <p className="md-sub">The panel is writing the PRD. You can change it in its review.</p>}
          <div className="md-pace" role="radiogroup" aria-label="Pacing">
            {(["discuss", "run"] as const).map((p) => (
              <GatedButton key={p} permission="meeting:convene" role="radio" aria-checked={d.pacing === p}
                           className="md-pace-b" data-testid={`md-pacing-${p}`} disabled={busy !== "" || d.pacing === p}
                           title={p === "discuss" ? "The panel waits for you after each round" : "The panel runs to the PRD without waiting"}
                           onClick={() => void run("pacing", () => callAction(setMeetingPacingAction, undefined, "meeting:convene")(form({ pacing: p })))}>
                {p === "discuss" ? "Discuss with me" : "Run it"}
              </GatedButton>
            ))}
          </div>
          {said ? <p className="md-said-line" role={said.bad ? "alert" : "status"} data-bad={said.bad ? "true" : undefined}>{said.text}</p> : null}
        </div>
      ) : null}
    </section>
  );
}
