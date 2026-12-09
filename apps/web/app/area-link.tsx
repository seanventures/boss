"use client";

import React, { useEffect, useState, type ReactNode } from "react";

import type { AreaId } from "../lib/area-ids";
import { ARRIVAL_PARAMS, rememberArrival } from "../lib/arrival-focus";

// A link that switches console areas CLIENT-SIDE (instant, all area sections
// are already in the DOM, shown/hidden by CSS) instead of doing a Next
// navigation that re-runs the whole server page (~15 API calls). It keeps a real
// href so right-click / cmd-click / open-in-new-tab still work, and dispatches a
// `boss:navigate` event that ConsoleShell listens for to flip the active area
// and sync the URL.
export function AreaLink({
  area,
  orgId,
  className,
  children,
  title,
  params,
  testId,
}: {
  // AreaId, not string: a dead target is a compile error (see lib/area-ids.ts for the two that
  // did nothing when clicked); tests/every-area-link-goes-somewhere.test.ts pins the hrefs.
  area: AreaId;
  orgId?: string;
  className?: string;
  children: ReactNode;
  title?: string;
  /** A place inside the area (`{kg_tab: "documents"}`). Such a link is left to ConsoleShell's
   *  in-console link handler, which pushes the whole URL (params kept, org restored) and
   *  announces it with popstate, so the area opens on that place without a reload. The
   *  `boss:navigate` event only names an area, and would drop them. */
  params?: Record<string, string>;
  testId?: string;
}) {
  // A link with a place in it is a whole URL, so it names the project on screen: without it the
  // handler would push a URL for the home project. Read after mount (the server has no URL).
  const [project, setProject] = useState<string | null>(null);
  const hasPlace = Boolean(params);
  useEffect(() => {
    if (!hasPlace) return;
    const read = () => setProject(new URLSearchParams(window.location.search).get("project_id"));
    read();
    window.addEventListener("popstate", read);
    return () => window.removeEventListener("popstate", read);
  }, [hasPlace]);
  const place = params ? { ...(project ? { project_id: project } : {}), ...params } : null;
  const extra = place ? Object.entries(place)
    .map(([k, v]) => `&${encodeURIComponent(k)}=${encodeURIComponent(v)}`).join("") : "";
  const href = `/?${orgId ? `org=${encodeURIComponent(orgId)}&` : ""}area=${area}${extra}`;
  return (
    <a
      className={className}
      href={href}
      title={title}
      data-testid={testId}
      onClick={(e) => {
        // let modified clicks (new tab / window) behave natively
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
        // A PLACE TO ARRIVE AT IS REMEMBERED TOO (re-walk 5, N-2): if this click ends in a page
        // load that loses the parameter, the page still lands on it (lib/arrival-focus).
        for (const p of ARRIVAL_PARAMS) if (params?.[p]) rememberArrival(p, params[p], area);
        // A place in the area: ConsoleShell's capture-phase link handler has already revealed
        // it in place (pushState + popstate). Outside the console the browser follows the href.
        if (params) return;
        e.preventDefault();
        window.dispatchEvent(new CustomEvent("boss:navigate", { detail: area }));
      }}
    >
      {children}
    </a>
  );
}
