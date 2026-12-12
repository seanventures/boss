"use client";

/**
 * WHAT VIGIL CAN REACH (acceptance D-22, D-23): a Confluence connection to publish reports, and a
 * ticket system to read customer impact from. Both are org-level ("connected once, usable from every
 * project"), so the console project's view answers whether one exists. When none does, the screen
 * says so and links to the place it is connected (Setup › Documents, Setup › Ticket systems)
 * instead of letting a person fill in a space, or read "no tickets matched" as "no impact".
 */
import React from "react";
import { ArrowSquareOut, Plug } from "@phosphor-icons/react";

import { useHere, useVigilRead } from "./kit";

type Conn = { id: string; provider?: string; label?: string; status?: string };
const UNUSABLE = new Set(["disconnected", "not_shared", "revoked", "error", "deleted"]);

/** Usable connections, or null while unknown (still loading, or the read was refused). */
export function usableCount(list: Conn[] | null | undefined): number | null {
  if (!list) return null;
  return list.filter((c) => !UNUSABLE.has(String(c.status ?? "").toLowerCase())).length;
}

export function useConnections(projectId: string | null | undefined): { docs: number | null; tickets: number | null; docsNames: string[] } {
  const pid = projectId ? encodeURIComponent(projectId) : null;
  const docs = useVigilRead<{ connections: Conn[] }>(pid ? `/v1/docs-connections?project_id=${pid}` : null, 300_000);
  const tickets = useVigilRead<{ connections: Conn[] }>(pid ? `/v1/ticket-systems?project_id=${pid}&scope=all` : null, 300_000);
  return {
    docs: docs.error ? null : usableCount(docs.data?.connections),
    tickets: tickets.error ? null : usableCount(tickets.data?.connections),
    docsNames: (docs.data?.connections ?? []).map((c) => c.label ?? c.provider ?? "Confluence"),
  };
}

/** "No <thing> is connected", what that means here, and the link to connect one. */
export function NotConnected({ what, means, focus, testId }: { what: string; means: string; focus: "documents" | "ticket_systems"; testId: string }) {
  const here = useHere();
  return (
    <div className="vg-note" role="status" data-testid={testId}>
      <b><Plug size={13} aria-hidden /> No {what} is connected.</b> {means}{" "}
      <a className="text-link" href={here({ area: "setup", focus, view: null, run: null, problem: null, task: null, new: null })}
         data-testid={`${testId}-link`}>Connect {what === "ticket system" ? "a ticket system" : what} in Setup <ArrowSquareOut size={11} aria-hidden /></a>
    </div>
  );
}
