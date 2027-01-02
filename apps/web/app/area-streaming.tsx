/**
 * WHERE AN AREA WILL BE, WHILE ITS FEEDS LAND (console perf audit 2027-01-01). page.tsx renders
 * the shell (rail, top bar, switcher) at once and the area inside a Suspense boundary; this is
 * that boundary's fallback. It draws the console's own skeleton, says what it waits for, and
 * invents no data.
 */
import React from "react";

export function AreaStreaming({ area }: { area: string }) {
  return (
    <section className="bx-area-streaming" data-testid="area-streaming" data-area-streaming={area}
             role="status" aria-live="polite" aria-busy="true">
      <span className="bx-skel bx-skel-line" style={{ width: "32%" }} />
      <span className="bx-skel bx-skel-line" style={{ width: "68%" }} />
      <span className="bx-skel bx-skel-line" style={{ width: "54%" }} />
      <span className="ag-sr">Loading this page</span>
    </section>
  );
}
