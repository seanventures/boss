/**
 * THE BUILD CONVERSATION's reads and words (stream build-chat): the thread a person and the
 * building agent share while it builds (GET/POST /v1/code-tasks/{id}/conversation).
 *
 * Pure functions, so the panel stays thin and every rule here is tested: parsing the API's
 * thread (tolerant of a missing or partial body), what each message is labelled, how often the
 * panel reads again, and where a file the agent cited opens (the project's code browser, at the
 * build's branch).
 */
import { repoHref } from "../app/projects/repo/repo-state";

export type ChatRef = { kind: "file"; path: string; changed?: boolean } | { kind: "stage"; name: string };

export type ChatMessage = {
  id: number;
  kind: "question" | "guidance" | "agent_reply";
  intent: "answer" | "will_apply" | "applied" | null;
  author: string;
  authorKind: "human" | "agent";
  body: string;
  status: "thinking" | "done" | "failed";
  replyTo: number | null;
  via: string;
  refs: ChatRef[];
  at: string;
};

export type ChatThread = {
  runId: string;
  live: boolean;
  thinking: boolean;
  builder: string;
  stageWords: string;
  readsAt: string | null;
  branch: string | null;
  prUrl: string | null;
  messages: ChatMessage[];
};

type W = Record<string, unknown>;
const str = (v: unknown): string => (typeof v === "string" ? v : "");

function ref(r: unknown): ChatRef | null {
  const o = (r ?? {}) as W;
  if (o.kind === "file" && str(o.path)) return { kind: "file", path: str(o.path), changed: o.changed === true };
  if (o.kind === "stage" && str(o.name)) return { kind: "stage", name: str(o.name) };
  return null;
}

export function parseMessage(m: unknown): ChatMessage | null {
  const o = (m ?? {}) as W;
  const id = Number(o.id);
  const kind = o.kind;
  if (!Number.isFinite(id) || (kind !== "question" && kind !== "guidance" && kind !== "agent_reply")) return null;
  const intent = o.intent === "answer" || o.intent === "will_apply" || o.intent === "applied" ? o.intent : null;
  const status = o.status === "thinking" || o.status === "failed" ? o.status : "done";
  return {
    id, kind, intent, status, author: str(o.author) || (kind === "agent_reply" ? "The builder" : "Someone"),
    authorKind: o.author_kind === "agent" ? "agent" : "human", body: str(o.body),
    replyTo: o.reply_to == null ? null : Number(o.reply_to), via: str(o.via),
    refs: (Array.isArray(o.refs) ? o.refs : []).map(ref).filter((x): x is ChatRef => x !== null),
    at: str(o.created_at),
  };
}

export function parseThread(body: unknown, runId: string): ChatThread {
  const o = (body ?? {}) as W;
  const reads = (o.reads_guidance_at ?? {}) as W;
  const messages = (Array.isArray(o.messages) ? o.messages : []).map(parseMessage).filter((x): x is ChatMessage => x !== null);
  return {
    runId: str(o.run_id) || runId,
    live: o.live !== false,
    thinking: o.thinking === true || messages.some((m) => m.status === "thinking"),
    builder: str(o.builder) || "The builder",
    stageWords: str(o.stage_words),
    readsAt: str(reads.stage) || null,
    branch: str(o.branch) || null,
    prUrl: str(o.pull_request_url) || null,
    messages,
  };
}

/** The small label over a message: who, and for a reply what kind of answer it is. */
export function messageLabel(m: ChatMessage): string {
  if (m.kind === "question") return `${m.author} asked`;
  if (m.kind === "guidance") return `${m.author} · guidance`;
  if (m.status === "thinking") return `${m.author} · thinking…`;
  if (m.intent === "will_apply") return `${m.author} · plan`;
  if (m.intent === "applied") return m.status === "failed" ? `${m.author} · not applied` : `${m.author} · applied`;
  return m.author;
}

/** How long until the panel reads the thread again: quickly while the agent is answering, slowly
 *  while the build runs, never once it has ended and nothing is pending. */
export function pollMs(t: ChatThread | null): number | null {
  if (!t) return 2000;
  if (t.thinking) return 1500;
  return t.live ? 8000 : null;
}

/** Where a cited file opens: the project's code browser, at the build's branch. */
export function fileHref(projectId: string, path: string, branch: string | null): string {
  return repoHref(projectId, { view: "code", path, ref: branch });
}

/** The composer's placeholder: what the person can do here, in a few words. */
export function placeholder(mode: "question" | "guidance", builder: string): string {
  return mode === "question" ? `Ask ${builder} anything…` : `Tell ${builder} what to change…`;
}
