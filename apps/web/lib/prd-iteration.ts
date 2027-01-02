/**
 * A PRD TALKED THROUGH WITH ITS AUTHOR (engine services/prd_iteration.py; app/prd-iteration.tsx).
 *
 * One parser for what `/v1/decisions/{id}/prd-iteration` answers — the PRD, every version, the
 * thread — and for its section-level diff, so the panel never reads a field two ways.
 */

export type PrdVersion = { version: number; markdown: string; changeNote: string; feedback: string;
                           author: string; createdAt: string | null };
export type PrdMessage = { id: string; from: "person" | "agent"; actor: string; body: string;
                           kind: "message" | "reply" | "question" | "redraft" | string;
                           status: "pending" | "running" | "done" | "failed" | string;
                           version: number | null; error: string | null; createdAt: string | null };
export type PrdThread = {
  prdId: string | null; title: string; status: "draft" | "approved" | string;
  approvedVersion: number | null; current: number;
  card: { id: string; status: string; version: number };
  versions: PrdVersion[]; messages: PrdMessage[]; busy: boolean; canRedraft: boolean;
};
export type DiffLine = { op: " " | "+" | "-"; text: string };
export type DiffSection = { heading: string; status: "same" | "changed" | "added" | "removed";
                            lines: DiffLine[]; added: number; removed: number };
export type PrdDiff = { from: number; to: number; sections: DiffSection[];
                        counts: Record<"same" | "changed" | "added" | "removed", number> };

type Obj = Record<string, unknown>;
const o = (v: unknown): Obj => (v && typeof v === "object" && !Array.isArray(v) ? (v as Obj) : {});
const a = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);
const s = (v: unknown, d = ""): string => (typeof v === "string" ? v : d);
const n = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);

export function parsePrdThread(v: unknown): PrdThread | null {
  const x = o(v);
  const prd = o(x.prd);
  const versions = a(x.versions).map((r) => {
    const y = o(r);
    return { version: n(y.version) ?? 0, markdown: s(y.markdown), changeNote: s(y.change_note),
             feedback: s(y.feedback), author: s(y.author), createdAt: s(y.created_at) || null };
  }).filter((r) => r.version > 0);
  if (!versions.length) return null;
  const card = o(prd.card);
  return {
    prdId: s(prd.id) || null, title: s(prd.title, "PRD"), status: s(prd.status, "draft"),
    approvedVersion: n(prd.approved_version), current: n(x.current_version) ?? versions[versions.length - 1].version,
    card: { id: s(card.id), status: s(card.status), version: n(card.version) ?? 0 },
    versions,
    messages: a(x.messages).map((r) => {
      const y = o(r);
      return { id: s(y.id), from: y.author_kind === "person" ? "person" as const : "agent" as const,
               actor: s(y.actor), body: s(y.body), kind: s(y.kind, "message"), status: s(y.status, "done"),
               version: n(y.version), error: s(y.error) || null, createdAt: s(y.created_at) || null };
    }),
    busy: x.busy === true,
    canRedraft: x.can_redraft !== false,
  };
}

export function parsePrdDiff(v: unknown): PrdDiff | null {
  const x = o(v);
  const sections = a(x.sections).map((r) => {
    const y = o(r);
    const st = s(y.status);
    return { heading: s(y.heading, "(top)"),
             status: (["same", "changed", "added", "removed"].includes(st) ? st : "same") as DiffSection["status"],
             lines: a(y.lines).map((l) => ({ op: (["+", "-"].includes(s(o(l).op)) ? s(o(l).op) : " ") as DiffLine["op"],
                                             text: s(o(l).text) })),
             added: n(y.added) ?? 0, removed: n(y.removed) ?? 0 };
  });
  if (!sections.length && n(x.from) === null) return null;
  const c = o(x.counts);
  return { from: n(x.from) ?? 0, to: n(x.to) ?? 0, sections,
           counts: { same: n(c.same) ?? 0, changed: n(c.changed) ?? 0, added: n(c.added) ?? 0, removed: n(c.removed) ?? 0 } };
}

/** "Version 3 of 3", and what the selector's tooltip says about it. */
export function versionLabel(t: PrdThread, v: number): string {
  return `Version ${v} of ${t.current}`;
}

/** Whether the person can approve `v` from this panel: only the newest, on its open card. */
export function approvable(t: PrdThread, v: number): boolean {
  return t.status !== "approved" && v === t.current && t.card.version === v
    && (t.card.status === "pending" || t.card.status === "delegated");
}

/** One line for a diff's size: "2 sections changed · 1 added". */
export function diffSummary(d: PrdDiff): string {
  const parts = [
    d.counts.changed ? `${d.counts.changed} changed` : "",
    d.counts.added ? `${d.counts.added} added` : "",
    d.counts.removed ? `${d.counts.removed} removed` : "",
  ].filter(Boolean);
  return parts.length ? `${parts.join(" · ")} (sections)` : "No differences";
}
