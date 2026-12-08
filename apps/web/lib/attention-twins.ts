/**
 * TWO CARDS THAT READ THE SAME SAY WHAT TELLS THEM APART (re-walk 3 Q-8).
 *
 * Infra › Fleet showed two "Deploy helpdesk-ai-v3 to staging? · Gate · 29d" cards: two decisions
 * with the same title, kind and age, and nothing on either to say which was which, so approving
 * one was a guess. Cards that would draw the same head and context line are twins; each twin
 * gets one short note, the first fact that differs between them: the run, the step, where the
 * build stopped, who raised it, the detail, or the minute it was asked. When nothing differs the
 * note is its place in the set ("1 of 2") with its decision id in the tooltip.
 *
 * Pure, so every list of AttentionCards (Infra, Agents › Live, Factory, Observability) reads the
 * same rule: `twinNotes(items)` → `<AttentionCard twin={notes.get(item.id)} />`.
 */
import type { AttentionItem } from "./agents-live-board";

export type TwinNote = { text: string; title: string };

/** What a card shows before its buttons: two items with the same signature look the same. */
export function lookSignature(item: AttentionItem): string {
  return [item.kind, item.decisionKind ?? "", item.infraKind ?? "", item.title.trim().toLowerCase(),
          item.run?.id ?? "", item.build?.runId ?? ""].join("|");
}

function minute(iso: string | undefined): string {
  if (!iso) return "";
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return "";
  // To the minute, in UTC: stable between server and client renders, and plain to compare.
  return new Date(t).toISOString().slice(0, 16).replace("T", " ") + " UTC";
}

/** The facts that may differ between twins, in the order a person would look for them. */
const FACTS: { word: string; of: (i: AttentionItem) => string }[] = [
  { word: "Run", of: (i) => (i.run?.subject || i.run?.id || "").trim() },
  { word: "Step", of: (i) => (i.run?.stepLabel || "").trim() },
  { word: "Stopped at", of: (i) => (i.build?.where || "").trim() },
  { word: "From", of: (i) => (i.source || "").trim() },
  { word: "", of: (i) => (i.detail || "").trim() },
  { word: "Asked", of: (i) => minute(i.at) },
];

const MAX = 60;
const clip = (s: string) => (s.length > MAX ? `${s.slice(0, MAX - 1)}…` : s);

/** id → the note that tells it from the cards that look the same; absent for a card with no twin. */
export function twinNotes(items: readonly AttentionItem[]): Map<string, TwinNote> {
  const groups = new Map<string, AttentionItem[]>();
  for (const item of items) {
    const key = lookSignature(item);
    groups.set(key, [...(groups.get(key) ?? []), item]);
  }
  const out = new Map<string, TwinNote>();
  for (const twins of groups.values()) {
    if (twins.length < 2) continue;
    const fact = FACTS.find((f) => {
      const values = twins.map(f.of);
      return values.every(Boolean) && new Set(values).size === values.length;
    });
    twins.forEach((item, index) => {
      const id = item.decisionId || item.id;
      if (fact) {
        const value = fact.of(item);
        out.set(item.id, { text: clip(fact.word ? `${fact.word} ${value}` : value),
                           title: `${twins.length} cards read the same; this one: ${value} (${id})` });
      } else {
        const when = minute(item.at);
        out.set(item.id, { text: `${index + 1} of ${twins.length}`,
                           title: `${twins.length} cards read the same, nothing else differs: ${id}${when ? `, asked ${when}` : ""}` });
      }
    });
  }
  return out;
}
