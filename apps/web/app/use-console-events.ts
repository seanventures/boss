"use client";

import { useEffect, useRef } from "react";

import {
  createEventSubscription,
  isStorageEvent,
  type RefreshCoordinator,
} from "../lib/console-refresh";
import { liveHub } from "../lib/live-stream";
import { notifyChanged } from "./changed";

/**
 * The shell subscribes to the realtime event stream (BOSSAPP-835) and turns a matching event into
 * ONE coalesced refresh of what is on screen (lib/console-refresh.ts createEventSubscription).
 * The connection is the console's one live connection (lib/live-stream.ts, BOSSAPP-1510): the
 * shell sees its EVENTS only; the build view, the runs and the meeting room read their own rows
 * from it. No EventSource (an old browser, a test) or a stream that never connects changes
 * nothing.
 */
export function useConsoleEvents(coordinator: RefreshCoordinator, projectId: string | null,
                                 activeArea: string, canReadOrg = false): void {
  // ONE STREAM FOR EVERY PROJECT (#519 measured 30 reopens in ~8 min): a person who may read the
  // org's activity gets the org's stream from the start, filtered to the project per tab, so a
  // project switch never reopens it.
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.EventSource !== "function") return;
    liveHub().preferOrg(canReadOrg);
  }, [canReadOrg]);
  const area = useRef(activeArea);
  area.current = activeArea;
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.EventSource !== "function") return;
    const hub = liveHub();
    hub.setProject(projectId);
    const subscription = createEventSubscription({
      open: () => hub.eventsSource(),
      // "*": an event every area shows (the Infra Agent's storage strip, BOSSAPP-1156).
      watching: () => [area.current, "*"],
      // A hidden tab asks for nothing (the poll it replaces would not have run either).
      invalidate: (reason) => {
        if (document.visibilityState === "hidden") return;
        coordinator.request("poll");
        // The strip, the critical card and the Storage card are client polls (usePolled), which
        // restart on the console's change signal; a storage event is that signal.
        if (reason.event && isStorageEvent(reason.event.event_type)) notifyChanged("events", { event_type: reason.event.event_type });
      },
    });
    return () => subscription.close();
  }, [coordinator, projectId]);
}
