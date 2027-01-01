"use client";

import { useEffect, useState } from "react";

/**
 * THE FIRST-TIME PERSON (meeting participation): someone whose project has held no panel yet.
 * One signal for every door that picks a default for them: the convene form ("Discuss with me"),
 * New project › Add a feature and Project › New work ("Discuss it first": the agents talk a
 * feature idea through with them before anything is built). Experienced people keep today's
 * defaults.
 */
export function isFirstTimePerson(panelsSoFar: number | null | undefined): boolean {
  return panelsSoFar === 0;
}

/** Whether this project's person is a first-timer: null until known (doors keep today's default
 *  meanwhile), read once from the room list's totals through the console's /v1 proxy. */
export function useFirstTimePerson(projectId: string, fetcher: typeof fetch = fetch): boolean | null {
  const [first, setFirst] = useState<boolean | null>(null);
  useEffect(() => {
    if (!projectId) return;
    let alive = true;
    fetcher(`/v1/meeting-rooms?project_id=${encodeURIComponent(projectId)}&limit=1`, { cache: "no-store" })
      .then((r) => (r.ok ? r.json() : null))
      .then((body: { totals?: { panels?: number }; items?: unknown[] } | null) => {
        if (!alive || !body) return;
        const panels = typeof body.totals?.panels === "number" ? body.totals.panels : (body.items ?? []).length;
        setFirst(isFirstTimePerson(panels));
      })
      .catch(() => { /* unknown: today's default stands */ });
    return () => { alive = false; };
  }, [projectId, fetcher]);
  return first;
}
